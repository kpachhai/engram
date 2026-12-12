"""Entities: the names a thought records as what it is about, kept and found by engram.

The client names them; engram never works them out. They live in the ``entities``
frontmatter, and the ``thoughts.entities`` column mirrors it so ``Filter.entity`` and the
``by_entity`` stats can read the index. Every write path keeps the column in step with the
markdown; reindex and the open-time backfill rebuild it from the file.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Generator, Sequence
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from engram.bundle.exporter import BundleExporter
from engram.bundle.importer import BundleImporter
from engram.consolidate.apply import _carried_entities
from engram.errors import VaultError, VaultReadOnlyError
from engram.models.entities import MAX_ENTITIES
from engram.models.mcp import Filter
from engram.models.thought import Thought, withhold_bodies
from engram.storage.facade import VaultStorage
from engram.storage.markdown import portable_extras, split_frontmatter
from engram.storage.reindex import ReindexMode, reindex_vault
from engram.storage.sqlite_queries import entity_counts, entity_names_of

_DIM = 4
_VEC = [1.0, 0.0, 0.0, 0.0]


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


def _capture(storage: VaultStorage, content: str, **overrides: Any) -> Thought:
    return storage.capture(content=content, embedding=_VEC, **overrides)


def _frontmatter(path: Path) -> dict[str, Any]:
    split = split_frontmatter(path.read_text(encoding="utf-8"))
    assert split is not None
    loaded = YAML(typ="safe").load(split[0])
    assert isinstance(loaded, dict)
    return loaded


def _edit_frontmatter(path: Path, entities: list[str] | None) -> None:
    """Rewrite the file's ``entities`` line the way a hand edit or a pulled change would."""
    text = path.read_text(encoding="utf-8")
    lines = [line for line in text.split("\n") if not line.startswith(("entities:", "- "))]
    if entities:
        block = ["entities:", *(f"- {name}" for name in entities)]
        lines = [lines[0], *block, *lines[1:]]
    path.write_text("\n".join(lines), encoding="utf-8")


def _get(storage: VaultStorage, thought_id: object) -> Thought:
    thought = storage.get_by_id(str(thought_id))
    assert thought is not None
    return thought


def _ids(thoughts: Sequence[Thought]) -> set[str]:
    return {str(thought.id) for thought in thoughts}


# === capture ===


def test_capture_records_entities_in_the_file_and_the_index(storage: VaultStorage) -> None:
    thought = _capture(
        storage, "[Note] Ada met Babbage", entities=["Ada  Lovelace", "Babbage", "ada lovelace"]
    )

    assert thought.entities == ["Ada Lovelace", "Babbage"]
    assert _frontmatter(thought.file_path)["entities"] == ["Ada Lovelace", "Babbage"]
    assert entity_names_of(storage.conn, thought.id) == ["Ada Lovelace", "Babbage"]


def test_a_thought_without_entities_writes_no_field_and_no_column_value(
    storage: VaultStorage,
) -> None:
    thought = _capture(storage, "[Note] nothing named")

    assert "entities" not in _frontmatter(thought.file_path)
    row = storage.conn.execute(
        "SELECT entities FROM thoughts WHERE id = ?", (str(thought.id),)
    ).fetchone()
    assert row[0] is None
    assert _get(storage, thought.id).entities == []


def test_a_carried_entities_field_is_indexed_when_no_entities_are_passed(
    storage: VaultStorage, tmp_path: Path
) -> None:
    """A moved thought arrives with its frontmatter as extras, entities among them."""
    source = _open(tmp_path, "other")
    try:
        original = _capture(source, "[Note] moving Ada", entities=["Ada"])
        extras = portable_extras(original.file_path)
    finally:
        source.close()
    assert extras["entities"] == ["Ada"]

    moved = _capture(storage, "[Note] moving Ada", extra_frontmatter=extras)

    assert moved.entities == ["Ada"]
    assert entity_names_of(storage.conn, moved.id) == ["Ada"]
    assert _frontmatter(moved.file_path)["entities"] == ["Ada"]


# === reading back ===


def test_fetch_list_and_search_show_the_entities_from_the_file(storage: VaultStorage) -> None:
    thought = _capture(storage, "[Note] Ada again", entities=["Ada"])

    assert _get(storage, thought.id).entities == ["Ada"]
    listed, _total = storage.list_thoughts()
    assert [t.entities for t in listed] == [["Ada"]]
    found, _total = storage.search(query_embedding=_VEC, k=5)
    assert [t.entities for t in found] == [["Ada"]]


