"""``engram harvest`` - propose memories from agent session transcripts, for review.

``scan`` reads session transcripts in any format an installed reader knows (engram ships
readers for Claude Code and Codex) and writes what it finds to a review report
under ``<vault>/.indexes/harvest/``; nothing reaches the vault until the proposals are
applied. It opens the index read-only, and only to mark proposals whose content is already
stored, so it is safe beside a running daemon. ``list`` and ``show`` read the reports.
``apply`` marks the proposals it would send again, through its own read-only connection,
then captures them through ``engram serve`` and records each outcome in the report.

``propose`` takes what an MCP client read in a transcript: each item is the thought and
the passage it rests on, copied verbatim. Items whose passage is in the transcript go to a
review report like a scan's, with the passage beside them, and the rest are named.

``scan --format claude-hook`` runs as a Claude Code SessionEnd or PreCompact hook: it reads
the hook's JSON from stdin, scans the ``transcript_path`` it names with the deterministic
extractors, prints nothing and exits 0 on every path. A failure is one stderr line.

engram calls no model: a scan's proposals come from deterministic extractors, and a
client's are checked, not judged.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterator, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, TextIO

import typer

from engram.cli.hook_command import HOOK_FORMAT, HookSafeCommand, one_line, read_hook_input
from engram.config.loader import load_config
from engram.config.models import EffectiveConfig
from engram.errors import ConfigError, HarvestError
from engram.errors import IndexError as EngramIndexError
from engram.harvest import (
    ApplyResult,
    DuplicateLookup,
    HarvestReport,
    McpServeSink,
    Proposal,
    ProposalOutcome,
    ProposeOutcome,
    ScanOutcome,
    apply_report,
    list_reports,
    load_client_proposals,
    load_report,
    propose_from_client,
    report_path,
    scan_transcripts,
    serve_command,
    vault_duplicate_lookup,
)
from engram.harvest.extract import ProposalKind
from engram.storage.sqlite import open_connection_readonly

_SCAN = "engram harvest scan"
_APPLY = "engram harvest apply"
_PROPOSE = "engram harvest propose"
_PREVIEW_CHARS = 160

#: Longest the claude-hook format waits for another scan of the vault, well under the
#: hook's own timeout, so a session never ends late behind a long manual scan.
HOOK_LOCK_TIMEOUT_SECONDS: Final[float] = 5.0
#: Longest the text and json formats wait for another scan of the vault.
SCAN_LOCK_TIMEOUT_SECONDS: Final[float] = 30.0
#: Longest the claude-hook format spends marking duplicates, in all: each lookup can wait on
#: a database lock. Proposals it does not reach stay unmarked, and apply checks them.
HOOK_DUPLICATE_SECONDS: Final[float] = 5.0
_KIND_ORDER: Final[tuple[ProposalKind, ...]] = ("marked", "capture-call", "client")


class ScanFormat(StrEnum):
    """How ``engram harvest scan`` reports what it did."""

    TEXT = "text"
    JSON = "json"
    CLAUDE_HOOK = HOOK_FORMAT


class ProposeFormat(StrEnum):
    """How ``engram harvest propose`` reports what it did."""

    TEXT = "text"
    JSON = "json"


class ProposalStatusFilter(StrEnum):
    """Which proposals ``engram harvest show`` lists."""

    PENDING = "pending"
    APPLIED = "applied"
    REJECTED = "rejected"
    FAILED = "failed"


class _HarvestCliError(Exception):
    """Why a harvest command stopped, worded for the user."""


class _ScanCommand(HookSafeCommand):
    """The ``harvest scan`` command; in claude-hook format a bad command line exits 0 too."""

    command_name = _SCAN


harvest_app = typer.Typer(
    name="harvest",
    help=(
        "Propose memories from agent session transcripts for review. "
        "Nothing is captured until the proposals are applied."
    ),
    no_args_is_help=True,
)

_VAULT_HELP = "Which vault from the per-user vaults: list to use."
_CONFIG_HELP = "Path to a vault's engram.config.yaml; bypasses per-user vaults: list."


@harvest_app.command("scan", cls=_ScanCommand)
def scan_cmd(
    paths: list[Path] | None = typer.Argument(  # noqa: B008
        None,
        help=(
            "Transcript files, or directories searched for *.jsonl. "
            "Not used in claude-hook format, which reads the path from stdin."
        ),
        show_default=False,
    ),
    output_format: ScanFormat = typer.Option(  # noqa: B008
        ScanFormat.TEXT,
        "--format",
        help=(
            "text, json (the summary as one object), or claude-hook (a SessionEnd or "
            "PreCompact hook: scans the transcript_path in the hook JSON on stdin, prints "
            "nothing and never fails the session)."
        ),
    ),
    vault_name: str | None = typer.Option(None, "--vault", help=_VAULT_HELP),
    config_path: Path | None = typer.Option(None, "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """Scan transcripts and write new proposals to a review report.

    Proposals already offered by an earlier scan are left out, and unchanged transcripts
    are not read again. Reads the index read-only, so it is safe while the daemon runs.
    """
    if output_format is ScanFormat.CLAUDE_HOOK:
        _run_hook(paths=paths or [], vault_name=vault_name, config_path=config_path)
        return
    try:
        _check_paths(paths or [])
        config = _load(config_path, vault_name)
        outcome, unchecked = _scan(config, paths or [], lock_timeout=SCAN_LOCK_TIMEOUT_SECONDS)
    except (_HarvestCliError, HarvestError, sqlite3.Error, OSError) as exc:
        typer.secho(f"{_SCAN}: {one_line(exc)}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc
    for name, reason in outcome.unreadable:
        typer.echo(f"{_SCAN}: could not read {name}: {reason}", err=True)
    if output_format is ScanFormat.JSON:
        typer.echo(json.dumps(_summary_object(outcome)))
    else:
        typer.echo(_summary_text(outcome, unchecked, config.harvest.max_proposals_per_scan))


@harvest_app.command("propose")
def propose_cmd(
    transcript: Path = typer.Argument(  # noqa: B008
        ..., help="The transcript file the proposals were read from.", show_default=False
    ),
    from_file: Path = typer.Option(  # noqa: B008
        ...,
        "--from",
        help=(
            'A JSON file: {"proposals": [{"content": ..., "quote": ..., "message_id": ...}]}. '
            "Each quote is copied verbatim from one message of the transcript."
        ),
        show_default=False,
    ),
    keep_ungrounded: bool = typer.Option(
        False,
        "--keep-ungrounded",
        help=(
            "Keep items whose quote is not in the transcript, marked ungrounded; "
            "apply --all skips them, --accept ID captures one."
        ),
    ),
    output_format: ProposeFormat = typer.Option(  # noqa: B008
        ProposeFormat.TEXT, "--format", help="text, or json (the summary as one object)."
    ),
    vault_name: str | None = typer.Option(None, "--vault", help=_VAULT_HELP),
    config_path: Path | None = typer.Option(None, "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """Check a client's proposals against a transcript and write the grounded ones for review.

    engram calls no model: the proposals come from your client, each with the passage of
    the transcript it rests on. An item whose quote is not found in the transcript, word
    for word, is left out and named. Nothing is captured until the report is applied.
    """
    try:
        if not transcript.is_file():
            msg = f"transcript {transcript} is not a file"
            raise _HarvestCliError(msg)
        items = load_client_proposals(from_file)
        config = _load(config_path, vault_name)
        with _duplicate_index(config) as (find_duplicate, unchecked):
            outcome = propose_from_client(
                transcript,
                items,
                config=config.harvest,
                index_dir=config.index_dir,
                vault=config.vault_name,
                find_duplicate=find_duplicate,
                lock_timeout=SCAN_LOCK_TIMEOUT_SECONDS,
                keep_ungrounded=keep_ungrounded,
            )
    except (_HarvestCliError, HarvestError, sqlite3.Error, OSError) as exc:
        typer.secho(f"{_PROPOSE}: {one_line(exc)}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc
    if output_format is ProposeFormat.JSON:
        typer.echo(json.dumps(_propose_object(outcome)))
    else:
        typer.echo(_propose_text(outcome, unchecked, config.harvest.max_proposals_per_scan))


@harvest_app.command("list")
def list_cmd(
    vault_name: str | None = typer.Option(None, "--vault", help=_VAULT_HELP),
    config_path: Path | None = typer.Option(None, "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """List the vault's harvest reports, newest first, with counts by status."""
    try:
        config = _load(config_path, vault_name)
    except _HarvestCliError as exc:
        typer.secho(f"engram harvest list: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc
    paths = list_reports(config.index_dir)
    if not paths:
        typer.echo(f"No harvest reports in {config.index_dir / 'harvest'}.")
        return
    unreadable = 0
    for path in paths:
        try:
            report = load_report(path)
        except HarvestError as exc:
            unreadable += 1
            typer.echo(f"engram harvest list: {one_line(exc)}", err=True)
            continue
        typer.echo(_report_row(report))
    if unreadable:
        raise typer.Exit(1)


@harvest_app.command("show")
def show_cmd(
    report: str = typer.Argument(..., help="A report id from `engram harvest list`, or a path."),
    status: ProposalStatusFilter | None = typer.Option(  # noqa: B008
        None, "--status", help="Show only proposals with this status."
    ),
    vault_name: str | None = typer.Option(None, "--vault", help=_VAULT_HELP),
    config_path: Path | None = typer.Option(None, "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """Show a report's proposals: id, kind, prefix, portability and the start of the text."""
    try:
        loaded = load_report(_locate_report(report, config_path, vault_name))
    except (_HarvestCliError, HarvestError) as exc:
        typer.secho(f"engram harvest show: {one_line(exc)}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc
    typer.echo(_show_text(loaded, status))


@harvest_app.command("apply")
def apply_cmd(
    report: str = typer.Argument(..., help="A report id from `engram harvest list`, or a path."),
    accept: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--accept",
        help="Capture these proposal ids, rejected ones too: ID[,ID...], or repeated.",
        show_default=False,
    ),
    accept_all: bool = typer.Option(
        False,
        "--all",
        help=(
            "Capture every proposal not yet applied or rejected; failed ones are tried "
            "again. Duplicates of stored thoughts are skipped."
        ),
    ),
    include_duplicates: bool = typer.Option(
        False,
        "--include-duplicates",
        help="Also capture proposals whose text the vault already stores.",
    ),
    reject: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--reject",
        help="Mark these proposal ids rejected, never captured: ID[,ID...], or repeated.",
        show_default=False,
    ),
    vault_name: str | None = typer.Option(None, "--vault", help=_VAULT_HELP),
    config_path: Path | None = typer.Option(None, "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """Capture accepted proposals into the vault through `engram serve`.

    Give --accept or --all; --reject alone only marks proposals. The report must have
    been scanned for the vault the command targets, and every id is checked before
    anything is captured. Proposals are checked against the index again before the first
    capture, so one stored since the scan is skipped as a duplicate. Prints a line as each
    proposal finishes, then the totals, and records each outcome in the report. Exits 1
    when a capture failed; apply again to retry the failed ones.
    """
    try:
        config = _load(config_path, vault_name)
        path = _locate_report(report, config_path, vault_name)
        _check_vault(load_report(path), config.vault_name)
        with _duplicate_index(config) as (find_duplicate, unchecked):
            if unchecked is not None:
                typer.echo(unchecked)
            result = asyncio.run(
                _apply_through_serve(
                    path,
                    serve_command(config_path=config_path, vault_name=vault_name),
                    accept=_split_ids(accept),
                    accept_all=accept_all,
                    reject=_split_ids(reject),
                    include_duplicates=include_duplicates,
                    find_duplicate=find_duplicate,
                )
            )
    except (_HarvestCliError, HarvestError, OSError, sqlite3.Error) as exc:
        typer.secho(f"{_APPLY}: {one_line(exc)}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc
    typer.echo(_apply_totals(result))
    if result.failed:
        raise typer.Exit(1)


def register(app: typer.Typer) -> None:
    """Attach the ``harvest`` command group."""
    app.add_typer(harvest_app, name="harvest")


def _run_hook(*, paths: Sequence[Path], vault_name: str | None, config_path: Path | None) -> None:
    """Scan the hook's transcript and print nothing; never raise, so the session goes on."""
    try:
        if paths:
            msg = "claude-hook scans the transcript_path on stdin; give no PATH arguments"
            raise _HarvestCliError(msg)
        transcript = _hook_transcript(sys.stdin)
        config = _load(config_path, vault_name)
        outcome, _unchecked = _scan(
            config,
            [transcript],
            lock_timeout=HOOK_LOCK_TIMEOUT_SECONDS,
            duplicate_seconds=HOOK_DUPLICATE_SECONDS,
        )
        if outcome.unreadable:
            name, reason = outcome.unreadable[0]
            msg = f"could not read {name}: {reason}"
            raise _HarvestCliError(msg)
    except Exception as exc:  # the hook must never fail the session, whatever went wrong
        typer.echo(f"{_SCAN}: {one_line(exc)}", err=True)


def _hook_transcript(stream: TextIO | None) -> Path:
    """The ``transcript_path`` named by the hook JSON on ``stream``; it must be a file."""
    raw = read_hook_input(stream).get("transcript_path")
    if not isinstance(raw, str) or not raw.strip():
        msg = "the hook input on stdin has no transcript_path"
        raise _HarvestCliError(msg)
    transcript = Path(raw).expanduser()
    if not transcript.is_file():
        msg = f"transcript_path {transcript} is not a file"
        raise _HarvestCliError(msg)
    return transcript


def _check_paths(paths: Sequence[Path]) -> None:
    if not paths:
        msg = "give at least one PATH: a transcript file or a directory of them"
        raise _HarvestCliError(msg)
    for path in paths:
        if not path.exists():
            msg = f"no such file or directory: {path}"
            raise _HarvestCliError(msg)


def _load(config_path: Path | None, vault_name: str | None) -> EffectiveConfig:
    try:
        return load_config(explicit_vault_config=config_path, vault_name=vault_name)
    except ConfigError as exc:
        raise _HarvestCliError(str(exc)) from exc


def _scan(
    config: EffectiveConfig,
    paths: Sequence[Path],
    *,
    lock_timeout: float,
    duplicate_seconds: float | None = None,
) -> tuple[ScanOutcome, str | None]:
    """Run the scan; also return why duplicates went unchecked, or None when they were."""
    with _duplicate_index(config) as (find_duplicate, unchecked):
        outcome = scan_transcripts(
            paths,
            config=config.harvest,
            index_dir=config.index_dir,
            vault=config.vault_name,
            find_duplicate=find_duplicate,
            lock_timeout=lock_timeout,
            duplicate_seconds=duplicate_seconds,
        )
        return outcome, unchecked


@contextlib.contextmanager
def _duplicate_index(
    config: EffectiveConfig,
) -> Iterator[tuple[DuplicateLookup | None, str | None]]:
    """A lookup of stored thoughts over a read-only connection, or None and why there is none.

    The connection is closed when the block ends. A read-only connection can never become
    a second writer beside the daemon.
    """
    db_path = config.index_dir / "engram.db"
    if not db_path.exists():
        yield None, f"No index at {db_path} yet; duplicates of stored thoughts were not checked."
        return
    try:
        conn = open_connection_readonly(db_path)
    except EngramIndexError as exc:
        yield None, f"Duplicates of stored thoughts were not checked: {one_line(exc)}"
        return
    try:
        yield vault_duplicate_lookup(conn), None
    finally:
        conn.close()


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def _proposals(outcome: ScanOutcome) -> list[Proposal]:
    return outcome.report.proposals if outcome.report is not None else []


def _by_kind(proposals: Sequence[Proposal]) -> dict[str, int]:
    counts = Counter(proposal.kind for proposal in proposals)
    return {kind: counts[kind] for kind in _KIND_ORDER if counts[kind]}


def _summary_text(outcome: ScanOutcome, unchecked: str | None, cap: int) -> str:
    """The text summary: what was read, the counts, and where the report is."""
    lines = [
        f"Scanned {_plural(outcome.transcripts_scanned, 'transcript', 'transcripts')}; "
        f"{outcome.transcripts_unchanged} unchanged since the last scan; "
        f"{_plural(outcome.skipped_lines, 'line', 'lines')} could not be parsed."
    ]
    proposals = _proposals(outcome)
    if not proposals:
        lines.append("0 new proposals.")
        return "\n".join(lines)
    kinds = ", ".join(f"{count} {kind}" for kind, count in _by_kind(proposals).items())
    duplicates = sum(1 for proposal in proposals if proposal.duplicate_of is not None)
    redacted = sum(1 for proposal in proposals if proposal.redactions)
    lines.append(f"{_plural(len(proposals), 'new proposal', 'new proposals')}: {kinds}.")
    lines.append(
        unchecked
        or _plural(duplicates, "duplicate of a stored thought.", "duplicates of stored thoughts.")
    )
    lines.append(f"{redacted} with redactions.")
    if outcome.over_cap:
        lines.append(f"Stopped at max_proposals_per_scan ({cap}); scan again for the rest.")
    lines.append(f"Report: {outcome.report_path}")
    lines.append(f"Review it with: engram harvest show {outcome.report_path}")
    return "\n".join(lines)


def _summary_object(outcome: ScanOutcome) -> dict[str, Any]:
    """The json summary: the text summary's counts, one key each."""
    proposals = _proposals(outcome)
    return {
        "report": str(outcome.report_path) if outcome.report_path is not None else None,
        "report_id": outcome.report.report_id if outcome.report is not None else None,
        "new_proposals": len(proposals),
        "by_kind": _by_kind(proposals),
        "duplicates_checked": outcome.duplicates_checked,
        "duplicates": sum(1 for proposal in proposals if proposal.duplicate_of is not None),
        "with_redactions": sum(1 for proposal in proposals if proposal.redactions),
        "transcripts_scanned": outcome.transcripts_scanned,
        "transcripts_unchanged": outcome.transcripts_unchanged,
        "skipped_lines": outcome.skipped_lines,
        "over_cap": outcome.over_cap,
        "unreadable": [{"transcript": name, "reason": why} for name, why in outcome.unreadable],
    }


def _report_row(report: HarvestReport) -> str:
    """One ``list`` line: the report id, when it was made, and its counts by status."""
    counts = Counter(proposal.status for proposal in report.proposals)
    duplicates = sum(1 for proposal in report.proposals if proposal.duplicate_of is not None)
    created = report.created_at.strftime("%Y-%m-%d %H:%M UTC")
    statuses = "  ".join(
        f"{status.value} {counts[status.value]}" for status in ProposalStatusFilter
    )
    return f"{report.report_id}  {created}  {statuses}  duplicates {duplicates}"


def _locate_report(report: str, config_path: Path | None, vault_name: str | None) -> Path:
    """``report`` as a path when it names a file, else the vault's report with that id."""
    candidate = Path(report).expanduser()
    if candidate.is_file():
        return candidate
    config = _load(config_path, vault_name)
    return report_path(config.index_dir, report)


async def _apply_through_serve(
    path: Path,
    command: Sequence[str],
    *,
    accept: Sequence[str],
    accept_all: bool,
    reject: Sequence[str],
    include_duplicates: bool,
    find_duplicate: DuplicateLookup | None,
) -> ApplyResult:
    async with McpServeSink(command) as sink:
        return await apply_report(
            path,
            accept=accept,
            accept_all=accept_all,
            reject=reject,
            include_duplicates=include_duplicates,
            sink=sink,
            find_duplicate=find_duplicate,
            on_outcome=lambda outcome: typer.echo(_outcome_line(outcome)),
        )


def _check_vault(report: HarvestReport, vault: str) -> None:
    """Refuse a report scanned for another vault: its duplicate marks are about that vault."""
    if report.vault != vault:
        msg = (
            f"report {report.report_id} was scanned for vault {report.vault!r}, "
            f"not the configured vault {vault!r}; pass --vault or --config for {report.vault!r}"
        )
        raise _HarvestCliError(msg)


def _split_ids(values: Sequence[str] | None) -> list[str]:
    """Proposal ids from ``ID[,ID...]`` option values, each value possibly comma-separated."""
    return [part.strip() for value in values or () for part in value.split(",") if part.strip()]


def _outcome_line(outcome: ProposalOutcome) -> str:
    """One proposal's line: what happened, its id, and the thought id, error or reason."""
    line = f"{outcome.outcome:<8}  {outcome.proposal_id}"
    if outcome.detail is not None:
        line += f"  {outcome.detail}"
    if outcome.deduplicated:
        line += "  (the vault already held it)"
    return line


def _apply_totals(result: ApplyResult) -> str:
    line = (
        f"Applied {result.applied}, failed {result.failed}, skipped {result.skipped}, "
        f"rejected {result.rejected}. Report: {result.report_path}"
    )
    if result.failed:
        line += "\nApply again to retry the failed proposals."
    return line


def _propose_text(outcome: ProposeOutcome, unchecked: str | None, cap: int) -> str:
    """The text summary of a propose run: counts, each item left out, and the report."""
    proposals = outcome.report.proposals if outcome.report is not None else []
    grounded = sum(1 for proposal in proposals if proposal.grounded)
    lines = [
        f"Read {_plural(outcome.items, 'item', 'items')}; "
        f"{len(outcome.dropped)} left out; {outcome.already_proposed} proposed before."
    ]
    lines.extend(f"  item {d.index}: left out, {d.reason}" for d in outcome.dropped)
    lines.extend(f"  item {d.index}: kept ungrounded, {d.reason}" for d in outcome.flagged)
    if not proposals:
        lines.append("0 new proposals.")
        return "\n".join(lines)
    duplicates = sum(1 for proposal in proposals if proposal.duplicate_of is not None)
    lines.append(
        f"{_plural(len(proposals), 'new proposal', 'new proposals')}: "
        f"{grounded} grounded, {len(proposals) - grounded} ungrounded."
    )
    lines.append(
        unchecked
        or _plural(duplicates, "duplicate of a stored thought.", "duplicates of stored thoughts.")
    )
    if outcome.over_cap:
        lines.append(f"{outcome.over_cap} more left out at max_proposals_per_scan ({cap}).")
    lines.append(f"Report: {outcome.report_path}")
    lines.append(f"Review it with: engram harvest show {outcome.report_path}")
    return "\n".join(lines)


def _propose_object(outcome: ProposeOutcome) -> dict[str, Any]:
    """The json summary of a propose run."""
    proposals = outcome.report.proposals if outcome.report is not None else []
    return {
        "report": str(outcome.report_path) if outcome.report_path is not None else None,
        "report_id": outcome.report.report_id if outcome.report is not None else None,
        "items": outcome.items,
        "new_proposals": len(proposals),
        "grounded": sum(1 for proposal in proposals if proposal.grounded),
        "ungrounded": sum(1 for proposal in proposals if proposal.grounded is False),
        "dropped": [{"index": d.index, "reason": d.reason} for d in outcome.dropped],
        "flagged": [{"index": d.index, "reason": d.reason} for d in outcome.flagged],
        "already_proposed": outcome.already_proposed,
        "over_cap": outcome.over_cap,
        "duplicates_checked": outcome.duplicates_checked,
        "duplicates": sum(1 for proposal in proposals if proposal.duplicate_of is not None),
    }


def _show_text(report: HarvestReport, status: ProposalStatusFilter | None) -> str:
    """Each proposal as a header line (id, kind, prefix, tier, status) and a preview line."""
    # A cold-start scan reads hundreds of transcripts, so the header counts them; each
    # proposal names its own transcript in the report file.
    lines = [
        f"Report {report.report_id}: vault {report.vault}, "
        f"{_plural(len(report.proposals), 'proposal', 'proposals')} "
        f"from {_plural(len(report.sources), 'transcript', 'transcripts')} scanned"
    ]
    shown = [p for p in report.proposals if status is None or p.status == status.value]
    if not shown:
        wanted = f" with status {status.value}" if status is not None else ""
        lines.append(f"No proposals{wanted}.")
    for proposal in shown:
        header = (
            f"{proposal.proposal_id}  {proposal.kind}  {proposal.prefix}  "
            f"{proposal.portability}  {proposal.status}"
        )
        if proposal.duplicate_of is not None:
            header += f"  duplicate of {proposal.duplicate_of}"
        if proposal.redactions:
            header += f"  redacted: {', '.join(proposal.redactions)}"
        if proposal.grounded is False:
            header += "  ungrounded"
        lines.append(header)
        lines.append("    " + " ".join(proposal.content.split())[:_PREVIEW_CHARS])
        if proposal.quote:
            lines.append(f'    quote: "{proposal.quote[:_PREVIEW_CHARS]}"')
    return "\n".join(lines)


__all__ = [
    "HOOK_DUPLICATE_SECONDS",
    "HOOK_LOCK_TIMEOUT_SECONDS",
    "SCAN_LOCK_TIMEOUT_SECONDS",
    "ProposalStatusFilter",
    "ProposeFormat",
    "ScanFormat",
    "harvest_app",
    "register",
]
