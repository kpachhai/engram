"""engram CLI entry point.

This module exposes a single Typer ``app`` registered as the ``engram``
console script in :mod:`pyproject.toml`. Each subcommand lives in a sibling
module of ``engram.cli`` and attaches to ``app`` through its ``register``
function.
"""

from __future__ import annotations

import typer

from engram import __version__

app = typer.Typer(
    name="engram",
    help="Personal AI memory backend - portable, sovereign, protocol-compatible.",
    no_args_is_help=True,
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    """Print the installed engram version and exit.

    Wired up via ``--version`` / ``-V`` on the root command.
    """
    if value:
        typer.echo(f"engram {__version__}")
        raise typer.Exit


@app.callback()
def _root(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show engram version and exit.",
    ),
) -> None:
    """Root callback. Subcommands attach below from sibling modules."""
    del version  # consumed via callback


# Register subcommands. Each module exposes a `register(app)` function so we
# can keep this top-level file as the single integration point and avoid
# circular imports.
from engram.cli import brief as _brief_cmd  # noqa: E402
from engram.cli import bundle as _bundle_cmd  # noqa: E402
from engram.cli import clone as _clone_cmd  # noqa: E402
from engram.cli import collections as _collections_cmd  # noqa: E402
from engram.cli import consolidate as _consolidate_cmd  # noqa: E402
from engram.cli import daemon as _daemon_cmd  # noqa: E402
from engram.cli import delete as _delete_cmd  # noqa: E402
from engram.cli import doctor as _doctor_cmd  # noqa: E402
from engram.cli import entities as _entities_cmd  # noqa: E402
from engram.cli import harvest as _harvest_cmd  # noqa: E402
from engram.cli import import_memory_graph as _import_memory_graph_cmd  # noqa: E402
from engram.cli import ingest as _ingest_cmd  # noqa: E402
from engram.cli import init as _init_cmd  # noqa: E402
from engram.cli import move_thought as _move_thought_cmd  # noqa: E402
from engram.cli import reindex as _reindex_cmd  # noqa: E402
from engram.cli import serve as _serve_cmd  # noqa: E402
from engram.cli import sync as _sync_cmd  # noqa: E402
from engram.cli import team_vault as _team_vault_cmd  # noqa: E402
from engram.cli import verify as _verify_cmd  # noqa: E402

_init_cmd.register(app)
_doctor_cmd.register(app)
_reindex_cmd.register(app)
_serve_cmd.register(app)
_daemon_cmd.register(app)
_clone_cmd.register(app)
_sync_cmd.register(app)
_bundle_cmd.register(app)
_import_memory_graph_cmd.register(app)
_team_vault_cmd.register(app)
_delete_cmd.register(app)
_consolidate_cmd.register(app)
_move_thought_cmd.register(app)
_brief_cmd.register(app)
_harvest_cmd.register(app)
_verify_cmd.register(app)
_collections_cmd.register(app)
_ingest_cmd.register(app)
_entities_cmd.register(app)


__all__ = ["app"]
