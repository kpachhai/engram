"""``engram entities`` - the entities a vault's thoughts name, or the thoughts naming one.

With no argument it prints each entity and how many thoughts name it, most named first, as
``thought_stats`` reports ``by_entity``. With a NAME it prints the thoughts that name that
entity, newest first, matched as ``Filter.entity`` matches: case and spacing do not matter,
and a part of a name matches nothing.

What it reads follows ``engram brief``: ``block`` thoughts never appear; ``sensitive`` ones
only with ``--include-sensitive``; a tier the per-user ``mcp.withhold_bodies_for`` withholds
never does, since the names of what a thought is about say much of what it says.

The command opens the index read-only, so it is safe beside a running daemon, and it loads
no embedding model.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import typer

from engram.config.loader import load_config
from engram.config.models import EffectiveConfig
from engram.context.reader import ReadOnlyVaultReader
from engram.errors import ConfigError
from engram.errors import IndexError as EngramIndexError
from engram.models.entities import normalise_entity
from engram.models.frontmatter import Portability
from engram.models.mcp import Filter
from engram.models.thought import Thought, is_withheld
from engram.storage.sqlite import open_connection_readonly
from engram.storage.sqlite_queries import entity_counts

_COMMAND = "engram entities"
#: Longest line of a thought's text printed in the text format.
_TEXT_CHARS = 100
#: Most entities or thoughts one run prints.
_MAX_LIMIT = 500


class _EntitiesError(Exception):
    """Why the command could not run, worded for the user."""


def register(app: typer.Typer) -> None:
    """Attach the ``entities`` subcommand."""

    @app.command(name="entities")
    def entities_cmd(
        name: str | None = typer.Argument(
            None,
            help="An entity; print the thoughts that name it. Omit to list the entities.",
        ),
        limit: int = typer.Option(
            20, "--limit", help=f"Most entities or thoughts to print, 1 to {_MAX_LIMIT}."
        ),
        include_sensitive: bool = typer.Option(
            False,
            "--include-sensitive",
            help="Also read sensitive thoughts. Block thoughts are never read.",
        ),
        as_json: bool = typer.Option(False, "--json", help="Print JSON instead of text."),
        vault_name: str | None = typer.Option(
            None, "--vault", help="Which vault from the per-user vaults: list to read."
        ),
        config_path: Path | None = typer.Option(  # noqa: B008
            None,
            "--config",
            help="Path to a vault's engram.config.yaml; bypasses per-user vaults: list.",
        ),
    ) -> None:
        """List the entities thoughts name, or the thoughts that name one entity.

        Reads the index read-only, so it is safe while the daemon runs.
        """
        try:
            _check(name, limit)
            config = _load(config_path, vault_name)
            tiers = _tiers(config, include_sensitive=include_sensitive)
            if name is None:
                counts = _counts(config, tiers, limit)
                _print_counts(counts, as_json=as_json)
            else:
                thoughts, total = _named(config, tiers, name, limit)
                _print_thoughts(normalise_entity(name), thoughts, total, as_json=as_json)
        except _EntitiesError as exc:
            typer.secho(f"{_COMMAND}: {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(2) from exc


def _check(name: str | None, limit: int) -> None:
    if not 1 <= limit <= _MAX_LIMIT:
        msg = f"--limit must be between 1 and {_MAX_LIMIT}; got {limit}"
        raise _EntitiesError(msg)
    if name is not None and not name.strip():
        msg = "the entity name is blank"
        raise _EntitiesError(msg)


def _load(config_path: Path | None, vault_name: str | None) -> EffectiveConfig:
    try:
        return load_config(explicit_vault_config=config_path, vault_name=vault_name)
    except ConfigError as exc:
        raise _EntitiesError(str(exc)) from exc


def _tiers(config: EffectiveConfig, *, include_sensitive: bool) -> list[Portability]:
    """The tiers this run reads: never block, sensitive on request, none the config withholds."""
    allowed: list[Portability] = ["portable", "sensitive"] if include_sensitive else ["portable"]
    return [tier for tier in allowed if not is_withheld(tier, config.mcp.withhold_bodies_for)]


def _counts(config: EffectiveConfig, tiers: list[Portability], limit: int) -> dict[str, int]:
    if not tiers:
        return {}
    excluded = [tier for tier in ("portable", "sensitive", "block") if tier not in tiers]
    conn = _open(config)
    try:
        return entity_counts(conn, exclude_portability=excluded, limit=limit)
    finally:
        conn.close()


def _named(
    config: EffectiveConfig, tiers: list[Portability], name: str, limit: int
) -> tuple[list[Thought], int]:
    if not tiers:
        return [], 0
    conn = _open(config)
    try:
        reader = ReadOnlyVaultReader(conn, config.thoughts_dir, config.vault_name)
        return reader.list_thoughts(
            filter_=Filter(entity=name, portability=list(tiers)),
            limit=limit,
            offset=0,
            sort="created_at_desc",
        )
    finally:
        conn.close()


def _open(config: EffectiveConfig) -> sqlite3.Connection:
    """The vault's index, read-only."""
    try:
        return open_connection_readonly(config.index_dir / "engram.db")
    except EngramIndexError as exc:
        raise _EntitiesError(str(exc)) from exc


def _print_counts(counts: dict[str, int], *, as_json: bool) -> None:
    if as_json:
        typer.echo(json.dumps([{"entity": key, "thoughts": n} for key, n in counts.items()]))
        return
    if not counts:
        typer.echo("No thought names an entity.")
        return
    width = max(len(str(n)) for n in counts.values())
    for entity, count in counts.items():
        typer.echo(f"{count:>{width}}  {entity}")


def _print_thoughts(name: str, thoughts: list[Thought], total: int, *, as_json: bool) -> None:
    if as_json:
        rows = [
            {
                "id": str(thought.id),
                "prefix": thought.prefix,
                "portability": thought.portability,
                "created_at": thought.created_at.isoformat(),
                "entities": thought.entities or [],
                "text": thought.content,
            }
            for thought in thoughts
        ]
        typer.echo(json.dumps({"entity": name, "total": total, "thoughts": rows}))
        return
    if not thoughts:
        typer.echo(f"No thought names {name!r}.")
        return
    for thought in thoughts:
        typer.echo(
            f"{thought.created_at.date().isoformat()}  {thought.id}  "
            f"[{thought.prefix}] {_first_line(thought.content)}"
        )
    if total > len(thoughts):
        typer.echo(f"... {total - len(thoughts)} more; raise --limit to see them.")


def _first_line(text: str) -> str:
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    return line if len(line) <= _TEXT_CHARS else line[: _TEXT_CHARS - 3] + "..."


__all__ = ["register"]
