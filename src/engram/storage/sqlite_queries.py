"""Query helpers for the SQLite + sqlite-vec index.

Operations exposed:

* :func:`insert_thought` - insert a thoughts row + (optional) embedding row in
  one transaction.
* :func:`get_thought_row` - fetch a single thoughts row by id.
* :func:`get_thought_rows_by_fingerprint` - fetch the thoughts rows with a given
  body fingerprint, oldest first.
* :func:`list_thoughts` - filtered, sorted, paginated list. Returns rows and
  the true ``total_count`` (the count of filter matches before pagination, not
  ``len(results)``).
* :func:`search_thoughts_by_vector` - sqlite-vec nearest-neighbour search with
  metadata filter, reporting true cosine similarity.
  ``embedding_status='pending'`` rows are excluded from search results. A
  restrictive filter still returns up to ``k`` matching rows, even when they are
  not the vault's nearest neighbours. Returns rows + true
  ``total_found`` (count of filter-eligible thoughts that have embeddings).
* :func:`cosine_similarity_for_ids` - the same cosine similarity for an explicit
  list of thought ids.
* :func:`build_fts_query` / :func:`search_thoughts_by_keyword` - BM25 keyword
  search over ``thought_fts``. User text is quoted term by term, so FTS5 syntax
  in it is literal. Same exclusion of ``pending`` rows and same filter
  semantics as the vector search; a restrictive filter likewise still returns
  up to ``k`` matching rows.
* :func:`update_thought_metadata` - patch frontmatter-only fields.
* :func:`update_thought_body` - body changed; bump fingerprint, ``updated_at``,
  re-embed, and refresh the keyword-index row.
* :func:`delete_thought` - remove a thoughts row + its embedding row + its
  keyword-index row.
* :func:`upsert_embedding` - insert or replace the embedding row, preserving
  the thought row.
* :func:`upsert_fts_row` / :func:`delete_fts_rows` / :func:`write_fts_row` /
  :func:`delete_orphan_fts_rows` / :func:`count_fts_rows` - the keyword index
  (``thought_fts``), kept one row per thought by the writers above and repaired by
  the reindex paths.
* :func:`replace_links_for` / :func:`delete_links_from` / :func:`outgoing_links` /
  :func:`incoming_links` / :func:`linked_neighbour_rows` / :func:`link_rows_by_source` /
  :func:`delete_orphan_link_rows` - the typed links (``thought_links``), one row per link
  of a known type a thought's frontmatter records, written with the thought by
  :func:`insert_thought`, removed with it by the delete paths, and repaired by the
  reindex paths.
* :func:`entity_names_of` / :func:`set_entities_for` / :func:`entity_counts` - the
  entities a thought names (``thoughts.entities``), written with the row by
  :func:`insert_thought`, gone with it, and repaired by the reindex paths.
* :func:`mark_embedding_status` - move a row between ``ok``/``pending``/``failed``.
* :func:`get_stats` - aggregates for ``thought_stats``: counts by prefix,
  portability, source, vault, plus oldest/newest timestamps.

All queries are parameterized; no string-concatenated SQL.

Tag filtering uses SQLite's ``json_each`` to avoid the substring false-match
trap that ``LIKE '%"x"%"`` would have.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import time
from collections.abc import Collection, Iterable, Iterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple
from uuid import UUID

from engram.models.entities import entity_key, unique_entities
from engram.models.frontmatter import KNOWN_LINK_TYPES, Portability, RecordedLink
from engram.models.mcp import Filter, SortOption

_log = logging.getLogger("engram.storage.sqlite_queries")

#: Default vault name for thoughts captured without an explicit vault override.
DEFAULT_VAULT_NAME = "default"

#: Number of attempts (including the first) when retrying a transient
#: SQLite error during ``insert_thought``. Three covers the typical
#: contention window after the ``busy_timeout`` PRAGMA has already done
#: its work; persistent errors still propagate.
_INSERT_RETRY_ATTEMPTS = 3

#: Initial backoff between retry attempts (seconds). Each subsequent
#: attempt doubles the wait.
_INSERT_RETRY_INITIAL_BACKOFF_S = 0.1


def _is_transient_sqlite_error(exc: sqlite3.Error) -> bool:
    """Return True iff the error is worth retrying.

    Uses ``sqlite_errorcode`` (Python 3.11+) to distinguish transient
    contention / disk-pressure errors (``SQLITE_BUSY``, ``SQLITE_LOCKED``,
    ``SQLITE_IOERR`` family) from logic errors (``SQLITE_CORRUPT``,
    ``SQLITE_CONSTRAINT``, ``SQLITE_SCHEMA``, etc.) where retrying
    cannot help.

    Returns False when ``sqlite_errorcode`` is unavailable on the
    exception (defensive; should not happen on Python 3.11+).
    """
    code = getattr(exc, "sqlite_errorcode", None)
    if code is None:
        return False
    base = code & 0xFF
    # 5 = SQLITE_BUSY, 6 = SQLITE_LOCKED, 10 = SQLITE_IOERR (incl. subcodes).
    return base in (5, 6, 10)


def _serialize_tags(tags: Sequence[str] | None) -> str:
    return json.dumps(list(tags) if tags else [])


def _deserialize_tags(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if isinstance(parsed, list):
        return [str(item) for item in parsed]
    return []


def _serialize_entities(names: Sequence[str] | None) -> str | None:
    """The ``entities`` column for ``names``: a JSON object from key to name, or NULL."""
    kept = unique_entities(names or ())
    if not kept:
        return None
    return json.dumps({entity_key(name): name for name in kept}, ensure_ascii=False)


def _deserialize_entities(raw: str | None) -> list[str]:
    """The names an ``entities`` column holds, in recorded order; ``[]`` when unreadable."""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, dict):
        return []
    return [str(name) for name in parsed.values()]


def _serialize_vector(vector: Sequence[float]) -> str:
    """sqlite-vec accepts a JSON array literal as the vector input."""
    return json.dumps([float(x) for x in vector])


def _normalize_id(thought_id: UUID | str) -> str:
    if isinstance(thought_id, UUID):
        return str(thought_id)
    return thought_id


def _normalize_dt(value: datetime | str) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


@contextlib.contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """Open a REAL transaction under autocommit connections.

    Connections are opened with ``isolation_level=None`` (autocommit), and
    in that mode ``with conn:`` never emits BEGIN - each statement commits
    independently, so a multi-statement block could half-commit (e.g. a
    thoughts row landing without its embedding row). BEGIN IMMEDIATE takes
    the write lock up front (riding out contention via busy_timeout) and
    the block commits or rolls back as one unit.
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


# === keyword index (thought_fts) ===
#
# One ``thought_fts`` row per ``thoughts`` row. ``upsert_fts_row`` and
# ``delete_fts_rows`` run inside the transaction their caller already holds, so a
# keyword row commits or rolls back together with the thought it describes;
# ``write_fts_row`` and ``delete_orphan_fts_rows`` are the repair helpers, and open a
# transaction of their own.


class FtsSource(NamedTuple):
    """What one markdown file holds: the fingerprint in its frontmatter, its body, and links.

    ``links`` are the typed links its frontmatter records and ``entities`` the names it
    records.
    """

    fingerprint: str
    body: str
    links: tuple[RecordedLink, ...] = ()
    entities: tuple[str, ...] = ()


