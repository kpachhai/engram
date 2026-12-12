"""``engram brief`` - print the session brief, or hand it to Claude Code as a SessionStart hook.

The brief is the one ``get_context`` returns: core thoughts, open loops, recent decisions and
lessons, and the thoughts matching a query. ``block`` thoughts never appear; ``sensitive``
ones only with ``--include-sensitive``; a tier the per-user ``mcp.withhold_bodies_for``
withholds never does, in any format, since the hook format hands the brief to a model.

The command opens the index read-only (:func:`~engram.storage.sqlite.open_connection_readonly`),
so it is safe beside a running daemon, and it loads no embedding model: the Relevant section
ranks by keyword.

``--format claude-hook`` reads the hook's JSON from stdin and prints one
``hookSpecificOutput`` object whose ``additionalContext`` is the brief, or nothing when the
brief has no thought. It never fails the session: every error exits 0 with nothing on stdout
and one line on stderr. Its query, unless ``--query`` is given, is the name of the git
top-level directory holding the hook's ``cwd``, or the name of ``cwd`` itself; the hook's
``source`` (startup, resume, clear, compact, fork) does not change the brief. Claude Code
moves a hook string over 10,000 characters to a file and shows the model only a preview, so
this format caps the budget at :data:`HOOK_MAX_CHARS`.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TextIO

import typer

from engram.cli.hook_command import HOOK_FORMAT, HookSafeCommand, one_line, read_hook_input
from engram.config.loader import load_config
from engram.config.models import MAX_BRIEF_MAX_CHARS, MIN_BRIEF_MAX_CHARS, EffectiveConfig
from engram.context import Brief, brief_payload, build_brief
from engram.context.reader import ReadOnlyVaultReader
from engram.errors import ConfigError
from engram.errors import IndexError as EngramIndexError
from engram.harvest.report import count_pending_proposals
from engram.models.mcp import ContextOutput
from engram.storage.sqlite import open_connection_readonly
from engram.utils.run_command import run

#: Largest brief the claude-hook format emits, under Claude Code's 10,000-character hook limit.
HOOK_MAX_CHARS = 9000

#: How long the claude-hook format waits for git to name the project directory.
_GIT_TIMEOUT_SECONDS = 2.0

_COMMAND = "engram brief"


class BriefFormat(StrEnum):
    """How ``engram brief`` prints the brief."""

    TEXT = "text"
    JSON = "json"
    CLAUDE_HOOK = HOOK_FORMAT


class _BriefError(Exception):
    """Why the brief could not be built, worded for the user."""


class _BriefCommand(HookSafeCommand):
    """The ``brief`` command; in claude-hook format a bad command line exits 0 too."""

    command_name = _COMMAND


def register(app: typer.Typer) -> None:
    """Attach the ``brief`` subcommand."""

    @app.command(name="brief", cls=_BriefCommand)
    def brief_cmd(
        query: str | None = typer.Option(
            None,
            "--query",
            help=(
                "Words the Relevant section matches (keyword search). In claude-hook "
                "format it defaults to the project's directory name."
            ),
        ),
        max_chars: int | None = typer.Option(
            None,
            "--max-chars",
            help=(
                f"Character budget for the whole brief, {MIN_BRIEF_MAX_CHARS} to "
                f"{MAX_BRIEF_MAX_CHARS}; default: max_chars in the brief: config block. "
                f"claude-hook caps it at {HOOK_MAX_CHARS}."
            ),
        ),
        include_sensitive: bool = typer.Option(
            False,
            "--include-sensitive",
            help="Also include sensitive thoughts. Block thoughts are never included.",
        ),
        output_format: BriefFormat = typer.Option(  # noqa: B008
            BriefFormat.TEXT,
            "--format",
            help=(
                "text, json (the get_context fields), or claude-hook (a SessionStart "
                "hook: reads the hook JSON on stdin and never fails the session)."
            ),
        ),
        vault_name: str | None = typer.Option(
            None,
            "--vault",
            help="Which vault from the per-user vaults: list to read.",
        ),
        config_path: Path | None = typer.Option(  # noqa: B008
            None,
            "--config",
            help="Path to a vault's engram.config.yaml; bypasses per-user vaults: list.",
        ),
    ) -> None:
        """Print the session brief: core thoughts, open loops, recent work, query matches.

        Reads the index read-only, so it is safe while the daemon runs.
        """
        if output_format is BriefFormat.CLAUDE_HOOK:
            _run_hook(
                query=query,
                max_chars=max_chars,
                include_sensitive=include_sensitive,
                vault_name=vault_name,
                config_path=config_path,
            )
            return
        try:
            budget = _checked_max_chars(max_chars)
            config = _load(config_path, vault_name)
            brief = _build(
                config,
                query=query,
                max_chars=budget,
                include_sensitive=include_sensitive,
            )
        except _BriefError as exc:
            typer.secho(f"{_COMMAND}: {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(2) from exc
        if output_format is BriefFormat.JSON:
            # Built through the tool's output model, so the CLI's json is the tool's.
            output = ContextOutput(**brief_payload(brief)).model_dump(mode="json")
            typer.echo(json.dumps(output))
        else:
            typer.echo(brief.text)


def _run_hook(
    *,
    query: str | None,
    max_chars: int | None,
    include_sensitive: bool,
    vault_name: str | None,
    config_path: Path | None,
) -> None:
    """Print the hook object, or nothing; never raise, so the session always starts."""
    try:
        cwd = _hook_cwd(sys.stdin)
        budget = _checked_max_chars(max_chars)
        config = _load(config_path, vault_name)
        if budget is None:
            budget = config.brief.max_chars
        brief = _build(
            config,
            query=query if query is not None else _project_name(cwd),
            max_chars=min(budget, HOOK_MAX_CHARS),
            include_sensitive=include_sensitive,
        )
    except Exception as exc:  # the hook must never fail the session, whatever went wrong
        typer.echo(f"{_COMMAND}: {one_line(exc)}", err=True)
        return
    if not brief.included_ids:
        return
    output = {
        "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": brief.text}
    }
    typer.echo(json.dumps(output))


def _hook_cwd(stream: TextIO | None) -> str:
    """The ``cwd`` field of the hook JSON on ``stream`` (stdin, which is None when closed)."""
    cwd = read_hook_input(stream).get("cwd")
    if not isinstance(cwd, str) or not cwd.strip():
        msg = "the hook input on stdin has no cwd"
        raise _BriefError(msg)
    return cwd


def _project_name(cwd: str) -> str:
    """The name of the git top-level directory holding ``cwd``, else the name of ``cwd``."""
    try:
        result = run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return Path(cwd).name
    top_level = result.stdout.strip()
    if result.returncode == 0 and top_level:
        return Path(top_level).name
    return Path(cwd).name


def _checked_max_chars(max_chars: int | None) -> int | None:
    if max_chars is not None and not MIN_BRIEF_MAX_CHARS <= max_chars <= MAX_BRIEF_MAX_CHARS:
        msg = (
            f"--max-chars must be between {MIN_BRIEF_MAX_CHARS} and {MAX_BRIEF_MAX_CHARS}; "
            f"got {max_chars}"
        )
        raise _BriefError(msg)
    return max_chars


def _load(config_path: Path | None, vault_name: str | None) -> EffectiveConfig:
    try:
        return load_config(explicit_vault_config=config_path, vault_name=vault_name)
    except ConfigError as exc:
        raise _BriefError(str(exc)) from exc


def _build(
    config: EffectiveConfig,
    *,
    query: str | None,
    max_chars: int | None,
    include_sensitive: bool,
) -> Brief:
    """Build the brief over a read-only connection to the vault's index.

    The count of harvest proposals waiting for review comes from the vault's harvest reports.
    Tiers ``config.mcp.withhold_bodies_for`` withholds are not eligible.
    """
    try:
        conn = open_connection_readonly(config.index_dir / "engram.db")
    except EngramIndexError as exc:
        raise _BriefError(str(exc)) from exc
    try:
        reader = ReadOnlyVaultReader(conn, config.thoughts_dir, config.vault_name)
        return build_brief(
            reader,
            config=config.brief,
            query=query,
            now=datetime.now(UTC),
            include_sensitive=include_sensitive,
            withheld=config.mcp.withhold_bodies_for,
            max_chars=max_chars,
            pending_proposals=count_pending_proposals(
                config.index_dir, vault_name=config.vault_name
            ),
        )
    finally:
        conn.close()


__all__ = ["HOOK_MAX_CHARS", "BriefFormat", "register"]
