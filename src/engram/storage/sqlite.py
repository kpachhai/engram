"""SQLite + sqlite-vec connection factory and schema management.

The engram index has four core tables (``thoughts``, ``thought_embeddings``
virtual, ``thought_fts`` virtual, and ``thought_links``) plus an
implementation-detail table (``engram_settings``) that stores model name +
dimension so a startup mismatch can be detected and reported via
``engram doctor``.

The index is a cache that can always be rebuilt from the markdown, so its schema is
never upgraded in place. ``PRAGMA user_version`` records :data:`ENGRAM_SCHEMA_VERSION`
when the index is created, and every open refuses an index that records any other
version with an error naming ``engram reindex --full``, which deletes the index file
and builds a new one. Bump the version with any change to the DDL below.

A common deployment landmine: Python's stdlib ``sqlite3`` module is sometimes
built without ``--enable-loadable-sqlite-extensions``; on such builds
``sqlite-vec`` cannot load and engram cannot operate. The connection factory
raises a clear :class:`engram.errors.IndexError` with a remediation pointer
(use ``uv``-managed Python) when this is detected. A SQLite built without FTS5
gets the same treatment on a writable open, because the keyword index cannot be
created; the read-only open creates nothing and so never checks.
"""

from __future__ import annotations

import contextlib
import sqlite3
import sys
from pathlib import Path
from typing import Final

import sqlite_vec

from engram.errors import IndexError as EngramIndexError

#: Engram's own schema version (independent of sqlite-vec or sqlite engine versions). An
#: index that records any other version is refused; see :func:`open_connection`.
ENGRAM_SCHEMA_VERSION: Final[int] = 5

#: Default vector dimension; matches ``BAAI/bge-small-en-v1.5``.
DEFAULT_EMBEDDING_DIM: Final[int] = 384

#: SQLite database file mode (owner-only).
_DB_FILE_MODE: Final[int] = 0o600

#: Settings KV keys reserved at this layer.
SETTING_EMBEDDING_MODEL_NAME: Final[str] = "embedding_model_name"
SETTING_EMBEDDING_DIM: Final[str] = "embedding_dim"
SETTING_SQLITE_VEC_VERSION: Final[str] = "sqlite_vec_version"

_CREATE_THOUGHTS_TABLE = """
CREATE TABLE IF NOT EXISTS thoughts (
  id TEXT PRIMARY KEY,
  schema_version INTEGER NOT NULL DEFAULT 1,
  prefix TEXT NOT NULL,
  portability TEXT NOT NULL CHECK (portability IN ('portable', 'sensitive', 'block')),
  source TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  file_path TEXT NOT NULL UNIQUE,
  vault_name TEXT NOT NULL,
  tags TEXT,
  legacy_id TEXT,
  embedding_status TEXT NOT NULL DEFAULT 'ok'
    CHECK (embedding_status IN ('ok', 'pending', 'failed')),
  embedding_error TEXT,
  captured_by TEXT,
  entities TEXT
)
"""

_CREATE_THOUGHTS_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_thoughts_prefix ON thoughts(prefix)",
    "CREATE INDEX IF NOT EXISTS idx_thoughts_portability ON thoughts(portability)",
    "CREATE INDEX IF NOT EXISTS idx_thoughts_source ON thoughts(source)",
    "CREATE INDEX IF NOT EXISTS idx_thoughts_created_at ON thoughts(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_thoughts_vault_name ON thoughts(vault_name)",
    "CREATE INDEX IF NOT EXISTS idx_thoughts_embedding_status ON thoughts(embedding_status)",
    "CREATE INDEX IF NOT EXISTS idx_thoughts_fingerprint ON thoughts(fingerprint)",
)

#: Tokenizer of the keyword index: Porter stemming over unicode61 with diacritics
#: folded, so "retrying" finds "retry" and "cafe" finds "café".
_FTS_TOKENIZER = "porter unicode61 remove_diacritics 2"