def test_withholding_a_thoughts_text_drops_its_entities(storage: VaultStorage) -> None:
    thought = _capture(storage, "[Note] a secret about Ada", portability="block", entities=["Ada"])

    [hidden] = withhold_bodies([_get(storage, thought.id)], ["block"])
    [shown] = withhold_bodies([_get(storage, thought.id)], [])

    assert hidden.entities is None
    assert shown.entities == ["Ada"]


# === Filter.entity ===


def test_the_entity_filter_ignores_case_and_spacing(storage: VaultStorage) -> None:
    ada = _capture(storage, "[Note] one", entities=["Ada Lovelace"])
    _capture(storage, "[Note] two", entities=["Babbage"])
    _capture(storage, "[Note] three")

    for spelling in ("ada lovelace", "ADA   LOVELACE", " Ada Lovelace "):
        found, total = storage.list_thoughts(filter_=Filter(entity=spelling))
        assert _ids(found) == {str(ada.id)}
        assert total == 1


def test_the_entity_filter_does_not_match_a_part_of_a_name(storage: VaultStorage) -> None:
    _capture(storage, "[Note] one", entities=["Ada Lovelace"])

    found, total = storage.list_thoughts(filter_=Filter(entity="Ada"))

    assert found == []
    assert total == 0


def test_the_entity_filter_composes_with_the_others(storage: VaultStorage) -> None:
    note = _capture(storage, "[Note] Ada note", entities=["Ada"])
    _capture(storage, "[Decision] Ada decision", entities=["Ada"])

    found, _total = storage.list_thoughts(filter_=Filter(entity="ada", prefix="Note"))

    assert _ids(found) == {str(note.id)}


def test_the_entity_filter_narrows_search(storage: VaultStorage) -> None:
    ada = _capture(storage, "[Note] Ada", entities=["Ada"])
    _capture(storage, "[Note] Babbage", entities=["Babbage"])

    found, _total = storage.search(query_embedding=_VEC, k=5, filter_=Filter(entity="ADA"))

    assert _ids(found) == {str(ada.id)}


# === adding entities later ===


def test_add_entities_merges_into_the_file_and_the_index(storage: VaultStorage) -> None:
    thought = _capture(storage, "[Note] grows", entities=["Ada"])

    kept = storage.add_entities(thought.id, ["ADA", "Engine"])

    assert kept == ["Ada", "Engine"]
    assert _frontmatter(thought.file_path)["entities"] == ["Ada", "Engine"]
    assert entity_names_of(storage.conn, thought.id) == ["Ada", "Engine"]


def test_adding_only_known_entities_rewrites_nothing(storage: VaultStorage) -> None:
    thought = _capture(storage, "[Note] stays", entities=["Ada"])
    before = thought.file_path.read_bytes()

    storage.add_entities(thought.id, ["ada"])

    assert thought.file_path.read_bytes() == before


def test_add_entities_refuses_past_the_cap_and_writes_nothing(storage: VaultStorage) -> None:
    full = [f"name {i}" for i in range(MAX_ENTITIES)]
    thought = _capture(storage, "[Note] full", entities=full)
    before = thought.file_path.read_bytes()

    with pytest.raises(VaultError, match=str(MAX_ENTITIES)):
        storage.add_entities(thought.id, ["one more"])

    assert thought.file_path.read_bytes() == before
    assert entity_names_of(storage.conn, thought.id) == full


def test_add_entities_refuses_on_a_read_only_vault(storage: VaultStorage) -> None:
    thought = _capture(storage, "[Note] locked")
    storage.set_read_only_role(read_only=True)

    with pytest.raises(VaultReadOnlyError):
        storage.add_entities(thought.id, ["Ada"])


def test_setting_no_entities_drops_the_field(storage: VaultStorage) -> None:
    thought = _capture(storage, "[Note] shrinks", entities=["Ada"])

    storage.set_entities(_get(storage, thought.id), [])

    assert "entities" not in _frontmatter(thought.file_path)
    assert entity_names_of(storage.conn, thought.id) == []


# === stats ===


def test_entity_counts_rank_by_count_and_keep_the_earliest_spelling(
    storage: VaultStorage,
) -> None:
    _capture(storage, "[Note] a", entities=["Ada Lovelace", "Engine"])
    _capture(storage, "[Note] b", entities=["ada lovelace"])
    _capture(storage, "[Note] c", entities=["Babbage", "Ada Lovelace"])

    counts = entity_counts(storage.conn)

    assert counts == {"Ada Lovelace": 3, "Babbage": 1, "Engine": 1}
    assert list(counts) == ["Ada Lovelace", "Babbage", "Engine"]


