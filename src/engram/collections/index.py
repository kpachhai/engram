"""A collection's index: a SQLite file outside the folder, rebuilt from it at will (ADR 014).

:func:`index_collection` walks the folder and brings the index up to date, rereading only
the files whose size or modification time changed, all in one transaction. It is the only
writer, and it never writes inside the folder. :func:`open_index_readonly` and
:func:`read_status` are what a search uses; neither creates or changes anything.

The walk keeps to the folder: it does not follow symlinks, skips hidden files and
directories, skips files over ``max_file_bytes`` and files that are not UTF-8 text, and
refuses outright when more than ``max_files`` files match, rather than index part of them.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import re
import sqlite3
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from engram.collections.chunking import chunk_text
from engram.config.models import CollectionConfig, paths_overlap
from engram.errors import CollectionError

#: Bumped when the index's tables change; an index with another version is rebuilt.
SCHEMA_VERSION = 1

_MARKDOWN_SUFFIXES = frozenset({".md", ".markdown"})
_TOKENIZER = "porter unicode61 remove_diacritics 2"

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS files ("
    " path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,"
    " sha256 TEXT NOT NULL)",
    "CREATE TABLE IF NOT EXISTS chunks ("
    " id INTEGER PRIMARY KEY, path TEXT NOT NULL, heading TEXT,"
    " line_start INTEGER NOT NULL, line_end INTEGER NOT NULL, text TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS chunks_path ON chunks (path)",
    "CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts"
    f" USING fts5(heading, text, tokenize = '{_TOKENIZER}')",
)
_TABLES = ("chunk_fts", "chunks", "files", "meta")


@dataclass(slots=True)
class IndexReport:
    """What one :func:`index_collection` run found and changed."""

    name: str
    index_path: Path
    indexed_at: datetime
    files: int = 0
    added: int = 0
    updated: int = 0
    removed: int = 0
    unchanged: int = 0
    skipped_large: int = 0
    skipped_links: int = 0
    skipped_unreadable: int = 0
    chunks: int = 0
    rebuilt: bool = False


@dataclass(frozen=True, slots=True)
class IndexStatus:
    """What an index records about itself; ``None`` fields mean it has never been built."""

    indexed_at: datetime | None
    files: int
    chunks: int
    root: str | None
    schema_version: int | None


@dataclass(slots=True)
class _Walk:
    files: dict[str, os.stat_result] = field(default_factory=dict)
    skipped_large: int = 0
    skipped_links: int = 0


def default_index_path(name: str) -> Path:
    """``$XDG_CACHE_HOME/engram/collections/<name>.db``; ``~/.cache`` when the variable is unset."""
    cache = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache).expanduser() / "engram" / "collections" / f"{name}.db"


def index_path_for(config: CollectionConfig) -> Path:
    """Where ``config``'s index lives: its ``index_path``, or :func:`default_index_path`."""
    if config.index_path is not None:
        return config.index_path.expanduser()
    return default_index_path(config.name)


def collection_root(config: CollectionConfig) -> Path:
    """The collection's folder with symlinks resolved, as the index records it."""
    return Path(os.path.realpath(config.path.expanduser()))


def glob_regex(pattern: str) -> re.Pattern[str]:
    """Compile a ``/``-separated glob: ``*`` and ``?`` stay inside one directory, ``**`` crosses.

    ``**/`` also matches no directory at all, so ``**/*.md`` matches ``a.md`` and ``x/a.md``.
    """
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z", re.DOTALL)