#: Keyword index over the same thoughts. ``thought_id`` is stored but not
#: tokenized; ``prefix`` and ``tags`` are columns of their own so a query can
#: target them.
_CREATE_FTS_TABLE = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS thought_fts USING fts5("
    "thought_id UNINDEXED, prefix, tags, body, "
    f"tokenize = '{_FTS_TOKENIZER}')"
)

#: One row per typed link: ``from_id`` is the thought whose frontmatter records it. The
#: primary key answers "what does this thought link to"; the index on ``to_id`` answers
#: "what links here" (backlinks, ``Filter.unresolved``). Rows are regenerable from the
#: markdown, so nothing references ``thoughts``: a link may outlive its target, as the
#: frontmatter that records it does.
_CREATE_LINKS_TABLE = """
CREATE TABLE IF NOT EXISTS thought_links (
  from_id TEXT NOT NULL,
  to_id TEXT NOT NULL,
  link_type TEXT NOT NULL CHECK (link_type IN ('relates_to','resolves','derived_from')),
  PRIMARY KEY (from_id, to_id, link_type)
)
"""

_CREATE_LINKS_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_thought_links_to ON thought_links(to_id, link_type)"
)

_CREATE_SETTINGS_TABLE = """
CREATE TABLE IF NOT EXISTS engram_settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
)
"""


def _probe_extension_support() -> None:
    """Verify the running Python's sqlite3 module supports loadable extensions.

    Raises:
        IndexError: if extensions are not enabled (with a remediation pointer).
    """
    probe = sqlite3.connect(":memory:")
    try:
        probe.enable_load_extension(True)
    except (AttributeError, sqlite3.NotSupportedError) as exc:
        msg = (
            "Your Python's sqlite3 module was built without "
            "--enable-loadable-sqlite-extensions, so engram cannot load sqlite-vec. "
            "Use uv-managed Python (`uv python install 3.11`) or rebuild Python "
            "with the flag enabled."
        )
        raise EngramIndexError(msg) from exc
    finally:
        probe.close()


def _probe_fts5_support() -> None:
    """Verify the running SQLite can create the keyword-index table.

    Creates ``thought_fts`` itself (same columns and tokenizer) in a throwaway
    in-memory database, so a build without FTS5 is refused before any index file
    is touched instead of failing halfway through schema creation.

    Raises:
        IndexError: if FTS5 or its tokenizer is unavailable (with a remediation
            pointer and SQLite's own error, which says which of the two).
    """
    probe = sqlite3.connect(":memory:")
    try:
        probe.execute(_CREATE_FTS_TABLE)
    except sqlite3.OperationalError as exc:
        msg = (
            "Your Python's SQLite cannot create engram's keyword index (thought_fts): "
            f"FTS5 with the {_FTS_TOKENIZER} tokenizer is unavailable. Use uv-managed "
            "Python (`uv python install 3.11`), whose SQLite includes FTS5, or rebuild "
            f"SQLite with -DSQLITE_ENABLE_FTS5. SQLite said: {exc}"
        )
        raise EngramIndexError(msg) from exc
    finally:
        probe.close()