def _fts_tags_text(tags: Sequence[str] | None) -> str:
    """Tags as the whitespace-joined text the ``tags`` column indexes."""
    return " ".join(tags or [])


def _insert_fts_row(
    conn: sqlite3.Connection,
    sid: str,
    *,
    prefix: str,
    tags: Sequence[str] | None,
    body: str,
) -> None:
    conn.execute(
        "INSERT INTO thought_fts(thought_id, prefix, tags, body) VALUES (?, ?, ?, ?)",
        (sid, prefix, _fts_tags_text(tags), body),
    )


def upsert_fts_row(
    conn: sqlite3.Connection,
    thought_id: UUID | str,
    *,
    prefix: str,
    tags: Sequence[str] | None,
    body: str,
) -> None:
    """Write the keyword-index row for ``thought_id``, replacing any row it already has.

    Delete-then-insert, because FTS5 enforces no uniqueness on ``thought_id``. The
    caller holds the transaction.
    """
    sid = _normalize_id(thought_id)
    conn.execute("DELETE FROM thought_fts WHERE thought_id = ?", (sid,))
    _insert_fts_row(conn, sid, prefix=prefix, tags=tags, body=body)


def delete_fts_rows(conn: sqlite3.Connection, thought_ids: Sequence[UUID | str]) -> None:
    """Remove the keyword-index rows of ``thought_ids``. The caller holds the transaction."""
    conn.executemany(
        "DELETE FROM thought_fts WHERE thought_id = ?",
        [(_normalize_id(thought_id),) for thought_id in thought_ids],
    )


def count_fts_rows(conn: sqlite3.Connection) -> int:
    """Return how many rows the keyword index holds."""
    return int(conn.execute("SELECT COUNT(*) FROM thought_fts").fetchone()[0])


def count_thought_rows(conn: sqlite3.Connection) -> int:
    """Return how many rows the ``thoughts`` table holds."""
    return int(conn.execute("SELECT COUNT(*) FROM thoughts").fetchone()[0])


def count_thoughts_with_fts_row(conn: sqlite3.Connection) -> int:
    """Return how many thoughts have a keyword-index row.

    Equal to both :func:`count_fts_rows` and :func:`count_thought_rows` only when each
    thought has exactly one row; matching totals alone do not show that, since a row
    kept for a deleted thought can stand in for the row another thought lacks.
    """
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM thoughts WHERE id IN (SELECT thought_id FROM thought_fts)"
        ).fetchone()[0]
    )


def get_fts_thought_ids(conn: sqlite3.Connection) -> set[str]:
    """Return the thought id of every thought with exactly one keyword-index row.

    A thought with two or more rows is left out, like one with none, so a repair pass that
    gives each missing id a row through :func:`write_fts_row` also clears the repeats.
    """
    return {
        str(row[0])
        for row in conn.execute(
            "SELECT thought_id FROM thought_fts GROUP BY thought_id HAVING COUNT(*) = 1"
        )
    }


def write_fts_row(
    conn: sqlite3.Connection,
    thought_id: UUID | str,
    *,
    prefix: str,
    tags: Sequence[str] | None,
    body: str,
) -> None:
    """Give one thought a keyword-index row (replacing any it has), in its own transaction.

    For repair paths that fix a single thought outside the writers above.
    """
    with _transaction(conn):
        upsert_fts_row(conn, thought_id, prefix=prefix, tags=tags, body=body)


def delete_orphan_fts_rows(conn: sqlite3.Connection) -> int:
    """Remove keyword-index rows whose thought has no ``thoughts`` row; return how many.

    One set-based statement rather than a delete per id: each per-id delete scans the
    table, which adds up when many thoughts lost their rows.
    """
    with _transaction(conn):
        cursor = conn.execute(
            "DELETE FROM thought_fts WHERE NOT EXISTS "
            "(SELECT 1 FROM thoughts WHERE thoughts.id = thought_fts.thought_id)"
        )
    return max(0, cursor.rowcount)


# === typed links (thought_links) ===
#
# One row per link a thought's frontmatter records, keyed on the thought it starts from.
# ``insert_thought`` writes a thought's rows in its own transaction and the delete paths
# remove them with it; ``replace_links_for`` rewrites one thought's rows after its markdown
# changed.


def indexed_link_keys(links: Iterable[RecordedLink]) -> set[tuple[str, str]]:
    """``(target id, type)`` of each link that gets a row: the known types, repeats once.

    A type a later release added stays in the frontmatter and has no row, so the table's
    ``CHECK`` never fires and never rolls back the thought row written with it.
    """
    return {(str(link.to), link.type) for link in links if link.type in KNOWN_LINK_TYPES}


def _insert_link_rows(conn: sqlite3.Connection, sid: str, links: Sequence[RecordedLink]) -> int:
    """Insert one row per indexed link; the caller holds the transaction. Returns the count."""
    rows = [(sid, to_id, link_type) for to_id, link_type in sorted(indexed_link_keys(links))]
    conn.executemany("INSERT INTO thought_links(from_id, to_id, link_type) VALUES (?, ?, ?)", rows)
    return len(rows)


def delete_links_from(conn: sqlite3.Connection, from_ids: Sequence[UUID | str]) -> None:
    """Remove the link rows recorded by ``from_ids``. The caller holds the transaction.

    Rows of other thoughts that link to these ids stay: their frontmatter still records them.
    """
    conn.executemany(
        "DELETE FROM thought_links WHERE from_id = ?",
        [(_normalize_id(from_id),) for from_id in from_ids],
    )


def replace_links_for(
    conn: sqlite3.Connection, from_id: UUID | str, links: Sequence[RecordedLink]
) -> None:
    """Make the link rows of ``from_id`` exactly the indexed ``links``, in its own transaction.

    For a thought whose frontmatter links were just rewritten; repeats are stored once and a
    type this release does not know gets no row.
    """
    sid = _normalize_id(from_id)
    with _transaction(conn):
        delete_links_from(conn, [sid])
        _insert_link_rows(conn, sid, links)


def _link_pairs(
    conn: sqlite3.Connection, sql: str, thought_id: UUID | str
) -> list[tuple[str, str]]:
    rows = conn.execute(sql, (_normalize_id(thought_id),)).fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


def outgoing_links(conn: sqlite3.Connection, thought_id: UUID | str) -> list[tuple[str, str]]:
    """``(target id, link type)`` for each link ``thought_id`` records, by type then id.

    A target may be a thought that has since been deleted: the link stays recorded until
    someone removes it.
    """
    return _link_pairs(
        conn,
        "SELECT to_id, link_type FROM thought_links WHERE from_id = ? ORDER BY link_type, to_id",
        thought_id,
    )


def incoming_links(conn: sqlite3.Connection, thought_id: UUID | str) -> list[tuple[str, str]]:
    """``(source id, link type)`` for each link to ``thought_id``, by type then id."""
    return _link_pairs(
        conn,
        "SELECT from_id, link_type FROM thought_links WHERE to_id = ? ORDER BY link_type, from_id",
        thought_id,
    )