def _walk(root: Path, config: CollectionConfig) -> _Walk:
    include = [glob_regex(p) for p in config.include]
    exclude = [glob_regex(p) for p in config.exclude]
    walk = _Walk()
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(current)
        kept: list[str] = []
        for dirname in dirnames:
            if dirname.startswith("."):
                continue
            if (base / dirname).is_symlink():
                walk.skipped_links += 1
                continue
            kept.append(dirname)
        dirnames[:] = sorted(kept)
        for filename in sorted(filenames):
            if filename.startswith("."):
                continue
            path = base / filename
            relative = path.relative_to(root).as_posix()
            if not any(p.match(relative) for p in include):
                continue
            if any(p.match(relative) for p in exclude):
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            if path.is_symlink():
                walk.skipped_links += 1
                continue
            if not path.is_file():
                continue
            if info.st_size > config.max_file_bytes:
                walk.skipped_large += 1
                continue
            walk.files[relative] = info
            if len(walk.files) > config.max_files:
                msg = (
                    f"collection {config.name!r}: more than {config.max_files} files match; "
                    "narrow `include`, add `exclude` patterns or raise `max_files`"
                )
                raise CollectionError(msg)
    return walk


def check_collection(config: CollectionConfig, vault_paths: Sequence[Path]) -> tuple[Path, Path]:
    """Return ``(root, index_path)``, or raise :class:`CollectionError` naming what is wrong.

    The folder must exist, must not be, hold or sit inside any of ``vault_paths``, and must
    not hold its own index.
    """
    root = collection_root(config)
    if not root.is_dir():
        msg = f"collection {config.name!r}: {config.path} is not a directory"
        raise CollectionError(msg)
    for vault in vault_paths:
        if paths_overlap(root, vault):
            msg = (
                f"collection {config.name!r} overlaps a vault at {vault}: a collection may "
                "not contain, or sit inside, a vault"
            )
            raise CollectionError(msg)
    index_path = index_path_for(config)
    if Path(os.path.realpath(index_path.parent)).is_relative_to(root):
        msg = (
            f"collection {config.name!r}: its index {index_path} would sit inside the folder; "
            "engram never writes into a collection, so set `index_path` elsewhere"
        )
        raise CollectionError(msg)
    return root, index_path


