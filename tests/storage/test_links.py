"""Typed links between thoughts: frontmatter is the record, ``thought_links`` the index.

A link (``relates_to``, ``resolves``, ``derived_from``) lives in the ``links`` frontmatter
of the thought it starts from, and one ``thought_links`` row per link mirrors it. Every
write path keeps the rows in step with the markdown; reindex rebuilds them from it.
``Filter.unresolved`` reads the rows, and hybrid search can add the thoughts one link
away from its top results without ever adding one the filter excludes.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Generator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from ruamel.yaml import YAML

from engram.errors import ThoughtNotFoundError, VaultReadOnlyError
from engram.models.frontmatter import Frontmatter, RecordedLink, ThoughtLink
from engram.models.mcp import Filter
from engram.models.thought import Thought
from engram.multivault.aggregator import _query_one_vault, aggregate_search
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage
from engram.storage.fusion import merge_link_neighbours
from engram.storage.markdown import read_thought, split_frontmatter, write_thought
from engram.storage.reindex import ReindexMode, reindex_vault
from engram.storage.sqlite_queries import (
    delete_thought_rows,
    incoming_links,
    insert_thought,
    outgoing_links,
)

_DIM = 4
_QUERY = [1.0, 0.0, 0.0, 0.0]
#: Cosine 0.99 to the query: close, but behind a thought on the query axis itself.
_NEAR = [0.99, (1 - 0.99**2) ** 0.5, 0.0, 0.0]
#: Cosine 0 to the query: no vector search depth reaches it ahead of the distractors.
_FAR = [0.0, 0.0, 1.0, 0.0]
#: More distractors than the vector leg keeps, so a far thought is never among its candidates.
_DISTRACTORS = 30


class _StubCoordinator:
    """Stands in for the sync coordinator: records every path queued for commit."""

    def __init__(self) -> None:
        self.paths: list[Path] = []

    def enqueue(self, path: Path, **_kwargs: object) -> None:
        self.paths.append(path)


def _open(root: Path, name: str = "vault") -> VaultStorage:
    return VaultStorage(
        thoughts_dir=root / name / "thoughts",
        index_db_path=root / name / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name=name,
    )


@pytest.fixture
def storage(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    store = _open(tmp_path)
    yield store
    store.close()


def _capture(
    storage: VaultStorage, content: str, vector: list[float] | None = None, **overrides: Any
) -> Thought:
    return storage.capture(content=content, embedding=vector or _QUERY, **overrides)


def _frontmatter(path: Path) -> dict[str, Any]:
    split = split_frontmatter(path.read_text(encoding="utf-8"))
    assert split is not None
    loaded = YAML(typ="safe").load(split[0])
    assert isinstance(loaded, dict)
    return loaded


def _file_links(path: Path) -> list[dict[str, str]]:
    return list(_frontmatter(path).get("links") or [])


def _all_link_rows(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    return [
        (str(row[0]), str(row[1]), str(row[2]))
        for row in conn.execute(
            "SELECT from_id, to_id, link_type FROM thought_links ORDER BY from_id, to_id, link_type"
        )
    ]


def _ids(thoughts: list[Thought]) -> set[str]:
    return {str(thought.id) for thought in thoughts}


def _parsed(path: Path) -> Thought:
    """The thought a markdown file holds, as ``read_thought`` parses it."""
    loaded = read_thought(path)
    assert loaded is not None
    thought = loaded[0]
    assert thought is not None
    return thought


# === the models ===


def test_a_link_names_its_target_and_one_of_three_types() -> None:
    target = uuid4()
    for link_type in ("relates_to", "resolves", "derived_from"):
        link = ThoughtLink.model_validate({"to": str(target), "type": link_type})
        assert link.to == target
        assert link.type == link_type


@pytest.mark.parametrize(
    "raw",
    [
        {"to": "00000000-0000-0000-0000-000000000001", "type": "contradicts"},
        {"to": "not-a-uuid", "type": "relates_to"},
        {"to": "00000000-0000-0000-0000-000000000001", "type": "resolves", "why": "x"},
        {"type": "resolves"},
    ],
    ids=["unknown-type", "bad-id", "extra-field", "no-target"],
)
def test_a_malformed_link_is_rejected(raw: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        ThoughtLink.model_validate(raw)


def test_a_recorded_link_keeps_a_type_and_keys_a_later_release_may_add() -> None:
    """Frontmatter is read by every later release and written by them too: a link type or
    key this release does not know still parses, and the extra key is kept."""
    target = uuid4()
    link = RecordedLink.model_validate({"to": str(target), "type": "contradicts", "weight": 0.5})
    assert link.type == "contradicts"
    assert link.model_dump(mode="json") == {"to": str(target), "type": "contradicts", "weight": 0.5}
    with pytest.raises(ValidationError):
        RecordedLink.model_validate({"to": str(target), "type": ""})


def test_frontmatter_links_default_to_none_and_parse_when_present() -> None:
    base = {
        "id": str(uuid4()),
        "prefix": "Lesson",
        "source": "tester",
        "created_at": "2026-01-01T00:00:00+00:00",
        "updated_at": "2026-01-01T00:00:00+00:00",
        "fingerprint": "0" * 64,
    }
    assert Frontmatter.model_validate(dict(base)).links is None
    target = uuid4()
    parsed = Frontmatter.model_validate(
        {**base, "links": [{"to": str(target), "type": "resolves"}]}
    )
    assert parsed.links == [RecordedLink(to=target, type="resolves")]


def test_frontmatter_drops_a_malformed_link_entry_with_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    thought_id = uuid4()
    target = uuid4()
    with caplog.at_level(logging.WARNING, logger="engram.models.frontmatter"):
        parsed = Frontmatter.model_validate(
            {
                "id": str(thought_id),
                "prefix": "Lesson",
                "source": "tester",
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
                "fingerprint": "0" * 64,
                "links": [
                    {"type": "resolves"},
                    {"to": "secret-looking-text", "type": "resolves"},
                    {"to": str(target), "type": "resolves"},
                ],
            }
        )
    assert parsed.links == [RecordedLink(to=target, type="resolves")]
    assert str(thought_id) in caplog.text
    assert "2" in caplog.text
    assert "secret-looking-text" not in caplog.text


# === the table ===


def test_the_schema_has_the_link_table_and_its_reverse_index(storage: VaultStorage) -> None:
    names = {
        row[0]
        for row in storage.conn.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('thought_links', 'idx_thought_links_to')"
        )
    }
    assert names == {"thought_links", "idx_thought_links_to"}


def test_the_table_refuses_an_unknown_link_type(storage: VaultStorage) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        storage.conn.execute(
            "INSERT INTO thought_links(from_id, to_id, link_type) VALUES (?, ?, ?)",
            ("a", "b", "contradicts"),
        )


def _insert(storage: VaultStorage, thought_id: str, links: list[RecordedLink]) -> None:
    insert_thought(
        storage.conn,
        thought_id=thought_id,
        prefix="Note",
        portability="portable",
        source="tester",
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
        fingerprint="0" * 64,
        file_path=f"{thought_id}.md",
        body="text",
        links=links,
    )


def test_a_failed_link_insert_rolls_the_thought_row_back(
    storage: VaultStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thought row and its link rows commit together or not at all."""
    thought_id = str(uuid4())

    def failing_link_rows(*_args: Any, **_kwargs: Any) -> int:
        raise sqlite3.IntegrityError("link rows refused")

    monkeypatch.setattr("engram.storage.sqlite_queries._insert_link_rows", failing_link_rows)
    with pytest.raises(sqlite3.IntegrityError):
        _insert(storage, thought_id, [RecordedLink(to=uuid4(), type="relates_to")])
    assert storage.get_by_id(thought_id) is None
    assert _all_link_rows(storage.conn) == []


