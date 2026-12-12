"""Harvest scan state: which transcripts were read, and which proposals they gave.

The state lives in ``<vault>/.indexes/harvest/scanned.json``, beside the reports. Each
transcript is keyed by its absolute path (per-machine state, never synced) and records its
size, its modification time in nanoseconds and the ids of the proposals it gave. A file
whose size and time still match is not read again; a file that changed is read again and
only proposals with ids not seen before are new. Every recorded id counts as seen, whatever
became of its proposal, so a rejected proposal is not offered twice. Moving
``scanned.json`` aside starts over from scratch.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from engram.errors import HarvestError
from engram.harvest.report import file_error_reason, harvest_dir
from engram.utils.atomic_write import atomic_write_text

_STATE_FILE: Final[str] = "scanned.json"
_LOCK_FILE: Final[str] = "scan.lock"
_LOCK_FILE_MODE: Final[int] = 0o600
_LOCK_POLL_SECONDS: Final[float] = 0.1


class ScannedFile(BaseModel):
    """What one transcript gave the last time it was scanned."""

    model_config = ConfigDict(extra="forbid")

    #: Size and time are recorded once every proposal from the file is written; ``None``
    #: means a scan stopped part-way through it, so the next scan reads it again.
    size: int | None
    mtime_ns: int | None
    proposal_ids: list[str] = Field(default_factory=list)
    #: Written by versions that had a model-backed extractor; read and ignored so their
    #: state files still load.
    llm_pass: bool = False


class _StateFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    files: dict[str, ScannedFile] = Field(default_factory=dict)


#: Every field name in the state; a transcript path keying ``files`` is not one of them.
_STATE_FIELDS: Final[frozenset[str]] = frozenset(
    {*_StateFile.model_fields, *ScannedFile.model_fields}
)


def _key(path: Path) -> str:
    return str(path.resolve())


class ScanState:
    """The scan state of one vault, loaded from and saved to ``scanned.json``."""

    def __init__(self, path: Path, files: dict[str, ScannedFile]) -> None:
        """Wrap the state held in ``files``, stored at ``path``."""
        self.path = path
        self._files = files

    @classmethod
    def load(cls, index_dir: Path) -> ScanState:
        """The vault's scan state; empty when no scan has run yet.

        Raises:
            HarvestError: when ``scanned.json`` exists but cannot be read or parsed.
        """
        path = harvest_dir(index_dir) / _STATE_FILE
        if not path.exists():
            return cls(path, {})
        try:
            stored = _StateFile.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValidationError, ValueError) as exc:
            reason = file_error_reason(exc, _STATE_FIELDS)
            msg = (
                f"scan state at {path} is unreadable or invalid ({reason}); move it aside "
                "to scan every transcript again from scratch"
            )
            raise HarvestError(msg) from exc
        return cls(path, stored.files)

    def already_scanned(self, path: Path) -> bool:
        """Whether ``path`` has the size and modification time its last full scan saw."""
        entry = self._files.get(_key(path))
        if entry is None or entry.size is None or entry.mtime_ns is None:
            return False
        stat = path.stat()
        return stat.st_size == entry.size and stat.st_mtime_ns == entry.mtime_ns

    def seen_proposal_ids(self) -> set[str]:
        """The id of every proposal any scan has written to a report."""
        return {pid for entry in self._files.values() for pid in entry.proposal_ids}

    def record(
        self,
        path: Path,
        proposal_ids: Iterable[str],
        *,
        size: int | None,
        mtime_ns: int | None,
    ) -> None:
        """Remember ``path`` and its proposal ids, added to those recorded before.

        Pass ``size`` and ``mtime_ns`` only once every proposal from the file is written.
        """
        key = _key(path)
        previous = self._files.get(key)
        ids = list(previous.proposal_ids) if previous is not None else []
        for pid in proposal_ids:
            if pid not in ids:
                ids.append(pid)
        self._files[key] = ScannedFile(size=size, mtime_ns=mtime_ns, proposal_ids=ids)

    def add_proposal_ids(self, path: Path, proposal_ids: Iterable[str]) -> None:
        """Add ``proposal_ids`` to those recorded for ``path``, leaving its scan mark as it was.

        For ids written from somewhere other than a scan of ``path``, such as client
        proposals grounded against it: the file is still due the scan it was due before.
        """
        previous = self._files.get(_key(path))
        self.record(
            path,
            proposal_ids,
            size=previous.size if previous is not None else None,
            mtime_ns=previous.mtime_ns if previous is not None else None,
        )

    def save(self) -> None:
        """Write the state atomically."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stored = _StateFile(files=self._files)
        atomic_write_text(self.path, stored.model_dump_json(indent=2) + "\n")


def _try_lock(fd: int) -> bool:
    """Take the exclusive lock on ``fd`` without waiting; False when another holder has it."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


@contextlib.contextmanager
def _hold_lock(lock_path: Path, *, timeout: float, busy: str) -> Iterator[None]:
    """Hold the exclusive lock on ``lock_path``, waiting at most ``timeout`` seconds for it.

    A free lock is taken at once; a held one is polled every ``_LOCK_POLL_SECONDS`` until
    it frees or the time runs out. The kernel releases the lock when its holder exits,
    however it exits.

    Raises:
        HarvestError: with the message ``busy`` when the lock is still held after
            ``timeout`` seconds.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, _LOCK_FILE_MODE)
    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(fd):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HarvestError(busy)
            time.sleep(min(_LOCK_POLL_SECONDS, remaining))
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def scan_lock(index_dir: Path, *, timeout: float) -> Iterator[None]:
    """Hold the vault's harvest scan lock, waiting at most ``timeout`` seconds for it.

    Two scans at once (a session-end hook beside a manual scan, say) would each save the
    state they loaded and lose the other's record.

    Raises:
        HarvestError: when another scan still holds the lock after ``timeout`` seconds.
    """
    busy = "another harvest scan is running for this vault; run the scan again once it ends"
    with _hold_lock(harvest_dir(index_dir) / _LOCK_FILE, timeout=timeout, busy=busy):
        yield


@contextlib.contextmanager
def apply_lock(report_file: Path, *, timeout: float) -> Iterator[None]:
    """Hold the apply lock of the report at ``report_file``, waiting at most ``timeout`` seconds.

    Two applies on one report would interleave their rewrites, and the last writer could
    turn an ``applied`` status back to ``pending``. The lock file sits beside the real
    report file, symlinks resolved, named after it with ``.lock`` added: every path to one
    report shares one lock, and applies on different reports never wait on each other.
    Scans never rewrite an existing report and do not take it.

    Raises:
        HarvestError: when another apply still holds the lock after ``timeout`` seconds.
    """
    busy = "another harvest apply is running on this report; run apply again once it ends"
    real_file = report_file.resolve()
    lock_path = real_file.parent / f"{real_file.name}.lock"
    with _hold_lock(lock_path, timeout=timeout, busy=busy):
        yield


__all__ = ["ScanState", "ScannedFile", "apply_lock", "scan_lock"]
