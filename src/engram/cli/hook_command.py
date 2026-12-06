"""A command class for commands with a claude-hook format, which must never fail a session.

Click rejects an unknown option, a missing value or a value of the wrong type with exit 2
before the command runs. A Claude Code hook that exits 2 blocks what it hooks (a PreCompact
hook blocks compaction), so when the arguments select the claude-hook format the error
becomes one stderr line and exit 0, the same as every other hook failure.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any, ClassVar, Final, TextIO

# Typer is built on Click and depends on it; Click's own types name a bad command line.
import click
import typer
from typer.core import TyperCommand

#: The ``--format`` value that makes a command run as a Claude Code hook.
HOOK_FORMAT: Final[str] = "claude-hook"


class HookInputError(Exception):
    """The hook JSON on stdin is missing or malformed, worded for the user."""


class HookSafeCommand(TyperCommand):
    """A command whose bad command line, in claude-hook format, exits 0 with one stderr line.

    Subclasses set :attr:`command_name`, the prefix of that stderr line.
    """

    command_name: ClassVar[str] = "engram"

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Parse as Click does; report a usage error as a hook failure in claude-hook format."""
        # Click consumes ``args`` while it parses, so read the format first.
        hook_format = selects_hook_format(args)
        try:
            return super().parse_args(ctx, args)
        except click.UsageError as exc:
            if not hook_format:
                raise
            typer.echo(f"{self.command_name}: {one_line(exc)}", err=True)
            ctx.exit(0)


def selects_hook_format(args: Sequence[str]) -> bool:
    """Whether the last ``--format`` in the raw arguments, the one Click keeps, is claude-hook."""
    chosen: str | None = None
    for index, arg in enumerate(args):
        if arg == "--format" and index + 1 < len(args):
            chosen = args[index + 1]
        elif arg.startswith("--format="):
            chosen = arg.removeprefix("--format=")
    return chosen == HOOK_FORMAT


def one_line(exc: Exception) -> str:
    """``exc``'s message on one line; its type name when it has none.

    A Click error's own formatting names the option a bad value was given for.
    """
    message = exc.format_message() if isinstance(exc, click.ClickException) else str(exc)
    return " ".join(message.split()) or type(exc).__name__


def read_hook_input(stream: TextIO | None) -> dict[str, Any]:
    """The JSON object a hook receives on ``stream`` (stdin, which is None when closed).

    Raises:
        HookInputError: when there is no input, it is not JSON, or it is not an object.
    """
    if stream is None:
        msg = "no hook input on stdin"
        raise HookInputError(msg)
    if stream.isatty():
        # Reading a terminal would wait for input that a hook run never types.
        msg = "claude-hook reads the hook's JSON from stdin; none was piped in"
        raise HookInputError(msg)
    raw = stream.read()
    if not raw.strip():
        msg = "no hook input on stdin"
        raise HookInputError(msg)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        msg = "the hook input on stdin is not JSON"
        raise HookInputError(msg) from exc
    if not isinstance(payload, dict):
        msg = "the hook input on stdin is not a JSON object"
        raise HookInputError(msg)
    return payload


__all__ = [
    "HOOK_FORMAT",
    "HookInputError",
    "HookSafeCommand",
    "one_line",
    "read_hook_input",
    "selects_hook_format",
]
