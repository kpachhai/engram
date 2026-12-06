"""Tests for the knowledge-graph memory file importer."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from engram.importers.memory_graph import (
    SOURCE,
    TAG,
    Entity,
    Relation,
    import_memory_graph,
    parse_memory_graph,
    read_memory_graph,
    render_entity,
)
from engram.storage.facade import CAPTURE_LIMIT_BYTES, VaultStorage
from engram.storage.markdown import read_thought_file

_DIM = 384


class _StubEmbedder:
    @property
    def model_name(self) -> str:
        return "stub"

    @property
    def dimension(self) -> int:
        return _DIM

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * _DIM
        vector[len(text) % _DIM] = 1.0
        return vector

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


class _FailingEmbedder(_StubEmbedder):
    def __init__(self) -> None:
        self.calls = 0

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        raise RuntimeError("model files are not cached")


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[VaultStorage]:
    vault = VaultStorage(
        thoughts_dir=tmp_path / "thoughts",
        index_db_path=tmp_path / ".indexes" / "engram.db",
        embedding_dim=_DIM,
    )
    yield vault
    vault.close()


def _entity(name: str, entity_type: str = "person", *observations: str) -> str:
    return json.dumps(
        {
            "type": "entity",
            "name": name,
            "entityType": entity_type,
            "observations": list(observations),
        }
    )


def _relation(source: str, target: str, relation_type: str) -> str:
    return json.dumps(
        {"type": "relation", "from": source, "to": target, "relationType": relation_type}
    )


_GRAPH = [
    _entity("Ada", "person", "Prefers tea", "Works on the analytical engine"),
    _entity("Engine", "project", "Mechanical computer"),
    _relation("Ada", "Engine", "works_on"),
]


def _thoughts(storage: VaultStorage) -> dict[str, Any]:
    rows = storage.conn.execute(
        "SELECT legacy_id, id FROM thoughts WHERE source = ?", (SOURCE,)
    ).fetchall()
    return {row[0]: storage.get_by_id(row[1]) for row in rows}


# === parsing ===


def test_parse_reads_entities_and_relations() -> None:
    graph = parse_memory_graph(_GRAPH)

    assert list(graph.entities) == ["Ada", "Engine"]
    assert graph.entities["Ada"] == Entity(
        name="Ada",
        entity_type="person",
        observations=("Prefers tea", "Works on the analytical engine"),
    )
    assert graph.relations == [Relation("Ada", "Engine", "works_on")]
    assert graph.malformed_lines == []


def test_parse_skips_bad_lines_and_counts_them() -> None:
    lines = [
        "",
        "not json",
        "[1, 2]",
        json.dumps({"type": "entity", "entityType": "person"}),
        json.dumps({"type": "entity", "name": "X", "observations": "not a list"}),
        json.dumps({"type": "relation", "from": "A", "to": "B"}),
        json.dumps({"type": "something-else", "name": "Z"}),
        "   ",
        _entity("Kept"),
    ]

    graph = parse_memory_graph(lines)

    assert list(graph.entities) == ["Kept"]
    assert graph.malformed_lines == [2, 3, 4, 5, 6]
    assert graph.ignored_lines == 1


def test_parse_merges_repeated_entities_and_drops_repeated_relations() -> None:
    lines = [
        _entity("Ada", "", "Prefers tea"),
        _entity("Ada", "person", "Prefers tea", "Writes notes"),
        _relation("Ada", "Ada", "knows"),
        _relation("Ada", "Ada", "knows"),
    ]

    graph = parse_memory_graph(lines)

    assert graph.entities["Ada"] == Entity("Ada", "person", ("Prefers tea", "Writes notes"))
    assert graph.merged_entities == 1
    assert graph.relations == [Relation("Ada", "Ada", "knows")]


def test_an_entity_without_observations_or_type_is_still_an_entity() -> None:
    graph = parse_memory_graph([json.dumps({"type": "entity", "name": "Bare"})])

    assert graph.entities["Bare"] == Entity("Bare", "", ())


def test_read_memory_graph_reads_a_file(tmp_path: Path) -> None:
    path = tmp_path / "memory.jsonl"
    path.write_text("\n".join(_GRAPH) + "\n", encoding="utf-8")

    assert list(read_memory_graph(path).entities) == ["Ada", "Engine"]


def test_render_keeps_observations_and_relation_names() -> None:
    entity = Entity("Ada", "person", ("Prefers tea", "Line one\nline two"))

    body = render_entity(entity, [Relation("Ada", "Engine", "works_on")])

    assert body == (
        "[Note] Ada (person)\n\n"
        "- Prefers tea\n- Line one\n  line two\n\n"
        "Relations:\n- works_on: Engine\n"
    )


# === importing ===


def test_import_writes_a_thought_per_entity_and_a_link_per_relation(
    storage: VaultStorage,
) -> None:
    report = import_memory_graph(
        parse_memory_graph(_GRAPH), storage, file_name="memory.jsonl", embedder=_StubEmbedder()
    )

    assert (report.captured, report.updated, report.unchanged) == (2, 0, 0)
    assert (report.links_added, report.links_present) == (1, 0)
    assert report.pending_embeddings == 0
    thoughts = _thoughts(storage)
    ada, engine = thoughts["Ada"], thoughts["Engine"]
    assert ada.prefix == "Note"
    assert ada.portability == "sensitive"
    assert ada.tags == [TAG, "person"]
    assert "works_on: Engine" in ada.content
    assert [s.ref for s in ada.sources] == ["memory.jsonl"]
    assert ada.sources[0].kind == "file"
    assert ada.entities == ["Ada"]
    assert engine.entities == ["Engine"]
    links = storage.recorded_links(ada.id)
    assert [(link.to, link.type) for link in links] == [(engine.id, "relates_to")]
    assert storage.recorded_links(engine.id) == []


def test_a_second_run_over_the_same_file_changes_nothing(storage: VaultStorage) -> None:
    graph = parse_memory_graph(_GRAPH)
    import_memory_graph(graph, storage, file_name="memory.jsonl", embedder=_StubEmbedder())
    files = {p: p.read_bytes() for p in storage.thoughts_dir.rglob("*.md")}

    report = import_memory_graph(graph, storage, file_name="memory.jsonl")

    assert (report.captured, report.updated, report.unchanged) == (0, 0, 2)
    assert (report.links_added, report.links_present) == (0, 1)
    assert {p: p.read_bytes() for p in storage.thoughts_dir.rglob("*.md")} == files


def test_a_changed_entity_is_rewritten_in_place(storage: VaultStorage) -> None:
    import_memory_graph(parse_memory_graph(_GRAPH), storage, file_name="memory.jsonl")
    before = _thoughts(storage)["Ada"]

    newer = [_entity("Ada", "person", "Prefers coffee now"), *_GRAPH[1:]]
    report = import_memory_graph(parse_memory_graph(newer), storage, file_name="memory.jsonl")

    assert (report.captured, report.updated, report.unchanged) == (0, 1, 1)
    after = _thoughts(storage)["Ada"]
    assert after.id == before.id
    assert "Prefers coffee now" in after.content
    assert "Prefers tea" not in after.content
    assert after.entities == ["Ada"]
    assert [link.to for link in storage.recorded_links(after.id)] == [
        _thoughts(storage)["Engine"].id
    ]


def test_a_rewrite_names_the_entity_on_a_thought_imported_without_it(
    storage: VaultStorage,
) -> None:
    """A thought an earlier release imported carries no entities; its next rewrite adds one."""
    import_memory_graph(parse_memory_graph(_GRAPH), storage, file_name="memory.jsonl")
    ada = _thoughts(storage)["Ada"]
    storage.set_entities(ada, [])
    assert _thoughts(storage)["Ada"].entities == []

    newer = [_entity("Ada", "person", "Prefers coffee now"), *_GRAPH[1:]]
    import_memory_graph(parse_memory_graph(newer), storage, file_name="memory.jsonl")

    assert _thoughts(storage)["Ada"].entities == ["Ada"]


def test_a_relation_to_an_entity_from_an_earlier_import_is_linked(
    storage: VaultStorage,
) -> None:
    import_memory_graph(parse_memory_graph(_GRAPH), storage, file_name="memory.jsonl")

    later = [_entity("Bob", "person"), _relation("Bob", "Ada", "knows")]
    report = import_memory_graph(parse_memory_graph(later), storage, file_name="later.jsonl")

    assert report.links_added == 1
    thoughts = _thoughts(storage)
    assert [link.to for link in storage.recorded_links(thoughts["Bob"].id)] == [thoughts["Ada"].id]


def test_a_relation_with_an_unknown_or_repeated_end_stays_text_only(
    storage: VaultStorage,
) -> None:
    lines = [
        _entity("Ada"),
        _relation("Ada", "Nobody", "knows"),
        _relation("Ada", "Ada", "is"),
    ]

    report = import_memory_graph(parse_memory_graph(lines), storage, file_name="m.jsonl")

    assert report.links_added == 0
    assert report.relations_unlinked == [
        Relation("Ada", "Nobody", "knows"),
        Relation("Ada", "Ada", "is"),
    ]
    ada = _thoughts(storage)["Ada"]
    assert "knows: Nobody" in ada.content
    assert storage.recorded_links(ada.id) == []


def test_two_relations_between_one_pair_make_one_link(storage: VaultStorage) -> None:
    lines = [*_GRAPH, _relation("Ada", "Engine", "designed")]

    report = import_memory_graph(parse_memory_graph(lines), storage, file_name="m.jsonl")

    assert report.links_added == 1
    ada = _thoughts(storage)["Ada"]
    assert "works_on: Engine" in ada.content
    assert "designed: Engine" in ada.content


def test_dry_run_writes_nothing_and_counts_what_it_would(storage: VaultStorage) -> None:
    report = import_memory_graph(
        parse_memory_graph(_GRAPH), storage, file_name="m.jsonl", dry_run=True
    )

    assert report.dry_run is True
    assert (report.captured, report.links_added) == (2, 1)
    assert _thoughts(storage) == {}
    assert list(storage.thoughts_dir.rglob("*.md")) == []


def test_dry_run_after_an_import_reports_it_unchanged(storage: VaultStorage) -> None:
    import_memory_graph(parse_memory_graph(_GRAPH), storage, file_name="m.jsonl")

    report = import_memory_graph(
        parse_memory_graph(_GRAPH), storage, file_name="m.jsonl", dry_run=True
    )

    assert (report.captured, report.unchanged) == (0, 2)
    assert (report.links_added, report.links_present) == (0, 1)


def test_portability_applies_to_new_thoughts_only(storage: VaultStorage) -> None:
    import_memory_graph(
        parse_memory_graph(_GRAPH[:1]), storage, file_name="m.jsonl", portability="block"
    )

    import_memory_graph(
        parse_memory_graph(_GRAPH), storage, file_name="m.jsonl", portability="portable"
    )

    thoughts = _thoughts(storage)
    assert thoughts["Ada"].portability == "block"
    assert thoughts["Engine"].portability == "portable"


def test_an_embedder_that_fails_leaves_thoughts_pending_and_is_not_retried(
    storage: VaultStorage,
) -> None:
    embedder = _FailingEmbedder()

    report = import_memory_graph(
        parse_memory_graph(_GRAPH), storage, file_name="m.jsonl", embedder=embedder
    )

    assert report.captured == 2
    assert report.pending_embeddings == 2
    assert embedder.calls == 1
    pending = storage.conn.execute(
        "SELECT COUNT(*) FROM thoughts WHERE embedding_status = 'pending'"
    ).fetchone()[0]
    assert pending == 2


def test_an_entity_over_the_size_limit_is_left_out(storage: VaultStorage) -> None:
    huge = "x" * (CAPTURE_LIMIT_BYTES + 1)
    lines = [_entity("Big", "thing", huge), *_GRAPH, _relation("Ada", "Big", "owns")]

    report = import_memory_graph(parse_memory_graph(lines), storage, file_name="m.jsonl")

    assert report.oversized == ["Big"]
    assert report.captured == 2
    assert Relation("Ada", "Big", "owns") in report.relations_unlinked


def test_the_source_records_the_file_name_not_its_path(
    storage: VaultStorage, tmp_path: Path
) -> None:
    import_memory_graph(parse_memory_graph(_GRAPH), storage, file_name="memory.jsonl")

    for path in storage.thoughts_dir.rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        assert str(tmp_path) not in text
        read = read_thought_file(path)
        assert read is not None
        assert read.thought is not None
        assert read.thought.legacy_id in {"Ada", "Engine"}
