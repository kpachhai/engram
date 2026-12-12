"""Memory files: a small path-addressed text store kept as thoughts in a vault.

Some clients give the model a file-shaped memory: it views a directory, creates a file,
replaces a string in it, inserts a line, deletes or renames. :mod:`engram.memfiles.store`
serves that command set over a vault, so what a model writes there is a thought engram
can search, brief from and sync like any other, and markdown stays the source of truth.

The command set is client-neutral; a thin wrapper for a particular client's tool lives
under :mod:`engram.adapters`.
"""

from __future__ import annotations

from engram.memfiles.store import (
    COMMANDS,
    ROOT,
    SOURCE,
    TAG,
    CommandResult,
    MemoryFileError,
    MemoryFileStore,
    aexecute,
    execute,
    normalise_path,
)

__all__ = [
    "COMMANDS",
    "ROOT",
    "SOURCE",
    "TAG",
    "CommandResult",
    "MemoryFileError",
    "MemoryFileStore",
    "aexecute",
    "execute",
    "normalise_path",
]
