"""Tests for engram.context.reader - the read-only vault reader behind ``engram brief``.

Every listing and keyword search is compared with :class:`VaultStorage` over the same index:
the reader exists so the CLI can build the brief beside a running daemon without becoming a
second writer, and it must see exactly what the facade sees.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from engram.config.models import BriefConfig
from engram.context import build_brief
from engram.context.reader import ReadOnlyVaultReader
from engram.models.frontmatter import RecordedLink
from engram.models.mcp import Filter, SearchMode, SortOption
from engram.storage.facade import VaultStorage
from engram.storage.sqlite import open_connection_readonly

_DIM = 384
_NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


def _vec(slot: int) -> list[float]:
    vec = [0.0] * _DIM
    vec[slot] = 1.0
    return vec


def _db(root: Path) -> Path:
    return root / ".indexes" / "engram.db"


def _open_storage(root: Path) -> VaultStorage:
    return VaultStorage(
        thoughts_dir=root / "thoughts",
        index_db_path=_db(root),
        embedding_dim=_DIM,
        embedding_model_name="BAAI/bge-small-en-v1.5",
        vault_name="default",
    )


@contextmanager
def _reader(root: Path, db_path: Path | None = None) -> Iterator[ReadOnlyVaultReader]:
    conn = open_connection_readonly(db_path or _db(root))
    try:
        yield ReadOnlyVaultReader(conn, root / "thoughts", "default")
    finally:
        conn.close()


@pytest.fixture
def vault_root(tmp_path: Path) -> Path:
    """A closed vault: every section's prefixes, all three tiers, a resolved loop, a pending row."""
    storage = _open_storage(tmp_path)
    try:
        storage.capture(
            content="[Style] short sentences over long ones",
            embedding=_vec(0),
            created_at=_NOW - timedelta(days=3),
        )
        friction = storage.capture(
            content="[Friction] the sqlite index locked during sync",
            embedding=_vec(1),
            created_at=_NOW - timedelta(days=2),
        )
        storage.capture(
            content="[Resolution] retry the sqlite write with a busy timeout",
            embedding=_vec(2),
            created_at=_NOW - timedelta(days=1),
            links=[RecordedLink(to=friction.id, type="resolves")],
        )
        storage.capture(
            content="[Action Item] write the sqlite migration notes",
            embedding=_vec(3),
            created_at=_NOW - timedelta(days=4),
        )
        storage.capture(
            content="[Decision] keep a decision log in the vault",
            embedding=_vec(4),
            created_at=_NOW - timedelta(days=5),
        )
        storage.capture(
            content="[Note] sqlite row still waiting for its embedding",
            created_at=_NOW - timedelta(days=6),
        )
        storage.capture(
            content="[Note] sensitive sqlite detail",
            portability="sensitive",
            embedding=_vec(5),
            created_at=_NOW - timedelta(days=7),
        )
        storage.capture(
            content="[Note] blocked sqlite detail",
            portability="block",
            embedding=_vec(6),
            created_at=_NOW - timedelta(days=8),
        )
    finally:
        storage.close()
    return tmp_path


_LIST_CASES: list[tuple[Filter | None, SortOption, int, int]] = [
    (None, "created_at_desc", 50, 0),
    (None, "updated_at_desc", 3, 2),
    (Filter(prefix=["Note", "Style"]), "created_at_asc", 50, 0),
    (Filter(portability=["portable"]), "updated_at_desc", 50, 0),
    (Filter(prefix=["Friction", "Action Item"], unresolved=True), "updated_at_desc", 50, 0),
]


@pytest.mark.parametrize(("filter_", "sort", "limit", "offset"), _LIST_CASES)
def test_list_thoughts_matches_the_facade(
    vault_root: Path, filter_: Filter | None, sort: SortOption, limit: int, offset: int
) -> None:
    storage = _open_storage(vault_root)
    try:
        expected = storage.list_thoughts(filter_=filter_, limit=limit, offset=offset, sort=sort)
    finally:
        storage.close()
    with _reader(vault_root) as reader:
        got = reader.list_thoughts(filter_=filter_, limit=limit, offset=offset, sort=sort)
    assert got[0], "the case lists nothing, so the comparison proves nothing"
    assert got == expected