def linked_neighbour_rows(
    conn: sqlite3.Connection, seed_ids: Sequence[str], *, filter_: Filter | None
) -> list[tuple[str, dict[str, Any]]]:
    """``(seed id, row)`` for each thought one link away from a seed, in either direction.

    A neighbour must pass ``filter_`` exactly as a search result does, an ``ok`` embedding
    included, so expanding a search never adds a row its filter excludes. Seeds come in the
    order given and each seed's neighbours by link type, then id; a thought linked to a seed
    twice appears twice. Links are looked up in this index only, so they never cross vaults.
    """
    if not seed_ids:
        return []
    where_sql, filter_params = _build_where_clause(filter_, require_embedding=True)
    # where_sql is literal column names + `?` placeholders; user values bind below.
    sql = (
        "WITH seeds(seed_id, seed_rank) AS (SELECT value, key FROM json_each(?)), "  # noqa: S608
        "edges(seed_id, other_id, link_type) AS ("
        " SELECT l.from_id, l.to_id, l.link_type FROM thought_links l"
        " JOIN seeds s ON s.seed_id = l.from_id"
        " UNION ALL"
        " SELECT l.to_id, l.from_id, l.link_type FROM thought_links l"
        " JOIN seeds s ON s.seed_id = l.to_id) "
        f"SELECT edges.seed_id, {_QUALIFIED_THOUGHT_COLUMNS} FROM edges "
        "JOIN seeds ON seeds.seed_id = edges.seed_id "
        "JOIN thoughts t ON t.id = edges.other_id "
        f"WHERE t.id IN (SELECT id FROM thoughts{where_sql}) "
        "ORDER BY seeds.seed_rank, edges.link_type, t.id"
    )
    rows = conn.execute(sql, [json.dumps(list(seed_ids)), *filter_params]).fetchall()
    return [(str(row[0]), _row_to_dict(tuple(row[1:]))) for row in rows]


def link_rows_by_source(conn: sqlite3.Connection) -> dict[str, set[tuple[str, str]]]:
    """Every link row, as ``{source id: {(target id, type), ...}}``."""
    rows_by_source: dict[str, set[tuple[str, str]]] = {}
    for from_id, to_id, link_type in conn.execute(
        "SELECT from_id, to_id, link_type FROM thought_links"
    ):
        rows_by_source.setdefault(str(from_id), set()).add((str(to_id), str(link_type)))
    return rows_by_source


def entity_names_of(conn: sqlite3.Connection, thought_id: UUID | str) -> list[str]:
    """The entities the index records for ``thought_id``; ``[]`` for none or no such row."""
    row = conn.execute("SELECT entities FROM thoughts WHERE id = ?", (str(thought_id),)).fetchone()
    return [] if row is None else _deserialize_entities(row[0])


def set_entities_for(
    conn: sqlite3.Connection, thought_id: UUID | str, names: Sequence[str]
) -> bool:
    """Write ``names`` to ``thought_id``'s ``entities`` column; True when it changed.

    A column already holding the same entities, in the same order, is left alone without
    the write lock.
    """
    value = _serialize_entities(names)
    row = conn.execute("SELECT entities FROM thoughts WHERE id = ?", (str(thought_id),)).fetchone()
    if row is None or row[0] == value:
        return False
    with _transaction(conn):
        conn.execute("UPDATE thoughts SET entities = ? WHERE id = ?", (value, str(thought_id)))
    return True


def entity_counts(
    conn: sqlite3.Connection,
    *,
    exclude_portability: Sequence[str] = (),
    limit: int = 100,
) -> dict[str, int]:
    """How many thoughts name each entity, most named first, at most ``limit`` entities.

    Entities are counted by key, so ``Ada`` and ``ada`` are one entity, reported under the
    spelling the earliest-created thought naming it uses. Thoughts of a tier in
    ``exclude_portability`` are not counted.
    """
    if limit <= 0:
        return {}
    excluded = list(dict.fromkeys(exclude_portability))
    where = "t.entities IS NOT NULL"
    if excluded:
        where += f" AND t.portability NOT IN ({', '.join('?' for _ in excluded)})"
    rows = conn.execute(
        "SELECT je.key, je.value, COUNT(*) OVER (PARTITION BY je.key) AS n, "  # noqa: S608
        "ROW_NUMBER() OVER (PARTITION BY je.key ORDER BY t.created_at, t.id) AS rank "
        f"FROM thoughts t, json_each(t.entities) je WHERE {where}",
        excluded,
    ).fetchall()
    firsts = [(str(value), int(count), str(key)) for key, value, count, rank in rows if rank == 1]
    firsts.sort(key=lambda item: (-item[1], item[2]))
    return {name: count for name, count, _key in firsts[:limit]}


def link_targets_without_thought(conn: sqlite3.Connection) -> list[str]:
    """The distinct link targets that have no ``thoughts`` row, by id.

    A link may name a thought that was deleted, or archived by supersede or consolidation.
    """
    return [
        str(to_id)
        for (to_id,) in conn.execute(
            "SELECT DISTINCT to_id FROM thought_links WHERE NOT EXISTS "
            "(SELECT 1 FROM thoughts WHERE thoughts.id = thought_links.to_id) ORDER BY to_id"
        )
    ]


def delete_orphan_link_rows(conn: sqlite3.Connection) -> int:
    """Remove link rows whose source thought has no ``thoughts`` row; return how many.

    The delete paths remove a thought's rows with it, so this only finds rows a crash or a
    hand edit of the index left behind. The check is one read and takes no write lock when
    there is nothing to remove.
    """
    orphaned = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM thought_links WHERE NOT EXISTS "
        "(SELECT 1 FROM thoughts WHERE thoughts.id = thought_links.from_id))"
    ).fetchone()[0]
    if not orphaned:
        return 0
    with _transaction(conn):
        cursor = conn.execute(
            "DELETE FROM thought_links WHERE NOT EXISTS "
            "(SELECT 1 FROM thoughts WHERE thoughts.id = thought_links.from_id)"
        )
    return max(0, cursor.rowcount)


def _thought_prefix_and_tags(conn: sqlite3.Connection, sid: str) -> tuple[str, list[str]]:
    """Read a thought's current prefix and tags from its ``thoughts`` row.

    Only for a row the caller has just written inside the same transaction.
    """
    row = conn.execute("SELECT prefix, tags FROM thoughts WHERE id = ?", (sid,)).fetchone()
    return str(row[0]), _deserialize_tags(row[1])


def _refresh_fts_prefix_and_tags(conn: sqlite3.Connection, sid: str) -> None:
    """Copy a thought's current prefix and tags into its keyword-index row."""
    prefix, tags = _thought_prefix_and_tags(conn, sid)
    conn.execute(
        "UPDATE thought_fts SET prefix = ?, tags = ? WHERE thought_id = ?",
        (prefix, _fts_tags_text(tags), sid),
    )


