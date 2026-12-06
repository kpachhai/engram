"""Search one or more collections' indexes by keyword (ADR 014).

Each collection is searched with BM25 over its own index, opened read-only; nothing here
indexes or writes. Several collections' rankings are merged by position (reciprocal rank
fusion), because BM25 scores from two indexes do not share a scale. A hit from a collection
whose tier is withheld keeps its location and loses its text and heading. A collection that
overlaps a vault is not searched at all, whatever its index holds: the per-user config check
cannot see a vault served by ``--config`` from outside the list.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Sequence
from pathlib import Path, PurePosixPath

from engram.collections.index import (
    SCHEMA_VERSION,
    collection_root,
    index_path_for,
    open_index_readonly,
    read_status,
)
from engram.config.models import CollectionConfig, paths_overlap
from engram.errors import CollectionError
from engram.models.mcp import (
    MAX_COLLECTION_HITS,
    CollectionHit,
    CollectionSearchOutput,
    CollectionStatus,
)
from engram.models.thought import WITHHELD_CONTENT, is_withheld
from engram.storage.fusion import RRF_K
from engram.storage.sqlite_queries import ENGLISH_STOPWORDS, build_fts_query

_SEARCH_SQL = (
    "SELECT c.path, c.heading, c.line_start, c.line_end, c.text,"
    " bm25(chunk_fts, 2.0, 1.0) AS rank"  # a heading match counts double
    " FROM chunk_fts JOIN chunks AS c ON c.id = chunk_fts.rowid"
    " WHERE chunk_fts MATCH ? ORDER BY rank, c.path, c.line_start LIMIT ?"
)


def contexts_for(config: CollectionConfig, path: str) -> list[str]:
    """The collection's descriptions of the prefixes ``path`` sits under, widest first.

    A prefix matches whole path components (``work`` matches ``work/a.md``, never
    ``workshop/a.md``); ``""`` and ``"/"`` describe the whole collection.
    """
    parts = PurePosixPath(path).parts
    matched: list[tuple[int, str]] = []
    for prefix, description in config.contexts.items():
        prefix_parts = PurePosixPath(prefix.strip("/")).parts if prefix.strip("/") else ()
        if parts[: len(prefix_parts)] == prefix_parts:
            matched.append((len(prefix_parts), description))
    return [description for _, description in sorted(matched, key=lambda item: item[0])]


def _select(
    configs: Sequence[CollectionConfig], names: Sequence[str] | None
) -> list[CollectionConfig]:
    if names is None:
        return list(configs)
    by_name = {config.name: config for config in configs}
    unknown = [name for name in names if name not in by_name]
    if unknown:
        known = ", ".join(sorted(by_name)) or "none are configured"
        msg = f"unknown collection(s): {', '.join(unknown)}; known: {known}"
        raise CollectionError(msg)
    return [by_name[name] for name in dict.fromkeys(names)]


def _search_one(
    config: CollectionConfig,
    match: str | None,
    k: int,
    tiers: Collection[str],
    vault_paths: Sequence[Path],
) -> tuple[CollectionStatus, list[CollectionHit]]:
    status = CollectionStatus(name=config.name, portability=config.portability)
    if any(paths_overlap(config.path, vault) for vault in vault_paths):
        status.problem = "overlaps a vault, so it is not searched; move the collection or the vault"
        return status, []
    hint = f"run `engram collections index {config.name}`"
    conn = open_index_readonly(index_path_for(config))
    if conn is None:
        status.problem = f"not indexed yet; {hint}"
        return status, []
    try:
        recorded = read_status(conn)
        status.indexed_at = recorded.indexed_at
        status.files = recorded.files
        status.chunks = recorded.chunks
        if recorded.schema_version != SCHEMA_VERSION:
            status.problem = f"indexed by another engram version; {hint}"
            return status, []
        if recorded.root != str(collection_root(config)):
            status.problem = f"indexed for a different folder; {hint}"
            return status, []
        if match is None:
            return status, []
        rows = conn.execute(_SEARCH_SQL, (match, k)).fetchall()
    except sqlite3.Error as exc:
        status.problem = f"index could not be read ({exc}); {hint}"
        return status, []
    finally:
        conn.close()
    withheld = is_withheld(config.portability, tiers)
    hits = [
        CollectionHit(
            collection=config.name,
            path=path,
            heading=None if withheld else heading,
            line_start=line_start,
            line_end=line_end,
            text=WITHHELD_CONTENT.format(tier=config.portability) if withheld else text,
            contexts=contexts_for(config, path),
            portability=config.portability,
            withheld=withheld,
            score=-float(rank),
        )
        for path, heading, line_start, line_end, text, rank in rows
    ]
    return status, hits


def collection_status(
    config: CollectionConfig, *, vault_paths: Sequence[Path] = ()
) -> CollectionStatus:
    """What ``search_collections`` would report about ``config`` before searching it."""
    status, _ = _search_one(config, None, 1, (), vault_paths)
    return status


def search_collections(
    configs: Sequence[CollectionConfig],
    query: str,
    *,
    names: Sequence[str] | None = None,
    k: int = 10,
    withhold_bodies_for: Collection[str] = (),
    vault_paths: Sequence[Path] = (),
) -> CollectionSearchOutput:
    """Search ``names`` (every collection when ``None``) for ``query``; hits best first.

    A collection that cannot be searched (overlapping one of ``vault_paths``, never indexed,
    indexed for another folder, unreadable) contributes no hits and says why in its status;
    the others still answer. Raises :class:`CollectionError` for a name that is not
    configured.
    """
    if not 1 <= k <= MAX_COLLECTION_HITS:
        msg = f"k must be between 1 and {MAX_COLLECTION_HITS}, got {k}"
        raise CollectionError(msg)
    selected = _select(configs, names)
    match = build_fts_query(query, stopwords=ENGLISH_STOPWORDS)
    output = CollectionSearchOutput()
    ranked: list[tuple[float, int, int, CollectionHit]] = []
    for order, config in enumerate(selected):
        status, hits = _search_one(config, match, k, withhold_bodies_for, vault_paths)
        output.collections.append(status)
        for rank, hit in enumerate(hits, start=1):
            ranked.append((1.0 / (RRF_K + rank), order, rank, hit))
    ranked.sort(key=lambda item: (-item[0], item[1], item[2]))
    output.results = [hit for _, _, _, hit in ranked[:k]]
    return output


__all__ = ["collection_status", "contexts_for", "search_collections"]
