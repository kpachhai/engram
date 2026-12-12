"""Provenance, and any frontmatter key a later release writes, survives every rewrite path.

A file this release writes must stay readable, and keep what it holds, under every future
release (pinned invariant 7); the same promise runs the other way for keys this release does
not know. Each test writes a thought carrying provenance plus a key no release knows, sends
it down one path that rewrites or relocates the file, and reads what comes out.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from engram.bundle.exporter import BundleExporter
from engram.bundle.importer import BundleImporter
from engram.cli.move_thought import move_thought_cmd
from engram.models.provenance import RecordedSource
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage
from engram.storage.markdown import read_thought_file
from engram.storage.sqlite import set_setting
from engram.storage.sqlite_queries import outgoing_links

_DIM = 4
_UNKNOWN = {"later_release_key": {"nested": ["a", "b"]}}
_PROVENANCE = {
    "sources": [
        {
            "ref": "https://example.org/spec",
            "kind": "url",
            "checked_at": "2026-11-01T00:00:00Z",
            "quote": "the spec says so",
            "reviewer_note": "a key a later release added to an entry",
        }
    ],
    "recheck_after": "2027-02-01",
    "recheck_when": "when the spec reaches v2",
    "status": "active",
}


def _vault(root: Path, name: str) -> VaultStorage:
    storage = VaultStorage(
        thoughts_dir=root / name / "thoughts",
        index_db_path=root / name / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        embedding_model_name="test-model",
        vault_name=name,
    )
    set_setting(storage.conn, "embedding_model_name", "test-model")
    set_setting(storage.conn, "embedding_dim", str(_DIM))
    return storage


@pytest.fixture
def vault(tmp_path: Path) -> Iterator[VaultStorage]:
    storage = _vault(tmp_path, "home")
    yield storage
    storage.close()


def _decision(storage: VaultStorage) -> str:
    thought = storage.capture(
        content="[Decision] keep the index regenerable",
        embedding=[1.0, 0.0, 0.0, 0.0],
        extra_frontmatter={**_PROVENANCE, **_UNKNOWN},
    )
    return str(thought.id)


def _assert_kept(path: Path, *, status: str = "active") -> None:
    read = read_thought_file(path)
    assert read is not None
    thought = read.thought
    assert thought is not None
    assert thought.sources is not None
    (source,) = thought.sources
    assert source.ref == "https://example.org/spec"
    assert source.quote == "the spec says so"
    assert source.model_extra == {"reviewer_note": "a key a later release added to an entry"}
    assert str(thought.recheck_after) == "2027-02-01"
    assert thought.recheck_when == "when the spec reaches v2"
    assert thought.status == status
    text = path.read_text(encoding="utf-8")
    assert "later_release_key:" in text
    assert "nested:" in text


def _path_of(storage: VaultStorage, thought_id: str) -> Path:
    thought = storage.get_by_id(thought_id)
    assert thought is not None
    assert thought.file_path is not None
    return thought.file_path


def test_capture_writes_it(vault: VaultStorage) -> None:
    _assert_kept(_path_of(vault, _decision(vault)))


def test_linking_and_unlinking_keep_it(vault: VaultStorage) -> None:
    thought_id = _decision(vault)
    other = vault.capture(content="[Note] something to link to", embedding=[0.0, 1.0, 0.0, 0.0])
    vault.add_link(thought_id, other.id, "relates_to")
    _assert_kept(_path_of(vault, thought_id))
    vault.remove_link(thought_id, other.id, "relates_to")
    _assert_kept(_path_of(vault, thought_id))


def test_record_provenance_keeps_what_it_does_not_change(vault: VaultStorage) -> None:
    thought_id = _decision(vault)
    vault.record_provenance(thought_id, recheck_when="when the spec reaches v2")
    _assert_kept(_path_of(vault, thought_id))


def test_verify_keeps_the_extra_keys(vault: VaultStorage) -> None:
    thought_id = _decision(vault)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    vault.verify(thought_id, refs=["https://example.org/spec"], now=now)
    path = _path_of(vault, thought_id)
    _assert_kept(path)
    read = read_thought_file(path)
    assert read is not None
    assert read.thought is not None
    assert read.thought.sources is not None
    assert read.thought.sources[0].checked_at == now


def test_supersede_archives_the_original_whole(vault: VaultStorage) -> None:
    thought_id = _decision(vault)
    original = _path_of(vault, thought_id)
    rel = original.relative_to(vault.thoughts_dir)
    replacement, archived = vault.supersede(
        thought_id,
        new_content="[Decision] keep the index regenerable, and say why",
        embedding=[1.0, 0.0, 0.0, 0.0],
    )
    assert archived.name == rel.name
    _assert_kept(archived, status="superseded")
    assert replacement.file_path is not None
    written = read_thought_file(replacement.file_path)
    assert written is not None
    assert written.thought is not None
    assert written.thought.status == "active"
    assert written.thought.sources is None


def test_move_thought_carries_it_and_leaves_vault_local_links(tmp_path: Path) -> None:
    home = _vault(tmp_path, "personal")
    team = _vault(tmp_path, "team-x")
    try:
        registry = VaultRegistry()
        registry.mount(name="personal", storage=home, role="primary")
        registry.mount(name="team-x", storage=team, role="team-write")
        thought_id = _decision(home)
        other = home.capture(content="[Note] stays home", embedding=[0.0, 1.0, 0.0, 0.0])
        home.add_link(thought_id, other.id, "relates_to")

        move_thought_cmd(
            registry=registry,
            source_vault="personal",
            target_vault="team-x",
            thought_id=thought_id,
        )

        moved = _path_of(team, thought_id)
        _assert_kept(moved)
        assert "links:" not in moved.read_text(encoding="utf-8")
    finally:
        home.close()
        team.close()


def test_bundle_import_carries_it_and_indexes_its_links(tmp_path: Path) -> None:
    home = _vault(tmp_path, "home")
    friend = _vault(tmp_path, "friend")
    try:
        thought_id = _decision(home)
        other = home.capture(content="[Note] shared too", embedding=[0.0, 1.0, 0.0, 0.0])
        home.add_link(thought_id, other.id, "relates_to")
        bundle = tmp_path / "share.engram-bundle"
        BundleExporter(storage=home, embedding_model="test-model").export_to(bundle)

        BundleImporter(target=friend).import_into(bundle)

        _assert_kept(_path_of(friend, thought_id))
        assert outgoing_links(friend.conn, thought_id) == [(str(other.id), "relates_to")]
    finally:
        home.close()
        friend.close()


def test_a_recorded_source_keeps_keys_it_does_not_know() -> None:
    source = RecordedSource.model_validate(
        {"ref": "x", "kind": "a-kind-a-later-release-adds", "weight": 3}
    )
    assert source.model_dump(mode="json", exclude_none=True) == {
        "ref": "x",
        "kind": "a-kind-a-later-release-adds",
        "weight": 3,
    }