def insert_thought(
    conn: sqlite3.Connection,
    *,
    thought_id: UUID | str,
    prefix: str,
    portability: Portability,
    source: str,
    created_at: datetime | str,
    updated_at: datetime | str,
    fingerprint: str,
    file_path: Path | str,
    vault_name: str = DEFAULT_VAULT_NAME,
    tags: Sequence[str] | None = None,
    legacy_id: str | None = None,
    schema_version: int = 1,
    embedding: Sequence[float] | None = None,
    embedding_status: Literal["ok", "pending", "failed"] | None = None,
    embedding_error: str | None = None,
    captured_by: str | None = None,
    body: str | None = None,
    links: Sequence[RecordedLink] | None = None,
    entities: Sequence[str] | None = None,
) -> None:
    """Insert a new thoughts row and optionally its embedding, in one transaction.

    When ``embedding`` is provided, ``embedding_status`` defaults to ``"ok"``.
    When ``embedding`` is omitted, the status defaults to ``"pending"`` and the
    embedding row is NOT inserted; the caller can later call
    :func:`upsert_embedding` once the embedding is available.

    ``captured_by`` is the GPG primary fingerprint of the capturing user
    (40 hex; canonical upper-case form). NULL for personal captures.

    ``body`` is the thought's text. When given, the keyword-index row is written
    in the same transaction; without it the thought is not keyword-searchable
    until the next reindex.

    ``links`` are the typed links the thought's frontmatter records. Rows for the known
    types are written in the same transaction (a repeat once, an unknown type not at all);
    without them the thought's links are missing from the index until the next reindex.

    ``entities`` are the names the thought's frontmatter records; they go in the row's
    ``entities`` column, each entity once.
    """
    if embedding is not None:
        resolved_status: Literal["ok", "pending", "failed"] = embedding_status or "ok"
    else:
        resolved_status = embedding_status or "pending"

    # Retry on transient SQLite errors (BUSY / LOCKED / IOERR). The
    # ``busy_timeout`` PRAGMA already rides out short contention; this
    # second layer handles disk-pressure EIO bursts, where a momentary
    # filesystem hiccup would otherwise drop the row silently.
    backoff_s = _INSERT_RETRY_INITIAL_BACKOFF_S
    for attempt in range(1, _INSERT_RETRY_ATTEMPTS + 1):
        try:
            with _transaction(conn):
                conn.execute(
                    "INSERT INTO thoughts("
                    "id, schema_version, prefix, portability, source, "
                    "created_at, updated_at, fingerprint, file_path, vault_name, "
                    "tags, legacy_id, embedding_status, embedding_error, "
                    "captured_by, entities"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        _normalize_id(thought_id),
                        schema_version,
                        prefix,
                        portability,
                        source,
                        _normalize_dt(created_at),
                        _normalize_dt(updated_at),
                        fingerprint,
                        str(file_path),
                        vault_name,
                        _serialize_tags(tags),
                        legacy_id,
                        resolved_status,
                        embedding_error,
                        captured_by,
                        _serialize_entities(entities),
                    ),
                )
                if body is not None:
                    upsert_fts_row(conn, thought_id, prefix=prefix, tags=tags, body=body)
                if links:
                    _insert_link_rows(conn, _normalize_id(thought_id), links)
                if embedding is not None:
                    conn.execute(
                        "INSERT INTO thought_embeddings(thought_id, embedding) VALUES (?, ?)",
                        (_normalize_id(thought_id), _serialize_vector(embedding)),
                    )
            return
        except sqlite3.Error as exc:
            if attempt >= _INSERT_RETRY_ATTEMPTS or not _is_transient_sqlite_error(exc):
                raise
            _log.warning(
                "transient SQLite error on insert (attempt %d/%d, code=%s): %s; "
                "retrying after %.0fms",
                attempt,
                _INSERT_RETRY_ATTEMPTS,
                getattr(exc, "sqlite_errorname", "?"),
                exc,
                backoff_s * 1000,
            )
            time.sleep(backoff_s)
            backoff_s *= 2


def get_thought_row(conn: sqlite3.Connection, thought_id: UUID | str) -> dict[str, Any] | None:
    """Fetch a single thoughts row by id; returns a dict, or ``None`` if absent."""
    cursor = conn.execute(
        "SELECT id, schema_version, prefix, portability, source, "
        "created_at, updated_at, fingerprint, file_path, vault_name, "
        "tags, legacy_id, embedding_status, embedding_error, "
        "captured_by "
        "FROM thoughts WHERE id = ?",
        (_normalize_id(thought_id),),
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return _row_to_dict(row)


def get_thought_rows_by_fingerprint(
    conn: sqlite3.Connection, fingerprint: str
) -> list[dict[str, Any]]:
    """Fetch every thoughts row holding ``fingerprint``, oldest first (ties by id).

    More than one row shares a fingerprint only when the same content was captured with
    exact deduplication off, or a copy arrived from another machine; the caller decides
    which of them is usable.
    """
    cursor = conn.execute(
        "SELECT id, schema_version, prefix, portability, source, "
        "created_at, updated_at, fingerprint, file_path, vault_name, "
        "tags, legacy_id, embedding_status, embedding_error, "
        "captured_by "
        "FROM thoughts WHERE fingerprint = ? ORDER BY created_at ASC, id ASC",
        (fingerprint,),
    )
    return [_row_to_dict(row) for row in cursor.fetchall()]


def _row_to_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "schema_version": row[1],
        "prefix": row[2],
        "portability": row[3],
        "source": row[4],
        "created_at": row[5],
        "updated_at": row[6],
        "fingerprint": row[7],
        "file_path": row[8],
        "vault_name": row[9],
        "tags": _deserialize_tags(row[10]),
        "legacy_id": row[11],
        "embedding_status": row[12],
        "embedding_error": row[13],
        "captured_by": row[14],
    }


#: ``Filter.unresolved``: whether any thought records a ``resolves`` link to this one.
_UNRESOLVED_CLAUSE = "id NOT IN (SELECT to_id FROM thought_links WHERE link_type = 'resolves')"
_RESOLVED_CLAUSE = "id IN (SELECT to_id FROM thought_links WHERE link_type = 'resolves')"


def _build_where_clause(
    filter_: Filter | None,
    *,
    require_embedding: bool = False,
) -> tuple[str, list[Any]]:
    """Translate a Filter object plus optional embedding-presence clause into SQL.

    Returns the WHERE-suffix string (starts with " WHERE " or empty) and a list
    of bound parameters in positional order.
    """
    clauses: list[str] = []
    params: list[Any] = []

    if filter_ is not None:
        if filter_.prefix is not None:
            values = [filter_.prefix] if isinstance(filter_.prefix, str) else list(filter_.prefix)
            clauses.append(f"prefix IN ({','.join('?' * len(values))})")
            params.extend(values)
        if filter_.portability is not None:
            values = (
                [filter_.portability]
                if isinstance(filter_.portability, str)
                else list(filter_.portability)
            )
            clauses.append(f"portability IN ({','.join('?' * len(values))})")
            params.extend(values)
        if filter_.source is not None:
            values = [filter_.source] if isinstance(filter_.source, str) else list(filter_.source)
            clauses.append(f"source IN ({','.join('?' * len(values))})")
            params.extend(values)
        if filter_.tags:
            # Match if ANY listed tag is present on the thought.
            # Use json_each so we don't fall into the LIKE-substring false-match trap.
            # placeholders is just "?,?,?"; the tag values themselves bind via params.
            placeholders = ",".join("?" * len(filter_.tags))
            tag_clause = (
                f"id IN (SELECT t.id FROM thoughts t, json_each(t.tags) je "  # noqa: S608
                f"WHERE je.value IN ({placeholders}))"
            )
            clauses.append(tag_clause)
            params.extend(filter_.tags)
        if filter_.entity is not None:
            # The column is a JSON object keyed by entity key, so the match is on the key:
            # case and spacing of the name asked for do not matter.
            clauses.append(
                "id IN (SELECT t.id FROM thoughts t, json_each(t.entities) je WHERE je.key = ?)"
            )
            params.append(entity_key(filter_.entity))
        if filter_.vault is not None:
            values = [filter_.vault] if isinstance(filter_.vault, str) else list(filter_.vault)
            clauses.append(f"vault_name IN ({','.join('?' * len(values))})")
            params.extend(values)
        if filter_.created_after is not None:
            clauses.append("created_at > ?")
            params.append(_normalize_dt(filter_.created_after))
        if filter_.created_before is not None:
            clauses.append("created_at < ?")
            params.append(_normalize_dt(filter_.created_before))
        if filter_.unresolved is not None:
            clauses.append(_UNRESOLVED_CLAUSE if filter_.unresolved else _RESOLVED_CLAUSE)

    if require_embedding:
        clauses.append("embedding_status = 'ok'")

    if not clauses:
        return "", params
    return " WHERE " + " AND ".join(clauses), params


