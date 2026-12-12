"""A read-only :class:`~engram.context.brief.BriefSource` over an index connection.

``engram brief`` runs beside a daemon that owns the vault, so it must never become a second
writer: it builds the brief through this reader over a connection from
:func:`~engram.storage.sqlite.open_connection_readonly`, and the reader issues reads only.
Rows become thoughts through the facade's own :func:`~engram.storage.facade.row_to_thought`,
so a listing or keyword search here returns what :class:`~engram.storage.facade.VaultStorage`
returns over the same index.

Search runs in keyword mode only: the CLI loads no embedding model, and the brief asks for
keyword mode when it has no query embedding. An index without ``thought_fts`` (from before the
keyword table) gives no keyword results; the query layer absorbs that case and logs it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from pathlib import Path

from engram.models.mcp import Filter, SearchMode, SortOption
from engram.models.thought import Thought, ThoughtWithSimilarity
from engram.storage.facade import row_to_thought
from engram.storage.sqlite_queries import list_thoughts, search_thoughts_by_keyword

#: What ``matched_by`` names for a keyword hit, as the facade's keyword mode reports it.
_KEYWORD_LEG = "keyword"


class ReadOnlyVaultReader:
    """List and keyword-search one vault's index without writing to it.

    The caller owns ``conn`` and closes it. ``vault_name`` names the vault the index belongs
    to; rows carry their own vault name, so it does not filter anything.
    """

    def __init__(self, conn: sqlite3.Connection, thoughts_dir: Path, vault_name: str) -> None:
        """Read through ``conn``; bodies come from the markdown files under ``thoughts_dir``."""
        self._conn = conn
        self._thoughts_dir = thoughts_dir
        # Kept for parity with the brief source's constructor interface; it filters nothing.
        self.vault_name = vault_name

    def list_thoughts(
        self,
        *,
        filter_: Filter | None,
        limit: int,
        offset: int,
        sort: SortOption,
    ) -> tuple[list[Thought], int]:
        """Return one page of thoughts in ``sort`` order and the total match count."""
        rows, total = list_thoughts(
            self._conn, filter_=filter_, limit=limit, offset=offset, sort=sort
        )
        return [row_to_thought(row, self._thoughts_dir) for row in rows], total

    def search(
        self,
        *,
        query_embedding: Sequence[float] | None,
        k: int,
        filter_: Filter | None,
        query_text: str | None,
        mode: SearchMode,
    ) -> tuple[list[ThoughtWithSimilarity], int]:
        """Rank the thoughts matching ``query_text`` by BM25, as the facade's keyword mode does.

        ``query_embedding`` is not read: every result has ``similarity`` 0.0.

        Raises:
            ValueError: ``mode`` is not ``keyword``, or ``query_text`` is None.
        """
        if mode != "keyword":
            msg = f"the read-only reader searches in keyword mode only; got mode {mode!r}"
            raise ValueError(msg)
        if query_text is None:
            msg = "keyword search needs query_text"
            raise ValueError(msg)
        rows, total_found = search_thoughts_by_keyword(
            self._conn, query_text=query_text, k=k, filter_=filter_
        )
        results = [
            ThoughtWithSimilarity(
                **row_to_thought(row, self._thoughts_dir).model_dump(),
                similarity=0.0,
                score=bm25_score,
                matched_by=[_KEYWORD_LEG],
            )
            for row, bm25_score in rows
        ]
        return results, total_found


__all__ = ["ReadOnlyVaultReader"]