@contextlib.contextmanager
def _index_lock(index_path: Path, name: str) -> Iterator[None]:
    lock_path = index_path.with_name(index_path.name + ".lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            msg = f"collection {name!r} is being indexed by another process; try again shortly"
            raise CollectionError(msg) from exc
        yield
    finally:
        os.close(fd)


def _read_meta(conn: sqlite3.Connection) -> dict[str, str]:
    try:
        return dict(conn.execute("SELECT key, value FROM meta").fetchall())
    except sqlite3.OperationalError:
        return {}


def _create(conn: sqlite3.Connection, *, drop: bool) -> None:
    if drop:
        for table in _TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
    try:
        for statement in _SCHEMA:
            conn.execute(statement)
    except sqlite3.OperationalError as exc:
        msg = f"this Python's SQLite cannot build a collection index (FTS5 is needed): {exc}"
        raise CollectionError(msg) from exc


def _read_text(path: Path) -> tuple[str, str] | None:
    """The file's text and sha256, or ``None`` when it cannot be read as UTF-8 text."""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in data:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text, hashlib.sha256(data).hexdigest()


def _replace_file(conn: sqlite3.Connection, relative: str, text: str, *, markdown: bool) -> int:
    _delete_file(conn, relative)
    count = 0
    for chunk in chunk_text(text, markdown=markdown):
        cursor = conn.execute(
            "INSERT INTO chunks (path, heading, line_start, line_end, text) VALUES (?, ?, ?, ?, ?)",
            (relative, chunk.heading, chunk.line_start, chunk.line_end, chunk.text),
        )
        conn.execute(
            "INSERT INTO chunk_fts (rowid, heading, text) VALUES (?, ?, ?)",
            (cursor.lastrowid, chunk.heading or "", chunk.text),
        )
        count += 1
    return count


def _delete_file(conn: sqlite3.Connection, relative: str) -> None:
    conn.execute(
        "DELETE FROM chunk_fts WHERE rowid IN (SELECT id FROM chunks WHERE path = ?)", (relative,)
    )
    conn.execute("DELETE FROM chunks WHERE path = ?", (relative,))


def index_collection(
    config: CollectionConfig,
    *,
    vault_paths: Sequence[Path],
    full: bool = False,
    now: datetime | None = None,
) -> IndexReport:
    """Bring ``config``'s index up to date with its folder and report what changed.

    ``full`` rebuilds from nothing. An index built for another folder, or by another schema
    version, is rebuilt whatever ``full`` says. Raises :class:`CollectionError` when the
    folder is missing, overlaps a vault (``vault_paths``), would hold its own index, has
    too many files, or another process is indexing it.
    """
    root, index_path = check_collection(config, vault_paths)
    index_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    report = IndexReport(
        name=config.name, index_path=index_path, indexed_at=now or datetime.now(UTC)
    )
    with _index_lock(index_path, config.name):
        walk = _walk(root, config)
        report.skipped_large = walk.skipped_large
        report.skipped_links = walk.skipped_links
        conn = sqlite3.connect(index_path, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            meta = _read_meta(conn)
            rebuild = (
                full
                or meta.get("schema_version") != str(SCHEMA_VERSION)
                or meta.get("root") != str(root)
            )
            report.rebuilt = rebuild
            conn.execute("BEGIN IMMEDIATE")
            try:
                _create(conn, drop=rebuild)
                _sync_files(conn, root, config, walk, report)
                stamp = report.indexed_at.astimezone(UTC).isoformat()
                conn.executemany(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    [
                        ("schema_version", str(SCHEMA_VERSION)),
                        ("root", str(root)),
                        ("name", config.name),
                        ("indexed_at", stamp),
                    ],
                )
                report.files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
                report.chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()
    with contextlib.suppress(OSError):
        index_path.chmod(0o600)
    return report


def _sync_files(
    conn: sqlite3.Connection,
    root: Path,
    config: CollectionConfig,
    walk: _Walk,
    report: IndexReport,
) -> None:
    held = {
        row[0]: (row[1], row[2], row[3])
        for row in conn.execute("SELECT path, size, mtime_ns, sha256 FROM files")
    }
    for relative in sorted(set(held) - set(walk.files)):
        _delete_file(conn, relative)
        conn.execute("DELETE FROM files WHERE path = ?", (relative,))
        report.removed += 1
    for relative, info in walk.files.items():
        previous = held.get(relative)
        if previous is not None and previous[:2] == (info.st_size, info.st_mtime_ns):
            report.unchanged += 1
            continue
        read = _read_text(root / relative)
        if read is None:
            report.skipped_unreadable += 1
            if previous is not None:
                _delete_file(conn, relative)
                conn.execute("DELETE FROM files WHERE path = ?", (relative,))
                report.removed += 1
            continue
        text, digest = read
        conn.execute(
            "INSERT OR REPLACE INTO files (path, size, mtime_ns, sha256) VALUES (?, ?, ?, ?)",
            (relative, info.st_size, info.st_mtime_ns, digest),
        )
        if previous is not None and previous[2] == digest:
            report.unchanged += 1
            continue
        markdown = Path(relative).suffix.lower() in _MARKDOWN_SUFFIXES
        _replace_file(conn, relative, text, markdown=markdown)
        if previous is None:
            report.added += 1
        else:
            report.updated += 1


def open_index_readonly(index_path: Path) -> sqlite3.Connection | None:
    """Open the index for reading, or ``None`` when it has never been built."""
    if not index_path.is_file():
        return None
    conn = sqlite3.connect(f"{index_path.resolve().as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA query_only = ON")
    return conn


def read_status(conn: sqlite3.Connection) -> IndexStatus:
    """What the open index records: when it was built, for which folder, and its size."""
    meta = _read_meta(conn)
    indexed_at = meta.get("indexed_at")
    version = meta.get("schema_version")
    try:
        files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    except sqlite3.OperationalError:
        files = chunks = 0
    return IndexStatus(
        indexed_at=datetime.fromisoformat(indexed_at) if indexed_at else None,
        files=files,
        chunks=chunks,
        root=meta.get("root"),
        schema_version=int(version) if version and version.isdigit() else None,
    )


__all__ = [
    "SCHEMA_VERSION",
    "IndexReport",
    "IndexStatus",
    "check_collection",
    "collection_root",
    "default_index_path",
    "glob_regex",
    "index_collection",
    "index_path_for",
    "open_index_readonly",
    "read_status",
]