def _sort_order_clause(sort: SortOption) -> str:
    if sort == "created_at_desc":
        return "ORDER BY created_at DESC, id DESC"
    if sort == "created_at_asc":
        return "ORDER BY created_at ASC, id ASC"
    return "ORDER BY updated_at DESC, id DESC"


def list_thoughts(
    conn: sqlite3.Connection,
    *,
    filter_: Filter | None = None,
    limit: int = 50,
    offset: int = 0,
    sort: SortOption = "created_at_desc",
) -> tuple[list[dict[str, Any]], int]:
    """Filtered, sorted, paginated list. Returns ``(rows, total_count)``.

    ``total_count`` is the true count of filter matches BEFORE pagination,
    NOT ``len(rows)``. Pending-embedding rows are INCLUDED in list output
    (they are excluded only from search results).
    """
    where_sql, params = _build_where_clause(filter_, require_embedding=False)

    # where_sql is built from `?` placeholders + literal column names; user values are bound.
    count_cursor = conn.execute(
        f"SELECT COUNT(*) FROM thoughts{where_sql}",  # noqa: S608 - parameterized; see above.
        params,
    )
    total_count = int(count_cursor.fetchone()[0])

    if limit == 0:
        return [], total_count

    sort_sql = _sort_order_clause(sort)  # whitelisted literal from a Literal type.
    _columns = (
        "id, schema_version, prefix, portability, source, created_at, updated_at, "
        "fingerprint, file_path, vault_name, tags, legacy_id, "
        "embedding_status, embedding_error, captured_by"
    )
    # Parameterized; where_sql + sort_sql are controlled, user values bind below.
    list_sql = f"SELECT {_columns} FROM thoughts{where_sql} {sort_sql} LIMIT ? OFFSET ?"  # noqa: S608
    cursor = conn.execute(list_sql, [*params, limit, offset])
    rows = [_row_to_dict(row) for row in cursor.fetchall()]
    return rows, total_count


#: Largest ``k`` sqlite-vec's nearest-neighbour query accepts.
_KNN_MAX_K = 4096

#: A vector search first asks the nearest-neighbour index for this many rows per wanted row
#: (never fewer than ``_KNN_MIN_CANDIDATES``) and keeps the eligible ones among them.
_KNN_OVERSAMPLE = 10
_KNN_MIN_CANDIDATES = 100

#: The thoughts columns :func:`_row_to_dict` reads, in the order it reads them. A search that
#: selects ``_QUALIFIED_THOUGHT_COLUMNS`` (these, qualified for queries aliasing ``thoughts t``)
#: followed by one score column reads a row as ``_row_to_dict(row[:_THOUGHT_COLUMN_COUNT])``
#: plus the score at ``row[_THOUGHT_COLUMN_COUNT]``.
_THOUGHT_COLUMNS = (
    "id",
    "schema_version",
    "prefix",
    "portability",
    "source",
    "created_at",
    "updated_at",
    "fingerprint",
    "file_path",
    "vault_name",
    "tags",
    "legacy_id",
    "embedding_status",
    "embedding_error",
    "captured_by",
)
_THOUGHT_COLUMN_COUNT = len(_THOUGHT_COLUMNS)
_QUALIFIED_THOUGHT_COLUMNS = ", ".join(f"t.{column}" for column in _THOUGHT_COLUMNS)

#: True cosine distance between the stored vector ``e.embedding`` and one bound query vector.
#: sqlite-vec returns NULL when either vector has zero length, where cosine is undefined;
#: that scores as distance 1.0 (similarity 0), so such a row ranks after every row with a
#: positive cosine and ahead of rows pointing away from the query.
_COSINE_DISTANCE_SQL = "COALESCE(vec_distance_cosine(e.embedding, ?), 1.0)"


def _similarity_from_cosine_distance(distance: float) -> float:
    return max(0.0, min(1.0, 1.0 - distance))


def _nearest_eligible_rows(
    conn: sqlite3.Connection,
    *,
    query_json: str,
    candidate_count: int,
    limit: int,
    where_sql: str,
    filter_params: Sequence[Any],
) -> list[tuple[Any, ...]]:
    """Filter the ``candidate_count`` nearest vectors and return the best ``limit`` eligible ones.

    The index orders candidates by L2 distance, which matches cosine order for the unit-length
    vectors the embedder produces, so the first ``limit`` eligible candidates are the best
    ``limit`` eligible rows of the whole table whenever there are that many. Cosine is
    computed for the kept rows only. Each row is the 16 thought columns plus the cosine
    distance, nearest first.
    """
    # where_sql is literal column names + `?` placeholders; user values bind below.
    sql = (
        f"SELECT {_QUALIFIED_THOUGHT_COLUMNS}, {_COSINE_DISTANCE_SQL} AS cosine_distance "  # noqa: S608
        "FROM (SELECT t.id AS thought_id "
        "      FROM (SELECT thought_id, distance FROM thought_embeddings "
        "            WHERE embedding MATCH ? AND k = ?) knn "
        f"      JOIN thoughts t ON t.id = knn.thought_id{where_sql} "
        "      ORDER BY knn.distance ASC, t.id ASC LIMIT ?) nearest "
        "JOIN thoughts t ON t.id = nearest.thought_id "
        "JOIN thought_embeddings e ON e.thought_id = nearest.thought_id "
        "ORDER BY cosine_distance ASC, t.id ASC"
    )
    params = [query_json, query_json, candidate_count, *filter_params, limit]
    return [tuple(row) for row in conn.execute(sql, params).fetchall()]


def _exact_eligible_rows(
    conn: sqlite3.Connection,
    *,
    query_json: str,
    limit: int,
    where_sql: str,
    filter_params: Sequence[Any],
) -> list[tuple[Any, ...]]:
    """Rank every eligible row by cosine distance and return the best ``limit``."""
    # where_sql is literal column names + `?` placeholders; user values bind below.
    sql = (
        f"SELECT {_QUALIFIED_THOUGHT_COLUMNS}, {_COSINE_DISTANCE_SQL} AS cosine_distance "  # noqa: S608
        f"FROM thoughts t JOIN thought_embeddings e ON e.thought_id = t.id{where_sql} "
        "ORDER BY cosine_distance ASC, t.id ASC LIMIT ?"
    )
    params = [query_json, *filter_params, limit]
    return [tuple(row) for row in conn.execute(sql, params).fetchall()]


