"""Searching collections: keyword hits with their location, contexts and tier, never a write."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from engram.collections import contexts_for, index_collection, search_collections
from engram.config.models import CollectionConfig
from engram.errors import CollectionError


def _make(tmp_path: Path, name: str, files: dict[str, str], **fields: object) -> CollectionConfig:
    root = tmp_path / name
    for relative, text in files.items():
        (root / relative).parent.mkdir(parents=True, exist_ok=True)
        (root / relative).write_text(text)
    return CollectionConfig.model_validate(
        {"name": name, "path": root, "index_path": tmp_path / "cache" / f"{name}.db", **fields}
    )


@pytest.fixture
def docs(tmp_path: Path) -> CollectionConfig:
    config = _make(
        tmp_path,
        "docs",
        {
            "README.md": "# Overview\n\nThe gizmo talks to the widget.\n",
            "work/acme/plan.md": "# Gizmo rollout\n\nShip the gizmo to Acme.\n",
            "workshop/notes.txt": "nothing about it here\n",
        },
        contexts={"": "project docs", "work": "client work", "work/acme": "Acme notes"},
    )
    index_collection(config, vault_paths=[])
    return config


def test_hits_carry_location_heading_and_contexts(docs: CollectionConfig) -> None:
    output = search_collections([docs], "gizmo")

    assert [hit.path for hit in output.results] == ["work/acme/plan.md", "README.md"]
    top = output.results[0]
    assert top.heading == "Gizmo rollout"
    assert (top.line_start, top.line_end) == (1, 3)
    assert top.text == "# Gizmo rollout\n\nShip the gizmo to Acme."
    assert top.contexts == ["project docs", "client work", "Acme notes"]
    assert top.collection == "docs"
    assert top.portability == "sensitive"
    assert top.withheld is False
    assert top.score > output.results[1].score
    assert output.collections[0].files == 3
    assert output.collections[0].problem is None
    assert output.collections[0].indexed_at is not None


def test_contexts_match_whole_components(docs: CollectionConfig) -> None:
    assert contexts_for(docs, "workshop/notes.txt") == ["project docs"]
    assert contexts_for(docs, "work/acme/x.md") == ["project docs", "client work", "Acme notes"]


def test_query_syntax_is_quoted(docs: CollectionConfig) -> None:
    output = search_collections([docs], 'gizmo" OR text:* NEAR(')

    assert {hit.path for hit in output.results} == {"work/acme/plan.md", "README.md"}


def test_a_stopword_query_finds_nothing(docs: CollectionConfig) -> None:
    output = search_collections([docs], "the and of")

    assert output.results == []
    assert output.collections[0].problem is None


def test_k_limits_the_hits(docs: CollectionConfig) -> None:
    assert len(search_collections([docs], "gizmo", k=1).results) == 1
    with pytest.raises(CollectionError, match="between 1 and"):
        search_collections([docs], "gizmo", k=0)


def test_withheld_tiers_keep_the_location_and_lose_the_text(tmp_path: Path) -> None:
    config = _make(
        tmp_path,
        "private",
        {"pay.md": "# Payroll\n\nsalary bands here\n"},
        portability="block",
        contexts={"": "HR files"},
    )
    index_collection(config, vault_paths=[])

    output = search_collections([config], "salary", withhold_bodies_for=["block"])

    hit = output.results[0]
    assert hit.withheld is True
    assert hit.text == "[withheld: portability=block]"
    assert hit.heading is None
    assert (hit.path, hit.line_start, hit.line_end) == ("pay.md", 1, 3)
    assert "salary" not in hit.model_dump_json()
    assert "Payroll" not in hit.model_dump_json()


def test_withholding_sensitive_covers_block_too(tmp_path: Path) -> None:
    config = _make(tmp_path, "p", {"a.md": "secret plan\n"}, portability="block")
    index_collection(config, vault_paths=[])

    assert (
        search_collections([config], "plan", withhold_bodies_for=["sensitive"]).results[0].withheld
    )


def test_an_unlisted_tier_is_returned_whole(tmp_path: Path) -> None:
    config = _make(tmp_path, "p", {"a.md": "secret plan\n"}, portability="portable")
    index_collection(config, vault_paths=[])

    hit = search_collections([config], "plan", withhold_bodies_for=["block"]).results[0]
    assert (hit.withheld, hit.text) == (False, "secret plan")


def test_several_collections_interleave_by_rank(tmp_path: Path) -> None:
    first = _make(tmp_path, "one", {f"{i}.md": "apple " * (5 - i) for i in range(3)})
    second = _make(tmp_path, "two", {f"{i}.md": "apple " * (5 - i) for i in range(2)})
    for config in (first, second):
        index_collection(config, vault_paths=[])

    output = search_collections([first, second], "apple")

    assert [(h.collection, h.path) for h in output.results] == [
        ("one", "0.md"),
        ("two", "0.md"),
        ("one", "1.md"),
        ("two", "1.md"),
        ("one", "2.md"),
    ]
    assert [s.name for s in output.collections] == ["one", "two"]


def test_names_select_and_unknown_names_are_refused(tmp_path: Path) -> None:
    first = _make(tmp_path, "one", {"a.md": "apple\n"})
    second = _make(tmp_path, "two", {"a.md": "apple\n"})
    for config in (first, second):
        index_collection(config, vault_paths=[])

    output = search_collections([first, second], "apple", names=["two", "two"])
    assert {h.collection for h in output.results} == {"two"}
    assert [s.name for s in output.collections] == ["two"]

    with pytest.raises(CollectionError, match=r"unknown collection.*nope.*known: one, two"):
        search_collections([first, second], "apple", names=["nope"])


def test_an_unindexed_collection_says_so_and_the_others_answer(tmp_path: Path) -> None:
    indexed = _make(tmp_path, "one", {"a.md": "apple\n"})
    index_collection(indexed, vault_paths=[])
    fresh = _make(tmp_path, "two", {"a.md": "apple\n"})

    output = search_collections([indexed, fresh], "apple")

    assert [h.collection for h in output.results] == ["one"]
    problem = output.collections[1].problem
    assert problem is not None
    assert "engram collections index two" in problem
    assert not (tmp_path / "cache" / "two.db").exists()


def test_an_index_for_another_folder_is_not_searched(tmp_path: Path) -> None:
    config = _make(tmp_path, "one", {"a.md": "apple\n"})
    index_collection(config, vault_paths=[])
    elsewhere = _make(tmp_path, "other", {"a.md": "pear\n"})
    moved = config.model_copy(update={"path": elsewhere.path})

    output = search_collections([moved], "apple")

    assert output.results == []
    assert "different folder" in (output.collections[0].problem or "")


def test_an_index_from_another_version_is_not_searched(tmp_path: Path) -> None:
    config = _make(tmp_path, "one", {"a.md": "apple\n"})
    report = index_collection(config, vault_paths=[])
    conn = sqlite3.connect(report.index_path)
    conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()

    output = search_collections([config], "apple")

    assert output.results == []
    assert "another engram version" in (output.collections[0].problem or "")


def test_a_corrupt_index_is_reported_not_raised(tmp_path: Path) -> None:
    config = _make(tmp_path, "one", {"a.md": "apple\n"})
    index = tmp_path / "cache" / "one.db"
    index.parent.mkdir(parents=True)
    index.write_bytes(b"not a database at all" * 100)

    output = search_collections([config], "apple")

    assert output.results == []
    assert "could not be read" in (output.collections[0].problem or "")


def test_searching_writes_nothing(docs: CollectionConfig, tmp_path: Path) -> None:
    index = tmp_path / "cache" / "docs.db"
    before = index.read_bytes()
    folder_before = sorted(docs.path.rglob("*"))

    search_collections([docs], "gizmo")

    assert index.read_bytes() == before
    assert sorted(docs.path.rglob("*")) == folder_before


def test_a_collection_overlapping_a_vault_is_not_searched(docs: CollectionConfig) -> None:
    inside = docs.path / "work"

    unguarded = search_collections([docs], "gizmo")
    guarded = search_collections([docs], "gizmo", vault_paths=[inside])

    assert unguarded.results
    assert guarded.results == []
    assert guarded.collections[0].problem is not None
    assert "overlaps a vault" in guarded.collections[0].problem