def open_connection(
    db_path: Path,
    *,
    embedding_dim: int = DEFAULT_EMBEDDING_DIM,
    embedding_model_name: str | None = None,
) -> sqlite3.Connection:
    """Open a SQLite connection at ``db_path`` with sqlite-vec loaded and schema present.

    Idempotent: re-opening an existing database is a no-op other than re-loading
    sqlite-vec. The caller is responsible for closing the returned connection.

    Args:
        db_path: Path to the SQLite database file. Parent directory will be
            created if missing.
        embedding_dim: Vector dimension for the ``thought_embeddings`` virtual
            table. Default 384 (BAAI/bge-small-en-v1.5). The dimension is
            persisted to the settings table; later opens with a different
            dimension raise unless an explicit reindex is performed.
        embedding_model_name: Optional model identifier to record in the
            settings table; ``engram doctor`` compares this against the
            current configured model.

    Raises:
        IndexError: if sqlite-vec cannot load, the index was built with another
            schema version, the embedding dimension disagrees with a
            previously-recorded value, or the SQLite engine lacks loadable
            extension support or FTS5.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not db_path.exists()

    _probe_extension_support()
    _probe_fts5_support()

    conn = sqlite3.connect(
        str(db_path),
        isolation_level=None,
        detect_types=sqlite3.PARSE_DECLTYPES,
    )
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        # Ride out brief SQLITE_BUSY windows (concurrent writer / WAL
        # checkpoint contention) before raising. Five seconds covers
        # typical contention; persistent failures still surface as
        # sqlite3.OperationalError on the caller's path.
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            conn.enable_load_extension(True)
            try:
                sqlite_vec.load(conn)
            finally:
                conn.enable_load_extension(False)
        except (sqlite3.OperationalError, OSError) as exc:
            msg = f"failed to load sqlite-vec extension: {exc}"
            raise EngramIndexError(msg) from exc

        _refuse_other_schema(conn, db_path)
        _create_schema(conn, embedding_dim=embedding_dim)
        _record_or_verify_settings(
            conn,
            embedding_dim=embedding_dim,
            embedding_model_name=embedding_model_name,
        )
    except Exception:
        conn.close()
        raise

    if is_new and sys.platform != "win32":
        with contextlib.suppress(OSError):
            db_path.chmod(_DB_FILE_MODE)

    return conn


def open_connection_readonly(db_path: Path) -> sqlite3.Connection:
    """Open an EXISTING index read-only (URI ``mode=ro``) with sqlite-vec loaded.

    Used by consolidation report mode so it can run safely beside a live
    daemon: a read-only connection can never become the second WAL writer.
    No schema creation or settings verification happens on this path, and there
    is no FTS5 check. An index built with another schema version is refused, as
    the writable open refuses it.

    Raises:
        IndexError: if the database does not exist, sqlite-vec cannot load,
            the index was built with another schema version, or the open/probe
            fails - notably when a leftover ``-wal`` needs recovery the read-only
            connection cannot perform (unclean daemon exit shape,
            SQLITE_READONLY_CANTINIT class).
    """
    if not db_path.exists():
        msg = (
            f"index database does not exist at {db_path}; "
            "run `engram serve` or `engram reindex --full` to build it"
        )
        raise EngramIndexError(msg)

    _probe_extension_support()

    try:
        conn = sqlite3.connect(
            f"file:{db_path}?mode=ro",
            uri=True,
            isolation_level=None,
            detect_types=sqlite3.PARSE_DECLTYPES,
        )
    except sqlite3.Error as exc:
        msg = f"failed to open {db_path} read-only: {exc}"
        raise EngramIndexError(msg) from exc
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        try:
            conn.enable_load_extension(True)
            try:
                sqlite_vec.load(conn)
            finally:
                conn.enable_load_extension(False)
        except (sqlite3.OperationalError, OSError) as exc:
            msg = f"failed to load sqlite-vec extension: {exc}"
            raise EngramIndexError(msg) from exc
        # Probe eagerly so corruption / WAL-recovery failures surface here
        # with a remediation message instead of at the first caller query.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        _refuse_other_schema(conn, db_path)
    except sqlite3.Error as exc:
        conn.close()
        msg = (
            f"cannot read {db_path} read-only: {exc}. The index may be "
            "corrupted or hold write-ahead-log state needing recovery "
            "(daemon exited uncleanly?); run `engram doctor`, or "
            "`engram reindex --full` to rebuild from markdown"
        )
        raise EngramIndexError(msg) from exc
    except Exception:
        conn.close()
        raise

    return conn


def _create_schema(conn: sqlite3.Connection, *, embedding_dim: int) -> None:
    """Create all engram tables idempotently."""
    conn.execute(_CREATE_THOUGHTS_TABLE)
    for ddl in _CREATE_THOUGHTS_INDEXES:
        conn.execute(ddl)
    # Virtual table dimension is part of the DDL; can't be parameterized.
    conn.execute(
        f"CREATE VIRTUAL TABLE IF NOT EXISTS thought_embeddings USING vec0("
        f"thought_id TEXT PRIMARY KEY, embedding FLOAT[{embedding_dim}])"
    )
    conn.execute(_CREATE_FTS_TABLE)
    conn.execute(_CREATE_LINKS_TABLE)
    conn.execute(_CREATE_LINKS_INDEX)
    conn.execute(_CREATE_SETTINGS_TABLE)
    conn.execute(f"PRAGMA user_version = {ENGRAM_SCHEMA_VERSION}")


def _refuse_other_schema(conn: sqlite3.Connection, db_path: Path) -> None:
    """Raise when the index at ``db_path`` was built with another schema version.

    A database with no tables at all (a new or empty file) is not refused: the writable
    open creates the schema in it.

    Raises:
        IndexError: naming both versions and ``engram reindex --full``.
    """
    found = get_user_version(conn)
    if found == ENGRAM_SCHEMA_VERSION:
        return
    if found == 0 and conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone() is None:
        return
    msg = (
        f"the index at {db_path} was built with schema version {found}, and this engram "
        f"uses version {ENGRAM_SCHEMA_VERSION}. The index is a cache of the markdown: run "
        "`engram reindex --full` to delete it and build a new one"
    )
    raise EngramIndexError(msg)


def remove_index_files(db_path: Path) -> None:
    """Delete the index database at ``db_path`` with its write-ahead-log files.

    The markdown is untouched. The caller makes sure nothing has the index open.
    """
    for path in (
        db_path,
        db_path.with_name(db_path.name + "-wal"),
        db_path.with_name(db_path.name + "-shm"),
    ):
        path.unlink(missing_ok=True)


def _record_or_verify_settings(
    conn: sqlite3.Connection,
    *,
    embedding_dim: int,
    embedding_model_name: str | None,
) -> None:
    """Record embedding model + dim on first open; verify equality on subsequent opens."""
    existing_dim = get_setting(conn, SETTING_EMBEDDING_DIM)
    if existing_dim is None:
        set_setting(conn, SETTING_EMBEDDING_DIM, str(embedding_dim))
    elif int(existing_dim) != embedding_dim:
        msg = (
            f"embedding dimension mismatch: index recorded {existing_dim}, "
            f"requested {embedding_dim}. Run `engram reindex --full` after changing model."
        )
        raise EngramIndexError(msg)

    if embedding_model_name is not None:
        existing_name = get_setting(conn, SETTING_EMBEDDING_MODEL_NAME)
        if existing_name is None:
            set_setting(conn, SETTING_EMBEDDING_MODEL_NAME, embedding_model_name)
        elif existing_name != embedding_model_name:
            msg = (
                f"embedding model mismatch: index recorded {existing_name!r}, "
                f"requested {embedding_model_name!r}. Set `embedding.model` in the "
                f"vault config to {embedding_model_name!r}, then run `engram reindex --full`."
            )
            raise EngramIndexError(msg)

    sv_version = sqlite_vec.__version__ if hasattr(sqlite_vec, "__version__") else "unknown"
    set_setting(conn, SETTING_SQLITE_VEC_VERSION, sv_version)


def get_setting(conn: sqlite3.Connection, key: str) -> str | None:
    """Look up a single value from ``engram_settings``; return ``None`` when absent."""
    cursor = conn.execute("SELECT value FROM engram_settings WHERE key = ?", (key,))
    row = cursor.fetchone()
    return None if row is None else str(row[0])


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Upsert a single ``engram_settings`` row."""
    conn.execute(
        "INSERT INTO engram_settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def get_user_version(conn: sqlite3.Connection) -> int:
    """Return the engram schema version from ``PRAGMA user_version``."""
    cursor = conn.execute("PRAGMA user_version")
    row = cursor.fetchone()
    return int(row[0]) if row else 0


__all__ = [
    "DEFAULT_EMBEDDING_DIM",
    "ENGRAM_SCHEMA_VERSION",
    "SETTING_EMBEDDING_DIM",
    "SETTING_EMBEDDING_MODEL_NAME",
    "SETTING_SQLITE_VEC_VERSION",
    "get_setting",
    "get_user_version",
    "open_connection",
    "open_connection_readonly",
    "remove_index_files",
    "set_setting",
]
