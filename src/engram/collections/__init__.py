"""External collections: folders engram searches by keyword but never owns (ADR 014).

A collection is declared in the per-user config. Its index is a separate SQLite file
outside the folder; :func:`index_collection` builds it and :func:`search_collections`
reads it. Nothing here touches a vault, and nothing writes into a collection's folder.
"""

from engram.collections.chunking import MAX_CHUNK_CHARS, Chunk, chunk_text
from engram.collections.index import (
    SCHEMA_VERSION,
    IndexReport,
    IndexStatus,
    check_collection,
    collection_root,
    default_index_path,
    index_collection,
    index_path_for,
    open_index_readonly,
    read_status,
)
from engram.collections.search import collection_status, contexts_for, search_collections

__all__ = [
    "MAX_CHUNK_CHARS",
    "SCHEMA_VERSION",
    "Chunk",
    "IndexReport",
    "IndexStatus",
    "check_collection",
    "chunk_text",
    "collection_root",
    "collection_status",
    "contexts_for",
    "default_index_path",
    "index_collection",
    "index_path_for",
    "open_index_readonly",
    "read_status",
    "search_collections",
]