def test_an_unknown_link_type_gets_no_row_and_rolls_nothing_back(storage: VaultStorage) -> None:
    """The table's CHECK still refuses an unknown type; the writer never sends it one."""
    thought_id = str(uuid4())
    known, later = uuid4(), uuid4()
    _insert(
        storage,
        thought_id,
        [RecordedLink(to=later, type="contradicts"), RecordedLink(to=known, type="resolves")],
    )
    assert storage.get_by_id(thought_id) is not None
    assert _all_link_rows(storage.conn) == [(thought_id, str(known), "resolves")]


# === adding and removing ===


def test_add_link_records_the_link_in_the_source_file_and_the_index(
    storage: VaultStorage,
) -> None:
    friction = _capture(storage, "[Friction] the build cache misses on every run")
    resolution = _capture(storage, "[Resolution] key the cache on the lockfile hash")

    assert storage.add_link(resolution.id, friction.id, "resolves") is True

    assert _file_links(resolution.file_path) == [{"to": str(friction.id), "type": "resolves"}]
    assert _file_links(friction.file_path) == []
    assert outgoing_links(storage.conn, resolution.id) == [(str(friction.id), "resolves")]
    assert incoming_links(storage.conn, friction.id) == [(str(resolution.id), "resolves")]
    assert storage.links_for(friction.id) == ([], [(str(resolution.id), "resolves")])
    assert storage.links_for(resolution.id) == ([(str(friction.id), "resolves")], [])