def search_thoughts_by_vector(
    conn: sqlite3.Connection,
    *,
    query_vector: Sequence[float],
    k: int = 10,
    filter_: Filter | None = None,
) -> tuple[list[tuple[dict[str, Any], float]], int]:
    """Return the ``k`` filter-eligible thoughts nearest to ``query_vector``.

    Pending-embedding rows are excluded. Returns
    ``(list of (row_dict, similarity), total_found)``, best match first, equal
    scores ordered by id. ``similarity`` is the true cosine similarity of the
    stored vector and the query, clamped to ``[0, 1]`` (a zero-length vector on
    either side scores 0). Rows whose similarity clamps to 0 stay ordered by
    their raw cosine distance, so a zero-length vector (distance 1.0) ranks ahead
    of an opposite one (distance 2.0). ``total_found`` is the number of
    filter-eligible thoughts that have an ``ok`` embedding (the candidate pool
    size, NOT capped to k).

    A filter never costs results: whenever ``k`` eligible rows exist, ``k`` are
    returned, even if none of them is among the vault's nearest neighbours.

    The nearest-neighbour index is asked for ``max(10 * k, 100)`` rows (at most
    4096), with or without a filter. The eligible rows among them (the filter,
    and an ``ok`` embedding) are cut to ``k`` by index distance, ties by id; if
    that yields ``k`` rows they are exactly the best ``k``. Otherwise, when more
    eligible rows exist than that pass found, every eligible row is ranked by
    cosine distance, which is cheap exactly because the eligible set is small.
    The first pass relies on the stored vectors being unit length, which the
    embedder guarantees.
    """
    if k <= 0:
        return [], 0

    where_sql, params = _build_where_clause(filter_, require_embedding=True)
    count_sql = f"SELECT COUNT(*) FROM thoughts{where_sql}"  # noqa: S608 - parameterized.
    total_found = int(conn.execute(count_sql, params).fetchone()[0])

    query_json = _serialize_vector(query_vector)
    rows = _nearest_eligible_rows(
        conn,
        query_json=query_json,
        candidate_count=min(max(_KNN_OVERSAMPLE * k, _KNN_MIN_CANDIDATES), _KNN_MAX_K),
        limit=k,
        where_sql=where_sql,
        filter_params=params,
    )
    if len(rows) < k and total_found > len(rows):
        rows = _exact_eligible_rows(
            conn,
            query_json=query_json,
            limit=k,
            where_sql=where_sql,
            filter_params=params,
        )
    return [
        (
            _row_to_dict(row[:_THOUGHT_COLUMN_COUNT]),
            _similarity_from_cosine_distance(float(row[_THOUGHT_COLUMN_COUNT])),
        )
        for row in rows
    ], total_found


def cosine_similarity_for_ids(
    conn: sqlite3.Connection,
    thought_ids: Sequence[str],
    query_vector: Sequence[float],
) -> dict[str, float]:
    """Return ``{thought_id: cosine similarity to query_vector}`` for the given ids.

    The score is the one :func:`search_thoughts_by_vector` reports, clamped to
    ``[0, 1]``. Ids with no embedding row are left out. The ids bind as one JSON
    array and each is looked up by key: an ``IN`` list on the vector table would
    scan every row.
    """
    if not thought_ids:
        return {}
    sql = (
        f"SELECT e.thought_id, {_COSINE_DISTANCE_SQL} "  # noqa: S608 - constant fragment.
        "FROM json_each(?) ids JOIN thought_embeddings e ON e.thought_id = ids.value"
    )
    rows = conn.execute(sql, [_serialize_vector(query_vector), json.dumps(list(thought_ids))])
    return {str(row[0]): _similarity_from_cosine_distance(float(row[1])) for row in rows}


#: Function words that match most thoughts and say nothing about which one is meant: the
#: 33-word default English stop set of the Lucene search library's ``EnglishAnalyzer``.
#: Hybrid search drops them from its keyword leg, where a question's "is", "the" and "to"
#: would otherwise promote dozens of unrelated thoughts over the vector leg's answers.
#: Keyword mode keeps every term, so an exact phrase search is unchanged.
ENGLISH_STOPWORDS: frozenset[str] = frozenset(
    {
        "a", "an", "and", "are", "as", "at", "be", "but", "by", "for", "if",
        "in", "into", "is", "it", "no", "not", "of", "on", "or", "such",
        "that", "the", "their", "then", "there", "these", "they", "this",
        "to", "was", "will", "with",
    }
)  # fmt: skip


def _bare_word(raw: str) -> str:
    """``raw`` lowercased with everything but letters and digits removed (``"It;"`` -> ``"it"``)."""
    return "".join(ch for ch in raw if ch.isalnum()).casefold()


def build_fts_query(
    text: str, *, max_terms: int = 32, stopwords: Collection[str] = frozenset()
) -> str | None:
    """Turn free text into an FTS5 query where every term is a quoted string.

    Quoting makes FTS5 treat operators, column filters and prefixes as plain
    text, so user input cannot change the query's structure. Terms are ORed
    and BM25 ranks rows that match more of them higher.

    A term whose letters and digits, lowercased, are in ``stopwords`` is left
    out and does not count toward ``max_terms``; by default every term is kept.

    Returns ``None`` when the text has no searchable term (empty, only
    punctuation and symbols, or only stopwords), so the caller can skip the query.

    Two kinds of character cannot be quoted into safety and are handled first. SQLite
    reads the MATCH text as a C string, so a NUL would end it inside a quoted term and
    leave the quote unterminated; it separates terms instead. A lone surrogate cannot be
    encoded as UTF-8, so binding it raises; it is dropped.
    """
    terms: list[str] = []
    encodable = text.encode("utf-8", "ignore").decode("utf-8")
    for raw in encodable.replace("\x00", " ").split():
        if not any(ch.isalnum() for ch in raw) or _bare_word(raw) in stopwords:
            continue
        terms.append('"' + raw.replace('"', '""') + '"')
        if len(terms) >= max_terms:
            break
    return " OR ".join(terms) if terms else None


def _absorbable_keyword_error(exc: sqlite3.OperationalError) -> str | None:
    """Name the expected reason a keyword search failed, or ``None`` for any other error.

    One cause is expected and absorbed: FTS5 rejected the query. Anything else (a locked
    database, an I/O error, a bug in the SQL) is not a keyword-search condition and must
    surface.
    """
    message = str(exc).lower()
    if "fts5" in message:
        return "FTS5 rejected the query"
    return None


