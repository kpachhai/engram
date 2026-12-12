"""The ingest inbox: one folder whose files ``engram ingest --inbox`` takes in (ADR 015).

The inbox is confined to itself. Only regular files directly inside it are read, each
opened relative to the folder with ``O_NOFOLLOW``, so a symlink, a subdirectory, a hidden
file or a name that points elsewhere is never followed or read. A file still being
written (a browser's partial download, a file modified within the settle time) waits for a
later pass. A file taken in moves to ``.ingested/``; one that failed moves to ``.failed/``
beside a note saying why; neither is read again. The folder may not be, contain or sit
inside a vault, so an inbox can never read a vault's own files.

The inbox runs in the ``engram ingest`` process the user starts, never inside the vault's
daemon: its files are untrusted documents, and they are parsed away from the process that
holds the vault.
"""

from __future__ import annotations

import contextlib
import os
import sys
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from engram.config.models import paths_overlap
from engram.errors import IngestError
from engram.ingest.reading import read_regular
from engram.utils.atomic_write import atomic_write_text

INGESTED_DIR: Final[str] = ".ingested"
FAILED_DIR: Final[str] = ".failed"
#: Seconds a file must sit unmodified before the inbox reads it.
DEFAULT_SETTLE_SECONDS: Final[float] = 5.0
#: Name endings of files a browser or editor is still writing.
PARTIAL_SUFFIXES: Final[tuple[str, ...]] = (
    ".crdownload",
    ".part",
    ".partial",
    ".download",
    ".tmp",
    ".swp",
)
_FAILURE_NOTE_SUFFIX: Final[str] = ".error.txt"

Settled = Literal["ingested", "failed"]


@dataclass(frozen=True)
class InboxFile:
    """A file waiting in the inbox: its name, directly inside the folder, and its size."""

    name: str
    size: int


def default_inbox_dir() -> Path:
    """``inbox/`` under engram's per-user data directory."""
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "engram" / "inbox"


def prepare_inbox(inbox: Path, *, vault_paths: Sequence[Path]) -> Path:
    """``inbox`` resolved, created when missing (readable by its owner alone), and checked.

    Raises:
        IngestError: when the folder overlaps a vault or is not a directory.
    """
    resolved = inbox.expanduser().resolve()
    for vault in vault_paths:
        if paths_overlap(resolved, vault):
            msg = f"the inbox {resolved} overlaps the vault at {vault}; choose another folder"
            raise IngestError(msg)
    try:
        resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        msg = f"the inbox {resolved} could not be created ({exc.strerror or exc})"
        raise IngestError(msg) from exc
    if not resolved.is_dir():
        msg = f"the inbox {resolved} is not a directory"
        raise IngestError(msg)
    return resolved


def is_partial(name: str) -> bool:
    """Whether ``name`` looks like a file still being written."""
    return name.lower().endswith(PARTIAL_SUFFIXES)


def pending_files(
    inbox: Path, *, settle_seconds: float = DEFAULT_SETTLE_SECONDS, now: float | None = None
) -> list[InboxFile]:
    """The files the inbox would take in now, by name.

    Hidden names, symlinks, directories and anything else that is not a regular file, and
    files still being written, are left where they are.
    """
    clock = time.time() if now is None else now
    found: list[InboxFile] = []
    with os.scandir(inbox) as entries:
        for entry in entries:
            if entry.name.startswith(".") or is_partial(entry.name):
                continue
            if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                continue
            info = entry.stat(follow_symlinks=False)
            if clock - info.st_mtime < settle_seconds:
                continue
            found.append(InboxFile(name=entry.name, size=info.st_size))
    return sorted(found, key=lambda item: item.name)


@contextlib.contextmanager
def _directory(path: Path) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        yield fd
    finally:
        os.close(fd)


def _plain_name(name: str) -> str:
    if not name or name in {".", ".."} or "/" in name or os.sep in name or "\0" in name:
        msg = f"{name!r} is not a file name directly inside the inbox"
        raise IngestError(msg)
    return name


def read_inbox_file(inbox: Path, name: str, *, max_bytes: int) -> bytes:
    """The bytes of regular file ``name`` directly inside ``inbox``, never through a link.

    Raises:
        IngestError: when ``name`` is not a plain file name, is a symlink or not a regular
            file, is larger than ``max_bytes``, or cannot be read.
    """
    _plain_name(name)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with _directory(inbox) as dir_fd:
            fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        msg = f"{name}: could not be opened ({exc.strerror or exc}); a symlink is never followed"
        raise IngestError(msg) from exc
    return read_regular(fd, name, max_bytes=max_bytes)


def settle_file(inbox: Path, name: str, outcome: Settled, *, note: str | None = None) -> str:
    """Move ``name`` into ``.ingested/`` or ``.failed/``; return the name it was given there.

    A failure's ``note`` is written beside the moved file. A name already taken there gets
    the time appended, so nothing earlier is overwritten.
    """
    _plain_name(name)
    folder = inbox / (INGESTED_DIR if outcome == "ingested" else FAILED_DIR)
    folder.mkdir(mode=0o700, exist_ok=True)
    target = name
    if (folder / target).exists() or (folder / target).is_symlink():
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        stem, dot, suffix = name.rpartition(".")
        target = f"{stem}.{stamp}.{suffix}" if dot and stem else f"{name}.{stamp}"
    with _directory(inbox) as src_fd, _directory(folder) as dst_fd:
        os.rename(name, target, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
    if outcome == "failed" and note:
        atomic_write_text(folder / f"{target}{_FAILURE_NOTE_SUFFIX}", note.rstrip() + "\n")
    return target


__all__ = [
    "DEFAULT_SETTLE_SECONDS",
    "FAILED_DIR",
    "INGESTED_DIR",
    "PARTIAL_SUFFIXES",
    "InboxFile",
    "Settled",
    "default_inbox_dir",
    "is_partial",
    "pending_files",
    "prepare_inbox",
    "read_inbox_file",
    "settle_file",
]
