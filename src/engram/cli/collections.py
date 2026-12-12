"""``engram collections`` - list, index and search the folders engram searches but does not own.

Subcommands:

- ``list [--json]`` Each configured collection: its folder, tier, index file and the state of
  its index (when it was built, how many files and chunks, or why it cannot be searched).
- ``index [NAME...] [--full]`` Build or update the index of the named collections (all of them
  when none is named). Only files whose size or modification time changed are re-read;
  ``--full`` rebuilds from nothing. Exits 1 when any collection could not be indexed.
- ``search QUERY [--collection NAME]... [-k N] [--json]`` Keyword search, best hit first. The
  command line is the person's own terminal, so ``mcp.withhold_bodies_for`` does not apply:
  a ``block`` collection's text is shown here and never to a model. Exits 1 when none of the
  selected collections could be searched.

Collections are declared in the per-user config (``collections:`` in
``~/.config/engram/config.yaml``); no command adds one. See ``docs/COLLECTIONS.md`` and ADR 014.
Every subcommand exits 2 on a config error, an unknown name or a bad argument.
"""

from __future__ import annotations

import json
from pathlib import Path

import typer

from engram.collections import collection_status, index_collection, search_collections
from engram.collections.index import IndexReport, index_path_for
from engram.config.loader import load_config
from engram.config.models import CollectionConfig, EffectiveConfig
from engram.errors import CollectionError, ConfigError
from engram.models.mcp import MAX_COLLECTION_HITS, CollectionHit

#: Lines of a hit's text the text format prints; ``--json`` carries all of it.
_PREVIEW_LINES = 6

_NONE_CONFIGURED = (
    "no collections are configured; declare them in the collections: list of "
    "~/.config/engram/config.yaml (see docs/COLLECTIONS.md)"
)

app = typer.Typer(
    name="collections",
    help="List, index and search folders engram searches but does not own (ADR 014).",
    no_args_is_help=True,
)

_VAULT_HELP = "Which vault from the per-user vaults: list to load the config for."
_CONFIG_HELP = "Path to a vault's engram.config.yaml; bypasses per-user vaults: list."