def search_thoughts_by_keyword(
    conn: sqlite3.Connection,
    *,
    query_text: str,
    k: int,
    filter_: Filter | None = None,
    stopwords: Collection[str] = frozenset(),
    with_count: bool = True,
) -> tuple[list[tuple[dict[str, Any], float]], int]:
    """Run a BM25 keyword search over ``thought_fts`` with the metadata filter.

    Returns ``(list of (row_dict, score), total_found)``, best match first.
    ``score`` is the negated ``bm25()`` value, so higher is better.
    ``total_found`` is the number of filter-eligible thoughts matching the
    query (NOT capped to ``k``). Pending-embedding rows are excluded, as they
    are from vector search.

    ``stopwords`` lists words to leave out of the query (see :func:`build_fts_query`);
    none by default.

    ``with_count=False`` skips the query that counts every match, for a caller that
    discards the total: ``total_found`` is then 0, not a count.

    A query with no searchable term returns ``([], 0)``. So does a query FTS5
    rejects (which :func:`build_fts_query` should already prevent): the
    ``sqlite3.OperationalError`` is logged at WARNING and absorbed, without the
    caller's query text. Any other ``OperationalError`` (``database is
    locked``, I/O errors) propagates unchanged.
    """
    if k <= 0:
        return [], 0
    match_query = build_fts_query(query_text, stopwords=stopwords)
    if match_query is None:
        return [], 0

    where_sql, filter_params = _build_where_clause(filter_, require_embedding=True)
    # The eligible set is a subquery over ``thoughts`` alone: the filter clauses use bare
    # column names, and ``thought_fts`` has its own ``prefix`` and ``tags`` columns.
    # ``where_sql`` is literal column names + `?` placeholders; user values bind below.
    eligible_sql = f"t.id IN (SELECT id FROM thoughts{where_sql})"  # noqa: S608
    match_params = [match_query, *filter_params]

    from_sql = "FROM thought_fts JOIN thoughts t ON t.id = thought_fts.thought_id"
    count_sql = f"SELECT COUNT(*) {from_sql} WHERE thought_fts MATCH ? AND {eligible_sql}"
    sql = (
        f"SELECT {_QUALIFIED_THOUGHT_COLUMNS}, bm25(thought_fts) AS bm25_rank {from_sql} "
        f"WHERE thought_fts MATCH ? AND {eligible_sql} "
        "ORDER BY bm25_rank ASC, t.id ASC LIMIT ?"
    )
    try:
        total_found = int(conn.execute(count_sql, match_params).fetchone()[0]) if with_count else 0
        rows = conn.execute(sql, [*match_params, k]).fetchall()
    except sqlite3.OperationalError as exc:
        reason = _absorbable_keyword_error(exc)
        if reason is None:
            raise
        # Only the fixed reason is logged: SQLite's message can echo part of the query.
        _log.warning("keyword search skipped: %s", reason)
        return [], 0

    # bm25() is lower-is-better (more negative = better); negate so higher is better.
    return [
        (_row_to_dict(row[:_THOUGHT_COLUMN_COUNT]), -float(row[_THOUGHT_COLUMN_COUNT]))
        for row in rows
    ], total_found


def update_thought_metadata(
    conn: sqlite3.Connection,
    thought_id: UUID | str,
    *,
    prefix: str | None = None,
    portability: Portability | None = None,
    source: str | None = None,
    tags: Sequence[str] | None = None,
    vault_name: str | None = None,
    updated_at: datetime | str | None = None,
    legacy_id: str | None = None,
) -> bool:
    """Patch metadata-only fields on an existing thought. Returns True if updated.

    A new ``prefix`` or ``tags`` is carried into the thought's keyword-index row
    in the same transaction.
    """
    sets: list[str] = []
    params: list[Any] = []
    if prefix is not None:
        sets.append("prefix = ?")
        params.append(prefix)
    if portability is not None:
        sets.append("portability = ?")
        params.append(portability)
    if source is not None:
        sets.append("source = ?")
        params.append(source)
    if tags is not None:
        sets.append("tags = ?")
        params.append(_serialize_tags(tags))
    if vault_name is not None:
        sets.append("vault_name = ?")
        params.append(vault_name)
    if updated_at is not None:
        sets.append("updated_at = ?")
        params.append(_normalize_dt(updated_at))
    if legacy_id is not None:
        sets.append("legacy_id = ?")
        params.append(legacy_id)

    if not sets:
        return False
    sid = _normalize_id(thought_id)
    params.append(sid)
    # `sets` is built from a closed list of literal "col = ?" strings.
    update_sql = f"UPDATE thoughts SET {', '.join(sets)} WHERE id = ?"  # noqa: S608
    with _transaction(conn):
        cursor = conn.execute(update_sql, params)
        updated = cursor.rowcount > 0
        if updated and (prefix is not None or tags is not None):
            _refresh_fts_prefix_and_tags(conn, sid)
    return updated


def update_thought_body(
    conn: sqlite3.Connection,
    thought_id: UUID | str,
    *,
    fingerprint: str,
    updated_at: datetime | str,
    embedding: Sequence[float] | None = None,
    body: str | None = None,
) -> bool:
    """Body changed: refresh fingerprint, advance updated_at, re-embed.

    When ``embedding`` is None, the row's ``embedding_status`` is set to
    ``pending`` and the embedding row is removed; the next reindex will
    regenerate it.

    ``body`` is the new text. When given, the thought's keyword-index row is
    rewritten in the same transaction, with the prefix and tags read from the
    ``thoughts`` row; without it the keyword index keeps the old text.
    """
    sid = _normalize_id(thought_id)
    with _transaction(conn):
        cursor = conn.execute(
            "UPDATE thoughts SET fingerprint = ?, updated_at = ?, "
            "embedding_status = ?, embedding_error = NULL "
            "WHERE id = ?",
            (
                fingerprint,
                _normalize_dt(updated_at),
                "ok" if embedding is not None else "pending",
                sid,
            ),
        )
        if cursor.rowcount == 0:
            return False
        if body is not None:
            prefix, tags = _thought_prefix_and_tags(conn, sid)
            upsert_fts_row(conn, sid, prefix=prefix, tags=tags, body=body)
        conn.execute("DELETE FROM thought_embeddings WHERE thought_id = ?", (sid,))
        if embedding is not None:
            conn.execute(
                "INSERT INTO thought_embeddings(thought_id, embedding) VALUES (?, ?)",
                (sid, _serialize_vector(embedding)),
            )
    return True


def delete_thought(conn: sqlite3.Connection, thought_id: UUID | str) -> bool:
    """Remove a thought row + its embedding, keyword-index and link rows. True if deleted.

    The link rows removed are the ones the thought records; links other thoughts record to
    it stay, as their frontmatter does.
    """
    sid = _normalize_id(thought_id)
    with _transaction(conn):
        conn.execute("DELETE FROM thought_embeddings WHERE thought_id = ?", (sid,))
        delete_fts_rows(conn, [sid])
        delete_links_from(conn, [sid])
        cursor = conn.execute("DELETE FROM thoughts WHERE id = ?", (sid,))
    return cursor.rowcount > 0


def upsert_embedding(
    conn: sqlite3.Connection,
    thought_id: UUID | str,
    embedding: Sequence[float],
) -> None:
    """Insert or replace the embedding row; mark the thought row's status as ``ok``."""
    sid = _normalize_id(thought_id)
    with _transaction(conn):
        conn.execute("DELETE FROM thought_embeddings WHERE thought_id = ?", (sid,))
        conn.execute(
            "INSERT INTO thought_embeddings(thought_id, embedding) VALUES (?, ?)",
            (sid, _serialize_vector(embedding)),
        )
        conn.execute(
            "UPDATE thoughts SET embedding_status = 'ok', embedding_error = NULL WHERE id = ?",
            (sid,),
        )