def test_entity_counts_leave_out_the_withheld_tiers(storage: VaultStorage) -> None:
    _capture(storage, "[Note] open", portability="portable", entities=["Ada"])
    _capture(storage, "[Note] closed", portability="block", entities=["Ada", "Secret"])

    assert storage.stats().by_entity == {"Ada": 2, "Secret": 1}
    assert storage.stats(withhold=["block"]).by_entity == {"Ada": 1}


def test_entity_counts_stop_at_the_limit(storage: VaultStorage) -> None:
    _capture(storage, "[Note] many", entities=[f"e{i:02d}" for i in range(5)])

    assert len(entity_counts(storage.conn, limit=3)) == 3


# === keeping the column in step with the markdown ===


def test_an_incremental_reindex_follows_a_hand_edit(storage: VaultStorage) -> None:
    thought = _capture(storage, "[Note] edited", entities=["Ada"])
    _edit_frontmatter(thought.file_path, ["Babbage", "Engine"])

    reindex_vault(storage, mode=ReindexMode.INCREMENTAL)

    assert entity_names_of(storage.conn, thought.id) == ["Babbage", "Engine"]
    found, _ = storage.list_thoughts(filter_=Filter(entity="engine"))
    assert _ids(found) == {str(thought.id)}

    _edit_frontmatter(thought.file_path, None)
    reindex_vault(storage, mode=ReindexMode.INCREMENTAL)
    assert entity_names_of(storage.conn, thought.id) == []


def test_a_full_reindex_rebuilds_the_column(storage: VaultStorage) -> None:
    thought = _capture(storage, "[Note] rebuilt", entities=["Ada"])
    storage.conn.execute("UPDATE thoughts SET entities = NULL")

    reindex_vault(storage, mode=ReindexMode.FULL, embed_fn=lambda _text: _VEC)

    assert entity_names_of(storage.conn, thought.id) == ["Ada"]


def test_a_failed_index_update_leaves_the_file_and_reraises(
    storage: VaultStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    import engram.storage.facade as facade

    thought = _capture(storage, "[Note] half written")

    def _fail(*_args: object, **_kwargs: object) -> bool:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(facade, "_q_set_entities_for", _fail)
    with pytest.raises(sqlite3.OperationalError):
        storage.add_entities(thought.id, ["Ada"])

    assert _frontmatter(thought.file_path)["entities"] == ["Ada"]
    monkeypatch.undo()
    reindex_vault(storage, mode=ReindexMode.INCREMENTAL)
    assert entity_names_of(storage.conn, thought.id) == ["Ada"]


# === carried by supersede, merge and bundles ===


def test_supersede_carries_the_originals_entities(storage: VaultStorage) -> None:
    old = _capture(storage, "[Decision] use tea", entities=["Ada"])

    new, _archived = storage.supersede(old.id, new_content="[Decision] use coffee", embedding=_VEC)

    assert _get(storage, new.id).entities == ["Ada"]
    assert entity_names_of(storage.conn, new.id) == ["Ada"]


def test_a_merge_names_what_its_members_named(storage: VaultStorage) -> None:
    first = _capture(storage, "[Note] one", entities=["Ada", "Engine"])
    second = _capture(storage, "[Note] two", entities=["engine", "Babbage"])
    third = _capture(storage, "[Note] three")

    carried = _carried_entities(storage, [str(first.id), str(second.id), str(third.id)])

    assert carried == ["Ada", "Engine", "Babbage"]


def test_a_merge_keeps_the_first_members_entities_past_the_cap(storage: VaultStorage) -> None:
    first = _capture(storage, "[Note] one", entities=[f"a{i}" for i in range(MAX_ENTITIES)])
    second = _capture(storage, "[Note] two", entities=["late"])

    carried = _carried_entities(storage, [str(first.id), str(second.id)])

    assert len(carried) == MAX_ENTITIES
    assert "late" not in carried


def test_a_bundle_round_trip_keeps_entities(tmp_path: Path) -> None:
    source = _open(tmp_path, "source")
    target = _open(tmp_path, "target")
    try:
        _capture(source, "[Pattern] travels", portability="portable", entities=["Ada"])
        bundle = tmp_path / "bundle.tar.gz"
        BundleExporter(storage=source).export_to(bundle)

        BundleImporter(target=target).import_into(bundle)

        found, total = target.list_thoughts(filter_=Filter(entity="ada"))
        assert total == 1
        assert found[0].entities == ["Ada"]
    finally:
        source.close()
        target.close()