def _fail(subcommand: str, message: str, code: int = 2) -> typer.Exit:
    typer.secho(f"engram collections {subcommand}: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _load(subcommand: str, config_path: Path | None, vault_name: str | None) -> EffectiveConfig:
    try:
        return load_config(explicit_vault_config=config_path, vault_name=vault_name)
    except ConfigError as exc:
        raise _fail(subcommand, str(exc)) from exc


def _vault_paths(config: EffectiveConfig) -> list[Path]:
    """Every vault a collection must stay clear of: the loaded one and every listed one."""
    return [config.vault_path, *config.listed_vault_paths]


def _select(
    subcommand: str, configured: list[CollectionConfig], names: list[str]
) -> list[CollectionConfig]:
    if not configured:
        raise _fail(subcommand, _NONE_CONFIGURED)
    if not names:
        return configured
    by_name = {collection.name: collection for collection in configured}
    unknown = [name for name in names if name not in by_name]
    if unknown:
        known = ", ".join(sorted(by_name))
        raise _fail(subcommand, f"unknown collection(s): {', '.join(unknown)}; known: {known}")
    return [by_name[name] for name in dict.fromkeys(names)]


def _report_line(report: IndexReport) -> str:
    skipped = report.skipped_large + report.skipped_links + report.skipped_unreadable
    parts = [
        f"{report.files} files, {report.chunks} chunks",
        f"{report.added} added, {report.updated} updated, {report.removed} removed",
    ]
    if skipped:
        parts.append(
            f"skipped {report.skipped_large} too large, {report.skipped_links} links, "
            f"{report.skipped_unreadable} unreadable"
        )
    if report.rebuilt:
        parts.append("built from nothing")
    return f"{report.name}: " + "; ".join(parts)


def _hit_text(hit: CollectionHit) -> list[str]:
    where = f"{hit.collection}  {hit.path}:{hit.line_start}-{hit.line_end}"
    if hit.heading:
        where += f"  ({hit.heading})"
    lines = [where]
    lines.extend(f"  [{context}]" for context in hit.contexts)
    body = hit.text.splitlines()
    lines.extend(f"    {line}" for line in body[:_PREVIEW_LINES])
    if len(body) > _PREVIEW_LINES:
        lines.append(f"    ... {len(body) - _PREVIEW_LINES} more lines")
    return lines


@app.command(name="list")
def list_cmd(
    as_json: bool = typer.Option(False, "--json", help="Print one JSON object."),
    vault_name: str | None = typer.Option(None, "--vault", help=_VAULT_HELP),
    config_path: Path | None = typer.Option(None, "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """List the configured collections and the state of each one's index."""
    config = _load("list", config_path, vault_name)
    vaults = _vault_paths(config)
    rows = []
    for collection in config.collections:
        status = collection_status(collection, vault_paths=vaults)
        rows.append(
            {
                "name": collection.name,
                "path": str(collection.path),
                "portability": collection.portability,
                "index_path": str(index_path_for(collection)),
                "indexed_at": status.indexed_at.isoformat() if status.indexed_at else None,
                "files": status.files,
                "chunks": status.chunks,
                "problem": status.problem,
            }
        )
    if as_json:
        typer.echo(json.dumps({"collections": rows}, indent=2))
        return
    if not rows:
        typer.echo(_NONE_CONFIGURED)
        return
    for row in rows:
        typer.echo(f"{row['name']}  {row['path']}  ({row['portability']})")
        if row["problem"]:
            typer.echo(f"  {row['problem']}")
        else:
            typer.echo(
                f"  indexed {row['indexed_at']}: {row['files']} files, {row['chunks']} chunks"
            )


@app.command(name="index")
def index_cmd(
    names: list[str] | None = typer.Argument(  # noqa: B008
        None, help="Collections to index; all of them when none is named."
    ),
    full: bool = typer.Option(False, "--full", help="Rebuild each index from nothing."),
    vault_name: str | None = typer.Option(None, "--vault", help=_VAULT_HELP),
    config_path: Path | None = typer.Option(None, "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """Build or update collection indexes; nothing is ever written into a collection's folder."""
    config = _load("index", config_path, vault_name)
    selected = _select("index", config.collections, list(names or []))
    vaults = _vault_paths(config)
    failed = 0
    for collection in selected:
        try:
            report = index_collection(collection, vault_paths=vaults, full=full)
        except CollectionError as exc:
            failed += 1
            typer.secho(f"{collection.name}: {exc}", fg=typer.colors.RED, err=True)
            continue
        typer.echo(_report_line(report))
    if failed:
        raise _fail("index", f"{failed} of {len(selected)} collection(s) not indexed", code=1)


@app.command(name="search")
def search_cmd(
    query: str = typer.Argument(..., help="Words to look for (keyword search)."),
    names: list[str] | None = typer.Option(  # noqa: B008
        None, "--collection", "-c", help="Search only this collection; repeatable."
    ),
    k: int = typer.Option(10, "-k", help=f"How many hits to print, 1 to {MAX_COLLECTION_HITS}."),
    as_json: bool = typer.Option(False, "--json", help="Print the search_collections output."),
    vault_name: str | None = typer.Option(None, "--vault", help=_VAULT_HELP),
    config_path: Path | None = typer.Option(None, "--config", help=_CONFIG_HELP),  # noqa: B008
) -> None:
    """Search collections by keyword, best hit first, with each hit's file and lines."""
    if not 1 <= k <= MAX_COLLECTION_HITS:
        raise _fail("search", f"-k must be between 1 and {MAX_COLLECTION_HITS}, got {k}")
    config = _load("search", config_path, vault_name)
    selected = _select("search", config.collections, list(names or []))
    output = search_collections(
        selected, query, k=k, withhold_bodies_for=(), vault_paths=_vault_paths(config)
    )
    if as_json:
        typer.echo(output.model_dump_json(indent=2))
    else:
        for hit in output.results:
            typer.echo("\n".join(_hit_text(hit)))
        if not output.results:
            typer.echo("no hits")
    for status in output.collections:
        if status.problem:
            typer.secho(f"{status.name}: {status.problem}", fg=typer.colors.YELLOW, err=True)
    if all(status.problem for status in output.collections):
        raise _fail("search", "none of the selected collections could be searched", code=1)


def register(parent_app: typer.Typer) -> None:
    """Attach the ``collections`` subcommand group."""
    parent_app.add_typer(app, name="collections")


__all__ = ["app", "register"]