def test_list_thoughts_reads_each_body_from_its_markdown(vault_root: Path) -> None:
    with _reader(vault_root) as reader:
        rows, total = reader.list_thoughts(
            filter_=Filter(prefix="Style"), limit=5, offset=0, sort="updated_at_desc"
        )
    assert total == 1
    assert rows[0].content.strip() == "[Style] short sentences over long ones"
    assert rows[0].file_path is not None
    assert rows[0].file_path.is_file()


@pytest.mark.parametrize(
    ("query", "filter_"),
    [
        ("sqlite", Filter(portability=["portable"])),
        ("sqlite", Filter(portability=["portable", "sensitive"])),
        ("sqlite", None),
        # "the" is an English function word: the facade's keyword mode keeps it, so must this.
        ("the decision", Filter(portability=["portable"])),
        ('sqlite" OR NOT * (', None),
    ],
)
def test_keyword_search_matches_the_facade(
    vault_root: Path, query: str, filter_: Filter | None
) -> None:
    storage = _open_storage(vault_root)
    try:
        expected = storage.search(
            query_embedding=None, k=10, filter_=filter_, query_text=query, mode="keyword"
        )
    finally:
        storage.close()
    with _reader(vault_root) as reader:
        got = reader.search(
            query_embedding=None, k=10, filter_=filter_, query_text=query, mode="keyword"
        )
    assert got[0], "the case finds nothing, so the comparison proves nothing"
    assert got == expected
    assert all(hit.similarity == 0.0 and hit.matched_by == ["keyword"] for hit in got[0])


def test_keyword_search_leaves_out_pending_rows_and_honours_the_tier_filter(
    vault_root: Path,
) -> None:
    with _reader(vault_root) as reader:
        hits, total = reader.search(
            query_embedding=None,
            k=10,
            filter_=Filter(portability=["portable"]),
            query_text="sqlite",
            mode="keyword",
        )
    texts = [hit.content for hit in hits]
    assert total == len(hits) == 3
    assert not any("waiting for its embedding" in text for text in texts)
    assert not any("sensitive" in text or "blocked" in text for text in texts)


@pytest.mark.parametrize("mode", ["semantic", "hybrid", "auto"])
def test_search_refuses_every_mode_but_keyword(vault_root: Path, mode: SearchMode) -> None:
    with _reader(vault_root) as reader, pytest.raises(ValueError, match="keyword"):
        reader.search(query_embedding=_vec(0), k=5, filter_=None, query_text="sqlite", mode=mode)


def test_keyword_search_needs_query_text(vault_root: Path) -> None:
    with _reader(vault_root) as reader, pytest.raises(ValueError, match="query_text"):
        reader.search(query_embedding=None, k=5, filter_=None, query_text=None, mode="keyword")


def test_the_connection_the_reader_runs_on_refuses_writes(vault_root: Path) -> None:
    conn = open_connection_readonly(_db(vault_root))
    try:
        reader = ReadOnlyVaultReader(conn, vault_root / "thoughts", "default")
        assert reader.list_thoughts(filter_=None, limit=1, offset=0, sort="updated_at_desc")[0]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM thoughts")
    finally:
        conn.close()


def test_a_brief_over_the_reader_matches_a_brief_over_the_facade(vault_root: Path) -> None:
    config = BriefConfig(
        core_prefixes=["Style"],
        open_prefixes=["Action Item", "Friction"],
        recent_prefixes=["Decision", "Resolution"],
        recent_days=30,
    )
    storage = _open_storage(vault_root)
    try:
        expected = build_brief(
            storage, config=config, query="sqlite", now=_NOW, include_sensitive=True
        )
    finally:
        storage.close()
    with _reader(vault_root) as reader:
        got = build_brief(reader, config=config, query="sqlite", now=_NOW, include_sensitive=True)
    assert [section.title for section in got.sections] == [
        "Core",
        "Open loops",
        "Recent",
        "Relevant",
    ]
    assert got == expected