def test_adding_a_link_already_present_changes_nothing(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source")
    target = _capture(storage, "[Lesson] target")
    assert storage.add_link(source.id, target.id, "relates_to") is True
    before = source.file_path.read_bytes()

    assert storage.add_link(source.id, target.id, "relates_to") is False

    assert source.file_path.read_bytes() == before
    assert outgoing_links(storage.conn, source.id) == [(str(target.id), "relates_to")]


def test_two_types_to_one_target_are_two_links(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source")
    target = _capture(storage, "[Lesson] target")
    assert storage.add_link(source.id, target.id, "relates_to") is True
    assert storage.add_link(source.id, target.id, "derived_from") is True
    assert sorted(outgoing_links(storage.conn, source.id)) == [
        (str(target.id), "derived_from"),
        (str(target.id), "relates_to"),
    ]
    assert len(_file_links(source.file_path)) == 2


def test_remove_link_drops_it_from_the_file_and_the_index(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source")
    target = _capture(storage, "[Lesson] target")
    storage.add_link(source.id, target.id, "relates_to")

    assert storage.remove_link(source.id, target.id, "relates_to") is True

    assert "links" not in _frontmatter(source.file_path)
    assert outgoing_links(storage.conn, source.id) == []
    assert incoming_links(storage.conn, target.id) == []


def test_removing_a_link_that_is_not_there_is_a_no_op(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source")
    target = _capture(storage, "[Lesson] target")
    storage.add_link(source.id, target.id, "relates_to")
    before = source.file_path.read_bytes()

    assert storage.remove_link(source.id, target.id, "resolves") is False

    assert source.file_path.read_bytes() == before
    assert outgoing_links(storage.conn, source.id) == [(str(target.id), "relates_to")]


def test_a_link_left_pointing_at_a_deleted_thought_can_still_be_removed(
    storage: VaultStorage,
) -> None:
    source = _capture(storage, "[Lesson] source")
    target = _capture(storage, "[Lesson] target")
    storage.add_link(source.id, target.id, "relates_to")
    storage.delete(target.id)
    # Markdown is the record: the link outlives its target until someone removes it.
    assert _file_links(source.file_path) == [{"to": str(target.id), "type": "relates_to"}]
    assert outgoing_links(storage.conn, source.id) == [(str(target.id), "relates_to")]

    assert storage.remove_link(source.id, target.id, "relates_to") is True
    assert outgoing_links(storage.conn, source.id) == []


@pytest.mark.parametrize("remove", [False, True], ids=["add", "remove"])
def test_a_thought_cannot_link_to_itself(storage: VaultStorage, remove: bool) -> None:
    thought = _capture(storage, "[Lesson] alone")
    before = thought.file_path.read_bytes()
    change = storage.remove_link if remove else storage.add_link
    with pytest.raises(ValueError, match="itself"):
        change(thought.id, thought.id, "relates_to")
    assert thought.file_path.read_bytes() == before
    assert _all_link_rows(storage.conn) == []


def test_a_link_to_an_unknown_thought_is_refused(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source")
    before = source.file_path.read_bytes()
    with pytest.raises(ThoughtNotFoundError):
        storage.add_link(source.id, uuid4(), "relates_to")
    assert source.file_path.read_bytes() == before
    assert _all_link_rows(storage.conn) == []


@pytest.mark.parametrize("remove", [False, True], ids=["add", "remove"])
def test_a_link_from_an_unknown_thought_is_refused(storage: VaultStorage, remove: bool) -> None:
    target = _capture(storage, "[Lesson] target")
    change = storage.remove_link if remove else storage.add_link
    with pytest.raises(ThoughtNotFoundError):
        change(uuid4(), target.id, "relates_to")
    assert _all_link_rows(storage.conn) == []


def test_a_link_to_a_thought_in_another_vault_is_refused_like_an_unknown_one(
    tmp_path: Path,
) -> None:
    here = _open(tmp_path, "here")
    there = _open(tmp_path, "there")
    try:
        source = _capture(here, "[Lesson] in this vault")
        elsewhere = _capture(there, "[Lesson] in the other vault")
        with pytest.raises(ThoughtNotFoundError):
            here.add_link(source.id, elsewhere.id, "relates_to")
        assert _all_link_rows(here.conn) == []
    finally:
        here.close()
        there.close()


@pytest.mark.parametrize("remove", [False, True], ids=["add", "remove"])
def test_a_read_only_vault_refuses_link_changes(storage: VaultStorage, remove: bool) -> None:
    source = _capture(storage, "[Lesson] source")
    target = _capture(storage, "[Lesson] target")
    storage.set_read_only_role(read_only=True)
    change = storage.remove_link if remove else storage.add_link
    with pytest.raises(VaultReadOnlyError):
        change(source.id, target.id, "relates_to")


def test_a_link_change_rewrites_only_the_links_of_the_source_file(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source body\nwith two lines", tags=["infra"])
    target = _capture(storage, "[Lesson] target")
    before = _frontmatter(source.file_path)
    body_before = split_frontmatter(source.file_path.read_text(encoding="utf-8"))
    target_before = target.file_path.read_bytes()

    storage.add_link(source.id, target.id, "relates_to")

    after = _frontmatter(source.file_path)
    assert after.pop("links") == [{"to": str(target.id), "type": "relates_to"}]
    assert after == before  # updated_at included: a link is not an edit of the thought
    body_after = split_frontmatter(source.file_path.read_text(encoding="utf-8"))
    assert body_before is not None
    assert body_after is not None
    assert body_after[1] == body_before[1]
    assert target.file_path.read_bytes() == target_before
    row = storage.get_by_id(source.id)
    assert row is not None
    assert row.updated_at == source.updated_at


def test_a_link_change_is_queued_for_sync(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source")
    target = _capture(storage, "[Lesson] target")
    coordinator = _StubCoordinator()
    storage.set_sync_coordinator(coordinator)

    storage.add_link(source.id, target.id, "relates_to")
    storage.remove_link(source.id, target.id, "relates_to")

    assert coordinator.paths == [source.file_path, source.file_path]


def test_metadata_and_body_edits_keep_the_links(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source")
    target = _capture(storage, "[Lesson] target")
    storage.add_link(source.id, target.id, "derived_from")

    storage.update_metadata(source.id, tags=["kept"])
    storage.update_body(source.id, new_content="[Lesson] source, reworded", embedding=_QUERY)

    assert _file_links(source.file_path) == [{"to": str(target.id), "type": "derived_from"}]
    assert outgoing_links(storage.conn, source.id) == [(str(target.id), "derived_from")]


def test_capture_with_links_writes_the_frontmatter_and_the_rows(storage: VaultStorage) -> None:
    first = _capture(storage, "[Lesson] first")
    second = _capture(storage, "[Lesson] second")
    links = [
        ThoughtLink(to=first.id, type="derived_from"),
        ThoughtLink(to=second.id, type="relates_to"),
        ThoughtLink(to=first.id, type="derived_from"),  # a repeat is stored once
    ]

    new = _capture(storage, "[Pattern] distilled from both", links=links)

    assert _file_links(new.file_path) == [
        {"to": str(first.id), "type": "derived_from"},
        {"to": str(second.id), "type": "relates_to"},
    ]
    assert sorted(outgoing_links(storage.conn, new.id)) == sorted(
        [(str(first.id), "derived_from"), (str(second.id), "relates_to")]
    )


# === delete paths ===


def test_deleting_the_source_removes_its_link_rows(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source")
    target = _capture(storage, "[Lesson] target")
    storage.add_link(source.id, target.id, "relates_to")

    storage.delete(source.id)

    assert _all_link_rows(storage.conn) == []
    assert storage.links_for(target.id) == ([], [])


def test_delete_thought_rows_removes_the_link_rows_of_every_id(storage: VaultStorage) -> None:
    first = _capture(storage, "[Lesson] first")
    second = _capture(storage, "[Lesson] second")
    third = _capture(storage, "[Lesson] third")
    storage.add_link(first.id, third.id, "relates_to")
    storage.add_link(second.id, third.id, "relates_to")
    storage.add_link(third.id, first.id, "relates_to")

    delete_thought_rows(storage.conn, [first.id, second.id])

    assert _all_link_rows(storage.conn) == [(str(third.id), str(first.id), "relates_to")]


# === reindex rebuilds the rows from markdown ===


def _seed_links(storage: VaultStorage) -> list[Thought]:
    first = _capture(storage, "[Friction] first", _QUERY)
    second = _capture(storage, "[Resolution] second", _NEAR)
    third = _capture(
        storage, "[Pattern] third", links=[ThoughtLink(to=first.id, type="derived_from")]
    )
    storage.add_link(second.id, first.id, "resolves")
    storage.add_link(second.id, third.id, "relates_to")
    return [first, second, third]


def _embed(text: str) -> list[float]:
    del text
    return _QUERY


def test_a_full_reindex_rebuilds_the_same_link_rows_from_markdown(storage: VaultStorage) -> None:
    _seed_links(storage)
    expected = _all_link_rows(storage.conn)
    assert len(expected) == 3

    reindex_vault(storage, mode=ReindexMode.FULL, embed_fn=_embed)

    assert _all_link_rows(storage.conn) == expected


def _write_links_by_hand(storage: VaultStorage, thought: Thought, entries: list[Any]) -> None:
    write_thought(
        _parsed(thought.file_path), base_dir=storage.thoughts_dir, extra_fields={"links": entries}
    )


def test_a_link_type_from_a_later_release_is_kept_but_not_indexed(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source")
    other = _capture(storage, "[Lesson] other")
    later = _capture(storage, "[Lesson] linked by a later release")
    third = _capture(storage, "[Lesson] third")
    _write_links_by_hand(
        storage,
        source,
        [
            {"to": str(later.id), "type": "contradicts", "weight": 0.5},
            {"to": str(other.id), "type": "relates_to"},
        ],
    )

    reindex_vault(storage, mode=ReindexMode.FULL, embed_fn=_embed)

    assert storage.get_by_id(source.id) is not None  # the unknown type rolled nothing back
    assert outgoing_links(storage.conn, source.id) == [(str(other.id), "relates_to")]

    assert storage.add_link(source.id, third.id, "derived_from") is True

    assert _file_links(source.file_path) == [
        {"to": str(later.id), "type": "contradicts", "weight": 0.5},
        {"to": str(other.id), "type": "relates_to"},
        {"to": str(third.id), "type": "derived_from"},
    ]
    assert sorted(outgoing_links(storage.conn, source.id)) == sorted(
        [(str(other.id), "relates_to"), (str(third.id), "derived_from")]
    )


def test_a_malformed_link_entry_warns_once_per_thought(
    storage: VaultStorage, caplog: pytest.LogCaptureFixture
) -> None:
    """A running daemon reads a file many times; the warning is said once, then at DEBUG."""
    source = _capture(storage, "[Lesson] source")
    _write_links_by_hand(storage, source, [{"type": "resolves"}])

    with caplog.at_level(logging.DEBUG, logger="engram.models.frontmatter"):
        for _ in range(3):
            read_thought(source.file_path)

    about_source = [record for record in caplog.records if str(source.id) in record.getMessage()]
    assert [record.levelname for record in about_source] == ["WARNING", "DEBUG", "DEBUG"]


def test_a_malformed_link_entry_does_not_keep_its_thought_out_of_the_index(
    storage: VaultStorage, caplog: pytest.LogCaptureFixture
) -> None:
    source = _capture(storage, "[Resolution] source")
    target = _capture(storage, "[Friction] target")
    other = _capture(storage, "[Lesson] other")
    _write_links_by_hand(
        storage,
        source,
        [
            {"type": "resolves"},
            {"to": "not-a-uuid", "type": "resolves"},
            {"to": str(target.id), "type": "resolves"},
        ],
    )

    with caplog.at_level(logging.WARNING, logger="engram.models.frontmatter"):
        reindex_vault(storage, mode=ReindexMode.FULL, embed_fn=_embed)

    assert storage.get_by_id(source.id) is not None
    assert outgoing_links(storage.conn, source.id) == [(str(target.id), "resolves")]
    assert str(source.id) in caplog.text
    # Rewriting the links writes what was understood: the malformed entries go.
    storage.add_link(source.id, other.id, "relates_to")
    assert _file_links(source.file_path) == [
        {"to": str(target.id), "type": "resolves"},
        {"to": str(other.id), "type": "relates_to"},
    ]


def test_an_incremental_reindex_restores_link_rows_that_went_missing(
    storage: VaultStorage,
) -> None:
    _seed_links(storage)
    expected = _all_link_rows(storage.conn)
    storage.conn.execute("DELETE FROM thought_links")

    report = reindex_vault(storage, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert _all_link_rows(storage.conn) == expected
    assert report.links_refreshed == 2  # the two thoughts that carry links


def test_an_incremental_reindex_follows_a_hand_edit_of_the_links(storage: VaultStorage) -> None:
    source = _capture(storage, "[Lesson] source")
    target = _capture(storage, "[Lesson] target")
    other = _capture(storage, "[Lesson] other")
    storage.add_link(source.id, target.id, "relates_to")
    loaded = _parsed(source.file_path)
    write_thought(
        loaded,
        base_dir=storage.thoughts_dir,
        extra_fields={"links": [{"to": str(other.id), "type": "resolves"}]},
    )

    reindex_vault(storage, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert outgoing_links(storage.conn, source.id) == [(str(other.id), "resolves")]


def test_an_incremental_reindex_indexes_the_links_of_a_new_file(
    storage: VaultStorage, tmp_path: Path
) -> None:
    """A file that arrives by ``git pull`` gets its link rows with its thought row."""
    target = _capture(storage, "[Lesson] target")
    elsewhere = _open(tmp_path, "elsewhere")
    try:
        pulled = _capture(elsewhere, "[Lesson] pulled", links=None)
        loaded = _parsed(pulled.file_path)
        arriving = storage.thoughts_dir / pulled.file_path.relative_to(elsewhere.thoughts_dir)
        write_thought(
            loaded.model_copy(update={"file_path": arriving}),
            base_dir=storage.thoughts_dir,
            extra_fields={"links": [{"to": str(target.id), "type": "relates_to"}]},
        )
    finally:
        elsewhere.close()

    report = reindex_vault(storage, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert report.inserted == 1
    assert outgoing_links(storage.conn, pulled.id) == [(str(target.id), "relates_to")]


def test_link_index_check_reports_rows_of_a_thought_that_is_gone(storage: VaultStorage) -> None:
    """Rows whose source thought is gone are out of step; the check names that id."""
    first, second, _third = _seed_links(storage)
    assert storage.link_index_check().out_of_step == []
    gone = str(uuid4())
    storage.conn.execute(
        "INSERT INTO thought_links(from_id, to_id, link_type) VALUES (?, ?, 'relates_to')",
        (gone, str(first.id)),
    )

    check = storage.link_index_check()

    assert check.out_of_step == [gone]
    assert check.recording == 2
    assert str(second.id) not in check.out_of_step  # a thought whose rows match is not flagged


# === Filter.unresolved ===


def _frictions(storage: VaultStorage) -> dict[str, Thought]:
    resolved = _capture(storage, "[Friction] resolved one")
    related = _capture(storage, "[Friction] only related")
    alone = _capture(storage, "[Friction] nobody touched it")
    resolution = _capture(storage, "[Resolution] fixed the first")
    note = _capture(storage, "[Note] mentions the second")
    storage.add_link(resolution.id, resolved.id, "resolves")
    storage.add_link(note.id, related.id, "relates_to")
    return {
        "resolved": resolved,
        "related": related,
        "alone": alone,
        "resolution": resolution,
        "note": note,
    }


def test_unresolved_lists_the_frictions_no_resolution_resolves(storage: VaultStorage) -> None:
    made = _frictions(storage)

    open_items, total = storage.list_thoughts(filter_=Filter(prefix="Friction", unresolved=True))

    assert _ids(open_items) == {str(made["related"].id), str(made["alone"].id)}
    assert total == 2


def test_unresolved_false_lists_the_resolved_ones(storage: VaultStorage) -> None:
    made = _frictions(storage)
    closed, total = storage.list_thoughts(filter_=Filter(prefix="Friction", unresolved=False))
    assert _ids(closed) == {str(made["resolved"].id)}
    assert total == 1


def test_a_friction_whose_resolution_is_deleted_is_unresolved_again(
    storage: VaultStorage,
) -> None:
    made = _frictions(storage)
    storage.delete(made["resolution"].id)
    open_items, _total = storage.list_thoughts(filter_=Filter(prefix="Friction", unresolved=True))
    assert str(made["resolved"].id) in _ids(open_items)


@pytest.mark.parametrize("mode", ["semantic", "keyword", "hybrid"])
def test_search_honours_unresolved(storage: VaultStorage, mode: str) -> None:
    made = _frictions(storage)
    results, _total = storage.search(
        query_embedding=_QUERY,
        query_text="friction resolved related nobody",
        k=10,
        filter_=Filter(prefix="Friction", unresolved=True),
        mode=mode,  # type: ignore[arg-type]
    )
    found = _ids(list(results))
    assert found
    assert found <= {str(made["related"].id), str(made["alone"].id)}


# === supersede keeps the links ===


def test_superseding_a_resolution_keeps_its_friction_resolved(storage: VaultStorage) -> None:
    made = _frictions(storage)
    old = made["resolution"]

    new, _archived = storage.supersede(old.id, new_content="[Resolution] fixed it properly")

    assert _file_links(new.file_path) == [{"to": str(made["resolved"].id), "type": "resolves"}]
    assert outgoing_links(storage.conn, new.id) == [(str(made["resolved"].id), "resolves")]
    assert outgoing_links(storage.conn, old.id) == []
    open_items, _total = storage.list_thoughts(filter_=Filter(prefix="Friction", unresolved=True))
    assert str(made["resolved"].id) not in _ids(open_items)


def test_superseding_a_friction_keeps_its_resolution(storage: VaultStorage) -> None:
    made = _frictions(storage)
    old = made["resolved"]
    coordinator = _StubCoordinator()
    storage.set_sync_coordinator(coordinator)

    new, _archived = storage.supersede(old.id, new_content="[Friction] the cache misses, restated")

    resolution = made["resolution"]
    assert _file_links(resolution.file_path) == [{"to": str(new.id), "type": "resolves"}]
    assert outgoing_links(storage.conn, resolution.id) == [(str(new.id), "resolves")]
    assert incoming_links(storage.conn, old.id) == []
    assert storage.links_for(new.id) == ([], [(str(resolution.id), "resolves")])
    open_items, _total = storage.list_thoughts(filter_=Filter(prefix="Friction", unresolved=True))
    assert str(new.id) not in _ids(open_items)
    assert resolution.file_path in coordinator.paths


def test_supersede_drops_a_link_that_would_point_the_replacement_at_itself(
    storage: VaultStorage,
) -> None:
    old = _capture(storage, "[Decision] old")
    other = _capture(storage, "[Lesson] other")
    loaded = _parsed(old.file_path)
    write_thought(
        loaded,
        base_dir=storage.thoughts_dir,
        extra_fields={
            "links": [
                {"to": str(old.id), "type": "relates_to"},  # a hand-edited self-link
                {"to": str(other.id), "type": "relates_to"},
            ]
        },
    )
    storage.add_link(other.id, old.id, "derived_from")

    new, _archived = storage.supersede(old.id, new_content="[Decision] new")

    assert _file_links(new.file_path) == [{"to": str(other.id), "type": "relates_to"}]
    assert outgoing_links(storage.conn, new.id) == [(str(other.id), "relates_to")]
    assert outgoing_links(storage.conn, other.id) == [(str(new.id), "derived_from")]


def test_supersede_adds_requested_links_to_the_carried_ones(storage: VaultStorage) -> None:
    old = _capture(storage, "[Decision] old")
    carried = _capture(storage, "[Lesson] carried")
    requested = _capture(storage, "[Lesson] requested")
    storage.add_link(old.id, carried.id, "relates_to")

    new, _archived = storage.supersede(
        old.id,
        new_content="[Decision] new",
        links=[
            ThoughtLink(to=requested.id, type="derived_from"),
            ThoughtLink(to=carried.id, type="relates_to"),
        ],
    )

    assert sorted(outgoing_links(storage.conn, new.id)) == sorted(
        [(str(carried.id), "relates_to"), (str(requested.id), "derived_from")]
    )


def test_supersede_refuses_a_requested_link_to_an_unknown_thought(storage: VaultStorage) -> None:
    old = _capture(storage, "[Decision] old")
    files_before = sorted(storage.thoughts_dir.rglob("*.md"))
    with pytest.raises(ThoughtNotFoundError):
        storage.supersede(
            old.id, new_content="[Decision] new", links=[ThoughtLink(to=uuid4(), type="relates_to")]
        )
    assert sorted(storage.thoughts_dir.rglob("*.md")) == files_before
    assert storage.get_by_id(old.id) is not None


def test_repoint_drops_the_replacements_own_link_to_the_thought_it_replaces(
    storage: VaultStorage,
) -> None:
    kept = _capture(storage, "[Lesson] kept")
    replaced = _capture(storage, "[Lesson] replaced")
    other = _capture(storage, "[Lesson] other")
    storage.add_link(kept.id, replaced.id, "derived_from")
    storage.add_link(kept.id, other.id, "relates_to")

    outcome = storage.repoint_links(replaced.id, kept.id)

    assert outcome.rewritten == [kept.file_path]
    assert outcome.skipped == []
    assert _file_links(kept.file_path) == [{"to": str(other.id), "type": "relates_to"}]
    assert outgoing_links(storage.conn, kept.id) == [(str(other.id), "relates_to")]


def test_supersede_reports_a_linking_file_it_could_not_repoint(
    storage: VaultStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _frictions(storage)
    old, resolution = made["resolved"], made["resolution"]
    from engram.storage import markdown

    real_write = markdown.write_thought

    def refuse_the_resolution(thought: Thought, **kwargs: Any) -> Path:
        if thought.id == resolution.id:
            raise OSError("disk full")
        return real_write(thought, **kwargs)

    monkeypatch.setattr("engram.storage.facade.write_thought", refuse_the_resolution)
    skipped: list[str] = []

    new, _archived = storage.supersede(
        old.id, new_content="[Friction] restated", on_repoint_failure=skipped.append
    )

    assert skipped == [str(resolution.id)]
    assert storage.get_by_id(new.id) is not None
    assert _file_links(resolution.file_path) == [{"to": str(old.id), "type": "resolves"}]


def test_add_links_records_several_links_in_one_rewrite(
    storage: VaultStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _capture(storage, "[Lesson] source")
    targets = [_capture(storage, f"[Lesson] target {number}") for number in range(3)]
    coordinator = _StubCoordinator()
    storage.set_sync_coordinator(coordinator)
    from engram.storage import markdown

    real_write = markdown.write_thought
    writes: list[Path] = []

    def counting_write(thought: Thought, **kwargs: Any) -> Path:
        writes.append(thought.file_path)
        return real_write(thought, **kwargs)

    monkeypatch.setattr("engram.storage.facade.write_thought", counting_write)
    links = [ThoughtLink(to=target.id, type="relates_to") for target in targets]

    added = storage.add_links(source.id, [*links, links[0]])

    assert added == links
    assert writes == [source.file_path]
    assert coordinator.paths == [source.file_path]
    assert len(outgoing_links(storage.conn, source.id)) == 3
    assert storage.add_links(source.id, links) == []
    assert writes == [source.file_path]


# === hybrid search adds the thoughts one link away ===


def _linked_corpus(storage: VaultStorage) -> dict[str, Thought]:
    """A seed both legs find, thirty distractors the vector leg prefers, and far thoughts
    neither leg finds: the vector leg's thirty candidates end before them and they share no
    word with the query."""
    seed = _capture(storage, "[Friction] quokkaweb timeout spikes", _QUERY)
    for number in range(_DISTRACTORS):
        _capture(storage, f"[Note] background remark {number}", _NEAR)
    fixed = _capture(storage, "[Resolution] raised the client deadline", _FAR)
    return {"seed": seed, "fixed": fixed}


def _hybrid(
    storage: VaultStorage, *, k: int = 4, filter_: Filter | None = None, expand: bool = True
) -> list[Any]:
    results, _total = storage.search(
        query_embedding=_QUERY,
        query_text="quokkaweb timeout",
        k=k,
        filter_=filter_,
        mode="hybrid",
        expand_links=expand,
    )
    return list(results)


def test_expansion_adds_a_linked_thought_neither_leg_found(storage: VaultStorage) -> None:
    corpus = _linked_corpus(storage)
    storage.add_link(corpus["fixed"].id, corpus["seed"].id, "resolves")
    plain = _hybrid(storage, expand=False)
    assert str(corpus["fixed"].id) not in _ids(plain)

    expanded = _hybrid(storage)

    assert len(expanded) == 4
    assert str(expanded[0].id) == str(corpus["seed"].id)
    neighbour = next(row for row in expanded if row.id == corpus["fixed"].id)
    assert neighbour.matched_by == ["link"]
    assert neighbour.score == pytest.approx(expanded[0].score / 2)
    assert neighbour.similarity == pytest.approx(0.0, abs=1e-6)
    assert expanded.index(neighbour) == 1  # half the seed's score beats a one-leg distractor


def test_expansion_follows_links_in_both_directions(storage: VaultStorage) -> None:
    corpus = _linked_corpus(storage)
    storage.add_link(corpus["seed"].id, corpus["fixed"].id, "relates_to")
    assert corpus["fixed"].id in {row.id for row in _hybrid(storage)}


def test_expansion_adds_at_most_half_of_k(storage: VaultStorage) -> None:
    corpus = _linked_corpus(storage)
    far = [
        _capture(storage, f"[Lesson] unrelated far thought {number}", _FAR) for number in range(3)
    ]
    for thought in far:
        storage.add_link(thought.id, corpus["seed"].id, "relates_to")

    expanded = _hybrid(storage, k=4)

    assert len(expanded) == 4
    assert sum(1 for row in expanded if row.matched_by == ["link"]) == 2


def test_expansion_never_adds_a_thought_the_prefix_filter_excludes(storage: VaultStorage) -> None:
    corpus = _linked_corpus(storage)
    storage.add_link(corpus["fixed"].id, corpus["seed"].id, "resolves")
    results = _hybrid(storage, filter_=Filter(prefix=["Friction", "Note"]))
    assert str(corpus["fixed"].id) not in _ids(results)


def test_expansion_never_adds_a_thought_waiting_for_its_embedding(storage: VaultStorage) -> None:
    corpus = _linked_corpus(storage)
    pending = storage.capture(content="[Resolution] written without a vector")
    storage.add_link(pending.id, corpus["seed"].id, "resolves")
    assert str(pending.id) not in _ids(_hybrid(storage))


@pytest.mark.parametrize(
    ("portability", "allowed", "added"),
    [
        ("block", ["portable", "sensitive"], False),
        ("sensitive", ["portable"], False),
        ("sensitive", ["portable", "sensitive"], True),
    ],
)
def test_expansion_keeps_the_portability_filter(
    storage: VaultStorage, portability: str, allowed: list[str], added: bool
) -> None:
    corpus = _linked_corpus(storage)
    hidden = _capture(storage, "[Resolution] private neighbour", _FAR, portability=portability)
    storage.add_link(hidden.id, corpus["seed"].id, "resolves")
    results = _hybrid(storage, filter_=Filter(portability=allowed))  # type: ignore[arg-type]
    assert (str(hidden.id) in _ids(results)) is added


def test_a_cross_vault_search_never_adds_a_block_neighbour(tmp_path: Path) -> None:
    primary = _open(tmp_path, "primary")
    second = _open(tmp_path, "second")
    try:
        corpus = _linked_corpus(primary)
        blocked = _capture(primary, "[Resolution] blocked neighbour", _FAR, portability="block")
        primary.add_link(blocked.id, corpus["seed"].id, "resolves")
        primary.add_link(corpus["fixed"].id, corpus["seed"].id, "resolves")
        _capture(second, "[Note] the other vault", _NEAR)
        registry = VaultRegistry()
        registry.mount(name="primary", storage=primary, role="primary")
        registry.mount(name="second", storage=second, role="read-only")

        # The primary's own rows, before the merge strips block rows a second time: the
        # push-down alone must keep the block neighbour out.
        primary_rows, _total = _query_one_vault(
            name="primary",
            storage=primary,
            query_embedding=_QUERY,
            k=4,
            base_filter=None,
            include_sensitive=False,
            query_text="quokkaweb timeout",
            mode="hybrid",
            recency_half_life_days=None,
            expand_links=True,
        )
        result = aggregate_search(
            registry=registry,
            query_embedding=_QUERY,
            k=4,
            query_text="quokkaweb timeout",
            mode="hybrid",
            expand_links=True,
        )
    finally:
        primary.close()
        second.close()
    own = {str(row.id) for row in primary_rows}
    assert str(corpus["fixed"].id) in own  # expansion ran in the primary's own search
    assert str(blocked.id) not in own
    assert len(primary_rows) == 4
    returned = {row.id for row in result.rows}
    assert str(corpus["fixed"].id) in returned
    assert str(blocked.id) not in returned


def test_links_never_cross_vaults_in_a_cross_vault_search(tmp_path: Path) -> None:
    """Each vault expands its own results through its own links: a link row whose target
    is a thought of another vault adds nothing, even though that thought exists there."""
    primary = _open(tmp_path, "primary")
    second = _open(tmp_path, "second")
    try:
        corpus = _linked_corpus(primary)
        primary.add_link(corpus["fixed"].id, corpus["seed"].id, "resolves")
        twin_id = uuid4()
        # A hand-edited link to an id this vault does not hold, already reindexed.
        primary.conn.execute(
            "INSERT INTO thought_links(from_id, to_id, link_type) VALUES (?, ?, 'relates_to')",
            (str(corpus["seed"].id), str(twin_id)),
        )
        for number in range(_DISTRACTORS):
            _capture(second, f"[Note] other vault remark {number}", _NEAR)
        _capture(second, "[Lesson] far thought in the other vault", _FAR, thought_id=twin_id)
        registry = VaultRegistry()
        registry.mount(name="primary", storage=primary, role="primary")
        registry.mount(name="second", storage=second, role="read-only")

        result = aggregate_search(
            registry=registry,
            query_embedding=_QUERY,
            k=4,
            query_text="quokkaweb timeout",
            mode="hybrid",
            expand_links=True,
        )
    finally:
        primary.close()
        second.close()
    returned = {row.id for row in result.rows}
    assert str(corpus["fixed"].id) in returned
    assert str(twin_id) not in returned


@pytest.mark.parametrize("mode", ["semantic", "keyword"])
def test_expansion_is_refused_outside_hybrid(storage: VaultStorage, mode: str) -> None:
    with pytest.raises(ValueError, match="expand_links"):
        storage.search(
            query_embedding=_QUERY,
            query_text="quokkaweb timeout",
            k=4,
            mode=mode,  # type: ignore[arg-type]
            expand_links=True,
        )


def test_auto_expands_only_when_it_routes_to_hybrid(storage: VaultStorage) -> None:
    corpus = _linked_corpus(storage)
    storage.add_link(corpus["fixed"].id, corpus["seed"].id, "resolves")

    def auto(query_text: str) -> set[str]:
        results, _total = storage.search(
            query_embedding=_QUERY, query_text=query_text, k=4, mode="auto", expand_links=True
        )
        return _ids(list(results))

    assert str(corpus["fixed"].id) in auto("quokkaweb OPS-7 timeout")  # routes to hybrid
    assert str(corpus["fixed"].id) not in auto("quokkaweb timeout")  # routes to semantic


# === the fusion step itself ===


def test_merge_link_neighbours_scores_and_caps_the_neighbours() -> None:
    top = [
        ("a", 0.04, ["keyword", "semantic"]),
        ("b", 0.02, ["semantic"]),
        ("c", 0.01, ["semantic"]),
    ]
    neighbours = [("a", "b"), ("a", "x"), ("b", "y"), ("a", "x"), ("c", "z")]

    merged = merge_link_neighbours(top, neighbours, k=4)

    # k // 2 = 2 neighbours: "b" is already present and the repeat of "x" counts once.
    assert merged == [
        ("a", 0.04, ["keyword", "semantic"]),
        ("b", 0.02, ["semantic"]),
        ("x", 0.02, ["link"]),
        ("c", 0.01, ["semantic"]),
    ]


def test_merge_link_neighbours_adds_nothing_when_half_of_k_is_zero() -> None:
    top = [("a", 0.04, ["semantic"])]
    assert merge_link_neighbours(top, [("a", "x")], k=1) == top


def test_merge_link_neighbours_cuts_back_to_k() -> None:
    top = [("a", 0.04, ["semantic"]), ("b", 0.001, ["semantic"])]
    merged = merge_link_neighbours(top, [("a", "x")], k=2)
    assert merged == [("a", 0.04, ["semantic"]), ("x", 0.02, ["link"])]


def test_merge_link_neighbours_keeps_a_lower_ranked_neighbours_own_score_and_legs() -> None:
    """A neighbour the fused ranking already placed below the top ``k`` keeps what it earned.

    Its score is the larger of its own fused score and half its seed's, and ``matched_by``
    keeps the legs that found it, with ``link`` added.
    """
    top = [("a", 0.04, ["keyword", "semantic"]), ("b", 0.012, ["semantic"])]
    below = [("x", 0.011, ["keyword"]), ("y", 0.010, ["semantic"])]

    merged = merge_link_neighbours(top, [("b", "x"), ("a", "y")], k=4, ranked_below=below)

    assert merged == [
        ("a", 0.04, ["keyword", "semantic"]),
        ("y", 0.02, ["semantic", "link"]),  # half of a's score beats its own
        ("b", 0.012, ["semantic"]),
        ("x", 0.011, ["keyword", "link"]),  # its own score beats half of b's
    ]


def test_expansion_keeps_the_legs_and_score_of_a_neighbour_ranked_below_k(
    storage: VaultStorage,
) -> None:
    corpus = _linked_corpus(storage)
    # k=10 asks each leg for the same 30 candidates as k=4, so the fused order is the same.
    ranked = _hybrid(storage, k=10, expand=False)
    lower = ranked[8]
    assert lower.matched_by == ["semantic"]
    storage.add_link(lower.id, corpus["seed"].id, "relates_to")

    expanded = _hybrid(storage, k=4)

    neighbour = next(row for row in expanded if row.id == lower.id)
    assert neighbour.matched_by == ["semantic", "link"]
    assert neighbour.score == pytest.approx(max(lower.score, expanded[0].score / 2))


def test_links_for_an_id_without_links_is_two_empty_lists(storage: VaultStorage) -> None:
    assert storage.links_for(UUID(int=7)) == ([], [])
