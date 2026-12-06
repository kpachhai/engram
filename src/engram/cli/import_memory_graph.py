"""``engram import-memory-graph`` - bring a knowledge-graph memory file into a vault.

``engram import-memory-graph <memory.jsonl> [--vault NAME] [--portability TIER] [--dry-run]``
reads the entity and relation lines the MCP reference memory server keeps and writes one
thought per entity, linked as the relations say (:mod:`engram.importers.memory_graph`).
Running it again over the same file changes nothing; over a newer copy it rewrites the
entities that changed and adds the new ones.

Like ``engram import``, it resolves the vault from the per-user config, refuses while the
serve loop holds the vault lock, and refuses a read-only vault.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import get_args

import typer

from engram.config.loader import _load_user_config_if_present, load_config
from engram.embedding.fastembed import FastEmbedProvider
from engram.errors import EngramError
from engram.importers.memory_graph import (
    ImportReport,
    import_memory_graph,
    read_memory_graph,
)
from engram.models.frontmatter import Portability
from engram.storage.facade import VaultStorage
from engram.utils.lock import serve_lock_metadata

_COMMAND = "engram import-memory-graph"
_TIERS = get_args(Portability)
#: How many unlinked relations the summary names before it only counts the rest.
_NAMED_LIMIT = 10


def _fail(message: str, code: int = 2) -> typer.Exit:
    typer.secho(f"{_COMMAND}: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _summary(report: ImportReport) -> list[str]:
    verb = "would write" if report.dry_run else "wrote"
    lines = [
        (
            f"{_COMMAND}: {report.entities} entities; {verb} {report.captured} new, "
            f"{report.updated} updated, {report.unchanged} unchanged; "
            f"links: {report.links_added} new, {report.links_present} already there"
        )
    ]
    if report.malformed_lines:
        shown = ", ".join(str(n) for n in report.malformed_lines[:_NAMED_LIMIT])
        more = len(report.malformed_lines) - _NAMED_LIMIT
        tail = f" and {more} more" if more > 0 else ""
        lines.append(f"skipped {len(report.malformed_lines)} malformed lines: {shown}{tail}")
    if report.ignored_lines:
        lines.append(f"ignored {report.ignored_lines} lines of another type")
    if report.merged_entities:
        lines.append(f"merged {report.merged_entities} repeated entity lines into one thought")
    if report.oversized:
        lines.append(
            f"left out {len(report.oversized)} entities over the capture size limit: "
            + ", ".join(repr(name) for name in report.oversized[:_NAMED_LIMIT])
        )
    if report.relations_unlinked:
        lines.append(
            f"kept {len(report.relations_unlinked)} relations as text only "
            "(an end is not in the vault, or both ends are one entity)"
        )
    if report.pending_embeddings:
        lines.append(
            f"{report.pending_embeddings} thoughts have no embedding yet; "
            "run `engram doctor --repair` to add them"
        )
    return lines


def register(app: typer.Typer) -> None:
    """Attach the ``import-memory-graph`` subcommand."""

    @app.command(name="import-memory-graph")
    def import_memory_graph_cmd(
        file: Path = typer.Argument(  # noqa: B008
            ...,
            help="The memory file: one JSON entity or relation per line (memory.jsonl).",
        ),
        vault: str | None = typer.Option(
            None, "--vault", help="Name of the target vault. Defaults to the primary."
        ),
        portability: str = typer.Option(
            "sensitive",
            "--portability",
            help=(
                "Tier of the thoughts this run captures: portable, sensitive or block. "
                "Thoughts already imported keep theirs."
            ),
        ),
        dry_run: bool = typer.Option(
            False, "--dry-run", help="Count what would be written; write nothing."
        ),
    ) -> None:
        """Import a knowledge-graph memory file: a thought per entity, a link per relation."""
        if portability not in _TIERS:
            raise _fail(f"--portability takes one of {', '.join(_TIERS)}: {portability!r}")
        if not file.is_file():
            raise _fail(f"no such file: {file}")
        try:
            graph = read_memory_graph(file)
        except (OSError, UnicodeDecodeError) as exc:
            raise _fail(f"cannot read {file}: {exc}") from exc
        if not graph.entities and not graph.relations:
            raise _fail(f"{file} holds no entity or relation lines", 1)

        try:
            config = load_config(vault_name=vault)
        except EngramError as exc:
            raise _fail(str(exc)) from exc

        lock_meta = serve_lock_metadata(config.vault_path)
        if lock_meta is not None:
            msg = (
                f"vault lock at {config.index_dir / 'engram.lock'} is held "
                f"(pid={lock_meta.get('pid', '?')}); stop the serve loop first "
                "(`engram daemon stop`), then retry."
            )
            raise _fail(msg)

        embedder = FastEmbedProvider(model_name=config.embedding_model)
        try:
            storage = VaultStorage(
                thoughts_dir=config.thoughts_dir,
                index_db_path=config.index_dir / "engram.db",
                embedding_dim=embedder.dimension,
                embedding_model_name=config.embedding_model,
                vault_name=config.vault_name,
                vault_root=config.vault_path,
            )
        except EngramError as exc:
            raise _fail(str(exc)) from exc
        if not dry_run and _declared_read_only(vault):
            storage.close()
            raise _fail(f"vault {vault!r} is read-only; nothing was imported")

        try:
            report = import_memory_graph(
                graph,
                storage,
                file_name=file.name,
                portability=portability,  # type: ignore[arg-type]
                embedder=embedder,
                dry_run=dry_run,
            )
        except EngramError as exc:
            raise _fail(str(exc)) from exc
        finally:
            with contextlib.suppress(Exception):
                storage.close()

        for line in _summary(report):
            typer.echo(line)


def _declared_read_only(vault_name: str | None) -> bool:
    """True when the per-user config mounts ``vault_name`` with ``role: read-only``."""
    if vault_name is None:
        return False
    user_config = _load_user_config_if_present()
    if user_config is None:
        return False
    return any(
        mount.name == vault_name and mount.role == "read-only" for mount in user_config.vaults
    )