def mark_embedding_status(
    conn: sqlite3.Connection,
    thought_id: UUID | str,
    status: Literal["ok", "pending", "failed"],
    error_message: str | None = None,
) -> bool:
    """Update the embedding_status (and optional error message) for a thought."""
    sid = _normalize_id(thought_id)
    with _transaction(conn):
        cursor = conn.execute(
            "UPDATE thoughts SET embedding_status = ?, embedding_error = ? WHERE id = ?",
            (status, error_message, sid),
        )
    return cursor.rowcount > 0


def list_thoughts_with_status(
    conn: sqlite3.Connection,
    status: Literal["ok", "pending", "failed"],
) -> list[dict[str, Any]]:
    """Helper for ``engram doctor --repair``: enumerate rows in a given status."""
    cursor = conn.execute(
        "SELECT id, schema_version, prefix, portability, source, created_at, updated_at, "
        "fingerprint, file_path, vault_name, tags, legacy_id, "
        "embedding_status, embedding_error, captured_by FROM thoughts WHERE embedding_status = ?",
        (status,),
    )
    return [_row_to_dict(row) for row in cursor.fetchall()]


def get_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """Aggregate counts and timestamps for ``thought_stats``.

    Returns a dict with: ``total_count``, ``by_prefix``, ``by_portability``,
    ``by_source``, ``by_vault``, ``oldest`` (or None if empty), ``newest``,
    ``index_size_bytes`` (sum of WAL + main DB; computed by caller via Path).

    ``total_count`` includes pending-embedding rows so it matches the markdown
    file count on disk; search excludes pending rows separately.
    """
    total = int(conn.execute("SELECT COUNT(*) FROM thoughts").fetchone()[0])

    by_prefix: dict[str, int] = {
        row[0]: int(row[1])
        for row in conn.execute("SELECT prefix, COUNT(*) FROM thoughts GROUP BY prefix")
    }
    by_portability_raw: dict[str, int] = {
        row[0]: int(row[1])
        for row in conn.execute("SELECT portability, COUNT(*) FROM thoughts GROUP BY portability")
    }
    by_portability = {
        "portable": by_portability_raw.get("portable", 0),
        "sensitive": by_portability_raw.get("sensitive", 0),
        "block": by_portability_raw.get("block", 0),
    }
    by_source: dict[str, int] = {
        row[0]: int(row[1])
        for row in conn.execute("SELECT source, COUNT(*) FROM thoughts GROUP BY source")
    }
    by_vault: dict[str, int] = {
        row[0]: int(row[1])
        for row in conn.execute("SELECT vault_name, COUNT(*) FROM thoughts GROUP BY vault_name")
    }

    oldest_row = conn.execute(
        "SELECT created_at FROM thoughts ORDER BY created_at ASC LIMIT 1"
    ).fetchone()
    newest_row = conn.execute(
        "SELECT created_at FROM thoughts ORDER BY created_at DESC LIMIT 1"
    ).fetchone()

    return {
        "total_count": total,
        "by_prefix": by_prefix,
        "by_portability": by_portability,
        "by_source": by_source,
        "by_vault": by_vault,
        "oldest": oldest_row[0] if oldest_row else None,
        "newest": newest_row[0] if newest_row else None,
    }


def iter_all_thought_paths(conn: sqlite3.Connection) -> Iterable[tuple[str, str]]:
    """Yield ``(id, file_path)`` for all thoughts; used by reindex orphan detection."""
    cursor = conn.execute("SELECT id, file_path FROM thoughts")
    yield from cursor.fetchall()


def list_all_thought_rows(
    conn: sqlite3.Connection,
    *,
    prefix: str | None = None,
) -> list[dict[str, Any]]:
    """Return every thought row (optionally one prefix), unpaginated.

    The consolidation passes need the whole corpus at once; the paginated
    ``list_thoughts`` would force an arbitrary limit.
    """
    sql = (
        "SELECT id, schema_version, prefix, portability, source, created_at, updated_at, "
        "fingerprint, file_path, vault_name, tags, legacy_id, "
        "embedding_status, embedding_error, captured_by FROM thoughts"
    )
    params: list[Any] = []
    if prefix is not None:
        sql += " WHERE prefix = ?"
        params.append(prefix)
    sql += " ORDER BY created_at, id"
    cursor = conn.execute(sql, params)
    return [_row_to_dict(row) for row in cursor.fetchall()]


def fetch_all_embeddings(conn: sqlite3.Connection) -> dict[str, list[float]]:
    """Return ``{thought_id: vector}`` for every ``embedding_status='ok'`` thought.

    The consolidation similarity pass needs the full vector set (single-query
    KNN would truncate large clusters). ``vec_to_json`` keeps the read
    portable regardless of sqlite-vec's internal storage form.
    """
    cursor = conn.execute(
        "SELECT e.thought_id, vec_to_json(e.embedding) "
        "FROM thought_embeddings e "
        "JOIN thoughts t ON t.id = e.thought_id "
        "WHERE t.embedding_status = 'ok'"
    )
    return {str(row[0]): [float(x) for x in json.loads(row[1])] for row in cursor.fetchall()}


def delete_thought_rows(conn: sqlite3.Connection, thought_ids: Sequence[UUID | str]) -> int:
    """Delete rows, embeddings, keyword-index and link rows of ``thought_ids`` in ONE transaction.

    Used by consolidation apply after originals are archived: either every
    superseded row in the cluster leaves the index or none do.
    """
    sids = [(_normalize_id(tid),) for tid in thought_ids]
    if not sids:
        return 0
    with _transaction(conn):
        conn.executemany("DELETE FROM thought_embeddings WHERE thought_id = ?", sids)
        delete_fts_rows(conn, thought_ids)
        delete_links_from(conn, thought_ids)
        cursor = conn.executemany("DELETE FROM thoughts WHERE id = ?", sids)
    return max(0, cursor.rowcount)


__all__ = [
    "DEFAULT_VAULT_NAME",
    "FtsSource",
    "cosine_similarity_for_ids",
    "count_fts_rows",
    "count_thought_rows",
    "count_thoughts_with_fts_row",
    "delete_fts_rows",
    "delete_links_from",
    "delete_orphan_fts_rows",
    "delete_orphan_link_rows",
    "delete_thought",
    "delete_thought_rows",
    "entity_counts",
    "entity_names_of",
    "fetch_all_embeddings",
    "get_fts_thought_ids",
    "get_stats",
    "get_thought_row",
    "get_thought_rows_by_fingerprint",
    "incoming_links",
    "indexed_link_keys",
    "insert_thought",
    "iter_all_thought_paths",
    "link_rows_by_source",
    "link_targets_without_thought",
    "linked_neighbour_rows",
    "list_all_thought_rows",
    "list_thoughts",
    "list_thoughts_with_status",
    "mark_embedding_status",
    "outgoing_links",
    "replace_links_for",
    "search_thoughts_by_vector",
    "set_entities_for",
    "update_thought_body",
    "update_thought_metadata",
    "upsert_embedding",
    "upsert_fts_row",
    "write_fts_row",
]
