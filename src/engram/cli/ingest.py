"""``engram ingest`` - turn documents, web pages, an inbox folder and voice memos into thoughts.

``engram ingest SOURCE...`` takes files the user names and URLs the user types. A file is
converted to markdown on this machine by markitdown's local converters (the ``ingest``
extra), a voice memo is transcribed by an on-device model (the ``voice`` extra), and a URL
is fetched once, the only network call the command makes. The markdown is split into
parts and each part is captured through ``engram serve``, as ``sensitive`` unless
``--portability`` says otherwise, with the file's name and hash or the URL as its source.

``--inbox`` takes in the files dropped into the inbox folder instead, once, or on every
``--interval`` with ``--watch``; each file then moves to ``.ingested/`` or ``.failed/``.
``--dry-run`` converts and prints without capturing or moving anything.
``--download-voice-model SIZE`` fetches a voice model; nothing else ever downloads one.

This is a command and never an MCP tool: what it reads is named by the person at their own
terminal. Exits 2 on a config error or a bad argument and 1 when any source failed.
See ``docs/INGEST.md`` and ADR 015.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any

import typer

from engram.cli.hook_command import one_line
from engram.config.loader import load_config
from engram.config.models import EffectiveConfig
from engram.errors import ConfigError, IngestError
from engram.ingest.fetch import looks_like_url
from engram.ingest.inbox import (
    DEFAULT_SETTLE_SECONDS,
    default_inbox_dir,
    pending_files,
    prepare_inbox,
    read_inbox_file,
    settle_file,
)
from engram.ingest.run import (
    DEFAULT_MAX_BYTES,
    Converters,
    IngestOptions,
    IngestResult,
    Prepared,
    capture_prepared,
    prepare_bytes,
    prepare_file,
    prepare_url,
)
from engram.ingest.split import DEFAULT_MAX_PARTS
from engram.ingest.voice import DEFAULT_VOICE_MODEL, VOICE_MODEL_SIZES
from engram.models.frontmatter import Portability

_CMD = "engram ingest"
_VAULT_HELP = "Which vault from the per-user vaults: list to capture into."
_CONFIG_HELP = "Path to a vault's engram.config.yaml; bypasses per-user vaults: list."
_DEFAULT_INTERVAL_SECONDS = 10.0


class PortabilityChoice(StrEnum):
    """The portability an ingested thought is captured with."""

    portable = "portable"
    sensitive = "sensitive"
    block = "block"


class _UsageError(Exception):
    """A bad combination of arguments; exits 2."""


def _fail(message: str, code: int = 2) -> typer.Exit:
    typer.secho(f"{_CMD}: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _load(config_path: Path | None, vault_name: str | None) -> EffectiveConfig:
    try:
        return load_config(explicit_vault_config=config_path, vault_name=vault_name)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc


def ingest_cmd(
    sources: list[str] | None = typer.Argument(  # noqa: B008
        None,
        help="Files to ingest, and http(s) URLs to fetch and ingest.",
        show_default=False,
    ),
    portability: PortabilityChoice = typer.Option(  # noqa: B008
        PortabilityChoice.sensitive,
        "--portability",
        help="Portability of every thought captured. sensitive keeps them out of "
        "cross-vault search unless asked for.",
    ),
    tags: list[str] | None = typer.Option(  # noqa: B008
        None, "--tag", help="Add this tag to every thought, besides `ingested`. Repeatable."
    ),
    max_parts: int = typer.Option(
        DEFAULT_MAX_PARTS,
        "--max-parts",
        min=1,
        help="Refuse a document that would become more parts than this.",
    ),
    max_bytes: int = typer.Option(
        DEFAULT_MAX_BYTES, "--max-bytes", min=1, help="Refuse a file or page larger than this."
    ),
    voice_model: str = typer.Option(
        DEFAULT_VOICE_MODEL,
        "--voice-model",
        help=f"Voice model for memos: {', '.join(VOICE_MODEL_SIZES)}.",
    ),
    voice_model_dir: Path | None = typer.Option(  # noqa: B008
        None,
        "--voice-model-dir",
        help="Where voice models live; defaults to whisper/ beside the embedding model.",
    ),
    download_voice_model: str | None = typer.Option(
        None,
        "--download-voice-model",
        metavar="SIZE",
        help="Download voice model SIZE and exit. The only command that fetches one.",
    ),
    inbox: bool = typer.Option(
        False, "--inbox", help="Ingest the files waiting in the inbox folder."
    ),
    inbox_dir: Path | None = typer.Option(  # noqa: B008
        None, "--inbox-dir", help="The inbox folder; defaults to engram's data directory."
    ),
    watch: bool = typer.Option(
        False, "--watch", help="With --inbox: keep going, every --interval, until Ctrl-C."
    ),
    interval: float = typer.Option(
        _DEFAULT_INTERVAL_SECONDS, "--interval", min=1.0, help="Seconds between inbox passes."
    ),
    settle: float = typer.Option(
        DEFAULT_SETTLE_SECONDS,
        "--settle",
        min=0.0,
        help="Seconds an inbox file must sit unchanged before it is read.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Convert and print; capture nothing and move nothing."
    ),
    as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text."),
    vault_name: str | None = typer.Option(None, "--vault", help=_VAULT_HELP),
    config_path: Path | None = typer.Option(None, "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """Turn files, web pages, inbox files and voice memos into thoughts.

    Files are converted on this machine; a URL you type is fetched once and nothing else
    goes over the network. Only the converted markdown is stored, split into parts, each
    captured through `engram serve` as sensitive unless --portability says otherwise.
    Needs the ingest extra (and the voice extra for memos). Exits 2 on a config error or a
    bad argument, 1 when any source failed.
    """
    paths = list(sources or [])
    try:
        _check_usage(
            paths=paths,
            inbox=inbox,
            watch=watch,
            dry_run=dry_run,
            inbox_dir=inbox_dir,
            download=download_voice_model,
        )
    except _UsageError as exc:
        raise _fail(str(exc)) from exc
    if download_voice_model is not None:
        _download(download_voice_model, voice_model_dir)
        return
    options = IngestOptions(max_bytes=max_bytes, max_parts=max_parts, voice_model=voice_model)
    converters = _converters(voice_model, voice_model_dir)
    capture = _Capture(
        portability=portability.value,
        tags=tuple(tags or ()),
        config_path=config_path,
        vault_name=vault_name,
        as_json=as_json,
    )
    if inbox:
        config = _load(config_path, vault_name)
        try:
            folder = prepare_inbox(
                inbox_dir if inbox_dir is not None else default_inbox_dir(),
                vault_paths=[config.vault_path, *config.listed_vault_paths],
            )
        except IngestError as exc:
            raise _fail(str(exc)) from exc
        capture.vault = config.vault_name
        failed = _run_inbox(
            folder,
            options=options,
            converters=converters,
            capture=capture,
            dry_run=dry_run,
            watch=watch,
            interval=interval,
            settle=settle,
        )
    else:
        if not dry_run:
            capture.vault = _load(config_path, vault_name).vault_name
        failed = _run_sources(
            paths, options=options, converters=converters, capture=capture, dry_run=dry_run
        )
    if failed:
        raise typer.Exit(1)


def register(app: typer.Typer) -> None:
    """Attach ``engram ingest``."""
    app.command("ingest")(ingest_cmd)


def _check_usage(
    *,
    paths: Sequence[str],
    inbox: bool,
    watch: bool,
    dry_run: bool,
    inbox_dir: Path | None,
    download: str | None,
) -> None:
    if download is not None:
        if paths or inbox:
            msg = (
                "--download-voice-model downloads a model and does nothing else; "
                "give no SOURCE or --inbox"
            )
            raise _UsageError(msg)
        if download not in VOICE_MODEL_SIZES:
            msg = f"unknown voice model {download!r}; choose one of {', '.join(VOICE_MODEL_SIZES)}"
            raise _UsageError(msg)
        return
    if inbox and paths:
        msg = "give SOURCE files and URLs, or --inbox, not both"
        raise _UsageError(msg)
    if not inbox and not paths:
        msg = "give at least one SOURCE (a file or an http(s) URL), or --inbox"
        raise _UsageError(msg)
    if not inbox and (watch or inbox_dir is not None):
        msg = "--watch and --inbox-dir go with --inbox"
        raise _UsageError(msg)
    if watch and dry_run:
        msg = "--dry-run reads the inbox once; it cannot --watch"
        raise _UsageError(msg)


def _download(size: str, root: Path | None) -> None:
    from engram.ingest.voice import download_voice_model

    typer.echo(f"Downloading voice model {size}; this is the one network call that fetches it.")
    try:
        model = download_voice_model(size, root=root)
    except IngestError as exc:
        raise _fail(str(exc), code=1) from exc
    typer.echo(f"Voice model {size} is ready at {model.path}")


def _converters(voice_model: str, root: Path | None) -> Converters:
    def factory(size: str) -> Callable[[bytes, str], str]:
        from engram.ingest.voice import load_transcriber

        return load_transcriber(size, root=root)

    return Converters(voice_model=voice_model, transcriber_factory=factory)


class _Capture:
    """How each prepared document is captured, and how its outcome is printed."""

    def __init__(
        self,
        *,
        portability: str,
        tags: tuple[str, ...],
        config_path: Path | None,
        vault_name: str | None,
        as_json: bool,
    ) -> None:
        self.portability: Portability = _portability(portability)
        self.tags = tags
        self.config_path = config_path
        self.vault_name = vault_name
        self.vault: str | None = None
        self.as_json = as_json
        self.rows: list[dict[str, Any]] = []

    def command(self) -> list[str]:
        from engram.harvest.apply import serve_command

        return serve_command(config_path=self.config_path, vault_name=self.vault_name)

    def report(self, row: dict[str, Any], line: str) -> None:
        self.rows.append(row)
        if not self.as_json:
            typer.echo(line)

    def finish(self) -> None:
        if self.as_json:
            typer.echo(json.dumps(self.rows, indent=2))
            self.rows.clear()


def _portability(value: str) -> Portability:
    if value == "portable":
        return "portable"
    if value == "block":
        return "block"
    return "sensitive"


def _dry_row(prepared: Prepared) -> tuple[dict[str, Any], str]:
    row = {
        "source": prepared.label,
        "status": "dry-run",
        "title": prepared.title,
        "prefix": prepared.prefix,
        "source_ref": prepared.source_ref,
        "source_kind": prepared.source_kind,
        "parts": list(prepared.parts),
    }
    count = len(prepared.parts)
    line = (
        f"would ingest  {prepared.label}  {prepared.title!r}  "
        f"{count} part{'s' if count != 1 else ''}, {prepared.total_chars} characters"
    )
    return row, line


def _result_row(result: IngestResult) -> tuple[dict[str, Any], str]:
    row: dict[str, Any] = {
        "source": result.label,
        "status": "ingested" if result.ok else "failed",
        "title": result.title,
        "parts": result.parts,
        "thought_ids": list(result.thought_ids),
        "deduplicated": result.deduplicated,
    }
    if result.error is not None:
        row["error"] = result.error
    if result.ok:
        note = f", {result.deduplicated} already stored" if result.deduplicated else ""
        plural = "s" if result.parts != 1 else ""
        ids = " ".join(result.thought_ids)
        line = f"ingested  {result.label}  {result.parts} part{plural}{note}  {ids}"
    else:
        kept = (
            f" ({len(result.thought_ids)} part(s) captured; run again to finish)"
            if result.thought_ids
            else ""
        )
        line = f"failed    {result.label}  {result.error}{kept}"
    return row, line


def _failure_row(label: str, error: str) -> tuple[dict[str, Any], str]:
    for prefix in (f"{label}: ", f"{Path(label).name}: "):
        if error.startswith(prefix):
            error = error[len(prefix) :]
            break
    return {"source": label, "status": "failed", "error": error}, f"failed    {label}  {error}"


def _prepare_source(source: str, options: IngestOptions, converters: Converters) -> Prepared:
    if looks_like_url(source):
        return prepare_url(source, options=options, converters=converters)
    return prepare_file(Path(source).expanduser(), options=options, converters=converters)


def _run_sources(
    sources: Sequence[str],
    *,
    options: IngestOptions,
    converters: Converters,
    capture: _Capture,
    dry_run: bool,
) -> bool:
    """Ingest each source in order; return whether any failed."""
    if dry_run:
        failed = False
        for source in sources:
            try:
                row, line = _dry_row(_prepare_source(source, options, converters))
            except IngestError as exc:
                failed = True
                row, line = _failure_row(source, one_line(exc))
            capture.report(row, line)
        capture.finish()
        return failed
    failed = asyncio.run(_capture_sources(sources, options, converters, capture))
    capture.finish()
    return failed


async def _capture_sources(
    sources: Sequence[str], options: IngestOptions, converters: Converters, capture: _Capture
) -> bool:
    from engram.harvest.apply import McpServeSink

    failed = False
    async with McpServeSink(capture.command()) as sink:
        for source in sources:
            try:
                prepared = _prepare_source(source, options, converters)
            except IngestError as exc:
                failed = True
                capture.report(*_failure_row(source, one_line(exc)))
                continue
            result = await capture_prepared(
                prepared,
                sink,
                portability=capture.portability,
                tags=capture.tags,
                vault=capture.vault,
            )
            failed = failed or not result.ok
            capture.report(*_result_row(result))
    return failed


def _run_inbox(
    folder: Path,
    *,
    options: IngestOptions,
    converters: Converters,
    capture: _Capture,
    dry_run: bool,
    watch: bool,
    interval: float,
    settle: float,
) -> bool:
    """Take in the inbox once, or on every ``interval`` until Ctrl-C; return whether any failed."""
    if not capture.as_json:
        typer.echo(f"Inbox: {folder}")
    if dry_run:
        failed = _inbox_dry_run(folder, options, converters, capture, settle)
        capture.finish()
        return failed
    failed = False
    try:
        while True:
            failed = (
                asyncio.run(_inbox_pass(folder, options, converters, capture, settle)) or failed
            )
            capture.finish()
            if not watch:
                return failed
            time.sleep(interval)
    except KeyboardInterrupt:
        capture.finish()
        typer.echo("Stopped watching the inbox.", err=True)
        return failed


def _inbox_dry_run(
    folder: Path, options: IngestOptions, converters: Converters, capture: _Capture, settle: float
) -> bool:
    failed = False
    for item in pending_files(folder, settle_seconds=settle):
        try:
            data = read_inbox_file(folder, item.name, max_bytes=options.max_bytes)
            row, line = _dry_row(
                prepare_bytes(data, name=item.name, options=options, converters=converters)
            )
        except IngestError as exc:
            failed = True
            row, line = _failure_row(item.name, one_line(exc))
        capture.report(row, line)
    return failed


async def _inbox_pass(
    folder: Path, options: IngestOptions, converters: Converters, capture: _Capture, settle: float
) -> bool:
    """One pass over the inbox: each settled file captured and moved aside."""
    from engram.harvest.apply import McpServeSink

    waiting = pending_files(folder, settle_seconds=settle)
    if not waiting:
        return False
    failed = False
    async with McpServeSink(capture.command()) as sink:
        for item in waiting:
            try:
                data = read_inbox_file(folder, item.name, max_bytes=options.max_bytes)
                prepared = prepare_bytes(
                    data, name=item.name, options=options, converters=converters
                )
            except IngestError as exc:
                failed = True
                _settle_failed(folder, item.name, one_line(exc), capture)
                continue
            result = await capture_prepared(
                prepared,
                sink,
                portability=capture.portability,
                tags=capture.tags,
                vault=capture.vault,
            )
            if result.ok:
                row, line = _result_row(result)
                try:
                    row["moved_to"] = settle_file(folder, item.name, "ingested")
                except OSError as exc:  # captured; a later pass finds it a duplicate
                    row["move_error"] = one_line(exc)
                    line += f"  (could not move it: {one_line(exc)})"
                capture.report(row, line)
                continue
            failed = True
            if result.serve_failed:  # not this file's fault: leave it for the next pass
                row, line = _result_row(result)
                capture.report(row, line + "  (left in the inbox)")
                return failed
            _settle_failed(folder, item.name, result.error or "capture failed", capture, result)
    return failed


def _settle_failed(
    folder: Path,
    name: str,
    error: str,
    capture: _Capture,
    result: IngestResult | None = None,
) -> None:
    row, line = _result_row(result) if result is not None else _failure_row(name, error)
    try:
        row["moved_to"] = settle_file(folder, name, "failed", note=error)
    except OSError as exc:
        row["move_error"] = one_line(exc)
        line += f"  (could not move it: {one_line(exc)})"
    capture.report(row, line)


__all__ = ["ingest_cmd", "register"]
