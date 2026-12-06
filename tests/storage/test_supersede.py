"""``VaultStorage.supersede``: replace a thought whose fact changed.

The original moves to ``<vault>/archive/`` with ``superseded_by`` and ``archived_at``, its
index, embedding and keyword rows are removed, and the replacement is a new thought whose
frontmatter records ``supersedes``. Markdown is written first and the index last, so an
interrupted call never loses a thought.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Generator
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from ruamel.yaml import YAML

from engram.errors import (
    SupersedeIncompleteError,
    ThoughtNotFoundError,
    VaultError,
    VaultReadOnlyError,
)
from engram.storage.facade import VaultStorage
from engram.storage.markdown import DriftReason, read_thought, split_frontmatter
from engram.storage.reindex import ReindexMode, reindex_vault

_DIM = 4
_OLD_VECTOR = [1.0, 0.0, 0.0, 0.0]
_NEW_VECTOR = [0.0, 1.0, 0.0, 0.0]
_OLD_TEXT = "[Decision] use a 5 s timeout for the quokkaweb client"
_NEW_TEXT = "[Decision] use 10 s timeout for the quokkaweb client"


class _StubCoordinator:
    """Stands in for the sync coordinator: records every path queued for commit."""

    def __init__(self) -> None:
        self.paths: list[Path] = []

    def enqueue(self, path: Path, **_kwargs: object) -> None:
        self.paths.append(path)


class _RaisingCoordinator:
    def enqueue(self, path: Path, **_kwargs: object) -> None:
        raise RuntimeError("sync is down")


@pytest.fixture
def storage(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    store = VaultStorage(
        thoughts_dir=tmp_path / "vault" / "thoughts",
        index_db_path=tmp_path / "vault" / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="test-vault",
    )
    yield store
    store.close()


@pytest.fixture
def archive_dir(storage: VaultStorage) -> Path:
    return storage.thoughts_dir.parent / "archive"


def _frontmatter(path: Path) -> dict[str, Any]:
    split = split_frontmatter(path.read_text(encoding="utf-8"))
    assert split is not None
    loaded = YAML(typ="safe").load(split[0])
    assert isinstance(loaded, dict)
    return loaded


def _row_counts(storage: VaultStorage, thought_id: UUID) -> tuple[int, int, int]:
    """Rows held for the id in thoughts, thought_embeddings and thought_fts."""
    sid = str(thought_id)
    return (
        storage.conn.execute("SELECT COUNT(*) FROM thoughts WHERE id = ?", (sid,)).fetchone()[0],
        storage.conn.execute(
            "SELECT COUNT(*) FROM thought_embeddings WHERE thought_id = ?", (sid,)
        ).fetchone()[0],
        storage.conn.execute(
            "SELECT COUNT(*) FROM thought_fts WHERE thought_id = ?", (sid,)
        ).fetchone()[0],
    )


def _markdown_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.md"))


def _capture_old(storage: VaultStorage, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {"content": _OLD_TEXT, "embedding": _OLD_VECTOR}
    kwargs.update(overrides)
    return storage.capture(**kwargs)


def _supersede(storage: VaultStorage, old_id: UUID | str, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {"new_content": _NEW_TEXT, "embedding": _NEW_VECTOR}
    kwargs.update(overrides)
    return storage.supersede(old_id, **kwargs)


# === the original leaves the live vault ===


def test_original_file_moves_to_archive(storage: VaultStorage, archive_dir: Path):
    old = _capture_old(storage)
    rel_path = old.file_path.relative_to(storage.thoughts_dir)

    new, archived_path = _supersede(storage, old.id)

    assert not old.file_path.exists()
    assert archived_path == archive_dir / rel_path
    assert archived_path.is_file()
    archived = _frontmatter(archived_path)
    assert archived["superseded_by"] == str(new.id)
    assert archived["archived_at"]
    assert datetime.fromisoformat(str(archived["archived_at"])).tzinfo is not None


def test_archived_body_is_untouched(storage: VaultStorage):
    old = _capture_old(storage)
    original_split = split_frontmatter(old.file_path.read_text(encoding="utf-8"))
    assert original_split is not None

    _, archived_path = _supersede(storage, old.id)

    archived_split = split_frontmatter(archived_path.read_text(encoding="utf-8"))
    assert archived_split is not None
    assert archived_split[1] == original_split[1]


def test_original_has_no_index_embedding_or_keyword_row(storage: VaultStorage):
    old = _capture_old(storage)
    assert _row_counts(storage, old.id) == (1, 1, 1)

    new, _ = _supersede(storage, old.id)

    assert _row_counts(storage, old.id) == (0, 0, 0)
    assert _row_counts(storage, new.id) == (1, 1, 1)
    assert storage.get_by_id(old.id) is None


def test_search_no_longer_returns_the_original(storage: VaultStorage):
    old = _capture_old(storage)
    new, _ = _supersede(storage, old.id)

    semantic, _ = storage.search(query_embedding=_OLD_VECTOR, k=5, mode="semantic")
    keyword, _ = storage.search(
        query_embedding=_OLD_VECTOR, k=5, query_text="quokkaweb", mode="keyword"
    )

    assert old.id not in {found.id for found in semantic}
    assert {found.id for found in keyword} == {new.id}


# === the replacement is a new thought ===


def test_new_thought_records_what_it_supersedes(storage: VaultStorage):
    old = _capture_old(storage)

    new, _ = _supersede(storage, old.id)

    assert new.id != old.id
    assert new.content == _NEW_TEXT
    assert new.file_path.is_file()
    assert _frontmatter(new.file_path)["supersedes"] == str(old.id)
    assert storage.get_by_id(new.id) is not None


def test_supersedes_is_a_known_frontmatter_field(storage: VaultStorage):
    old = _capture_old(storage)
    new, _ = _supersede(storage, old.id)

    result = read_thought(new.file_path)

    assert result is not None
    thought, drifts = result
    assert thought is not None
    assert not [d for d in drifts if d.reason == DriftReason.UNKNOWN_EXTRA_FIELD]


def test_replacement_survives_a_metadata_rewrite(storage: VaultStorage):
    old = _capture_old(storage)
    new, _ = _supersede(storage, old.id)

    assert storage.update_metadata(new.id, tags=["retuned"])

    assert _frontmatter(new.file_path)["supersedes"] == str(old.id)


def test_explicit_fields_are_used_for_the_replacement(storage: VaultStorage):
    old = _capture_old(storage, tags=["old-tag"])

    new, _ = _supersede(
        storage,
        old.id,
        prefix="Lesson",
        portability="sensitive",
        source="reviewer",
        tags=["fresh"],
    )

    assert (new.prefix, new.portability, new.source, new.tags) == (
        "Lesson",
        "sensitive",
        "reviewer",
        ["fresh"],
    )


def test_a_looser_requested_tier_never_loosens_the_replacement(storage: VaultStorage):
    old = _capture_old(storage, portability="sensitive")

    new, _ = _supersede(storage, old.id, portability="portable")

    assert new.portability == "sensitive"
    assert _frontmatter(new.file_path)["portability"] == "sensitive"


def test_a_stricter_requested_tier_is_written(storage: VaultStorage):
    old = _capture_old(storage, portability="sensitive")

    new, _ = _supersede(storage, old.id, portability="block")

    assert new.portability == "block"


def test_a_stricter_tier_in_the_original_file_than_in_the_index_is_kept(storage: VaultStorage):
    old = _capture_old(storage)
    old.file_path.write_text(
        old.file_path.read_text(encoding="utf-8").replace(
            "portability: portable", "portability: block"
        ),
        encoding="utf-8",
    )

    new, _ = _supersede(storage, old.id, portability="portable")

    assert new.portability == "block"


def test_omitted_fields_come_from_the_original(storage: VaultStorage):
    old = _capture_old(
        storage,
        content="[Domain] the quokkaweb gateway is rate limited",
        source="original-author",
        tags=["gateway"],
    )

    new, _ = _supersede(storage, old.id, new_content="the quokkaweb gateway is no longer limited")

    assert new.prefix == old.prefix == "Domain"
    assert new.portability == old.portability
    assert new.source == "original-author"
    assert new.tags == ["gateway"]
    assert new.vault == old.vault


def test_a_marker_in_the_new_content_picks_the_prefix(storage: VaultStorage):
    old = _capture_old(storage)

    new, _ = _supersede(storage, old.id, new_content="[Lesson] timeouts need a budget")

    assert new.prefix == "Lesson"


def test_replacement_is_written_even_when_its_text_equals_a_stored_thought(
    storage: VaultStorage, archive_dir: Path
):
    old = _capture_old(storage)
    twin = storage.capture(content=_NEW_TEXT, embedding=_NEW_VECTOR)

    new, _ = _supersede(storage, old.id)

    assert new.id != twin.id
    assert new.fingerprint == twin.fingerprint
    assert {path.name for path in _markdown_files(storage.thoughts_dir)} == {
        twin.file_path.name,
        new.file_path.name,
    }
    assert len(_markdown_files(archive_dir)) == 1


def test_replacement_without_an_embedding_is_pending(storage: VaultStorage):
    old = _capture_old(storage)

    new, _ = storage.supersede(old.id, new_content=_NEW_TEXT)

    row = storage.conn.execute(
        "SELECT embedding_status FROM thoughts WHERE id = ?", (str(new.id),)
    ).fetchone()
    assert row[0] == "pending"
    assert _row_counts(storage, old.id) == (0, 0, 0)


# === refusals change nothing ===


def test_unknown_id_raises(storage: VaultStorage):
    kept = _capture_old(storage)

    with pytest.raises(ThoughtNotFoundError):
        _supersede(storage, uuid4())

    assert kept.file_path.is_file()
    assert _row_counts(storage, kept.id) == (1, 1, 1)
    assert len(_markdown_files(storage.thoughts_dir)) == 1


def test_an_id_that_is_not_a_uuid_is_not_found(storage: VaultStorage):
    with pytest.raises(ThoughtNotFoundError):
        _supersede(storage, "not-a-uuid")


def test_archived_successors_skips_a_file_with_an_invalid_date(tmp_path: Path):
    from engram.storage.archive import archived_successors

    folder = tmp_path / "archive" / "Decision"
    folder.mkdir(parents=True)
    good_id, good_next, bad_id, bad_next = uuid4(), uuid4(), uuid4(), uuid4()
    (folder / "good.md").write_text(f"---\nid: {good_id}\nsuperseded_by: {good_next}\n---\nbody\n")
    (folder / "bad.md").write_text(
        f"---\nid: {bad_id}\nsuperseded_by: {bad_next}\ncreated_at: 2026-02-31\n---\nbody\n"
    )

    assert archived_successors(tmp_path / "archive") == {good_id: good_next}


def test_a_thought_that_is_already_archived_is_not_found(storage: VaultStorage, archive_dir: Path):
    old = _capture_old(storage)
    _supersede(storage, old.id)
    live_before = _markdown_files(storage.thoughts_dir)
    archived_before = _markdown_files(archive_dir)

    with pytest.raises(ThoughtNotFoundError):
        _supersede(storage, old.id, new_content="[Decision] a third word on the timeout")

    assert _markdown_files(storage.thoughts_dir) == live_before
    assert _markdown_files(archive_dir) == archived_before


def test_a_row_whose_file_is_gone_is_not_found_and_writes_nothing(storage: VaultStorage):
    old = _capture_old(storage)
    old.file_path.unlink()

    with pytest.raises(ThoughtNotFoundError):
        _supersede(storage, old.id)

    assert _markdown_files(storage.thoughts_dir) == []
    assert _row_counts(storage, old.id) == (1, 1, 1)


def test_an_archive_copy_already_present_is_refused_before_anything_is_written(
    storage: VaultStorage, archive_dir: Path
):
    old = _capture_old(storage)
    clash = archive_dir / old.file_path.relative_to(storage.thoughts_dir)
    clash.parent.mkdir(parents=True)
    clash.write_text("an earlier archived copy\n", encoding="utf-8")

    with pytest.raises(VaultError, match="archived copy"):
        _supersede(storage, old.id)

    assert _markdown_files(storage.thoughts_dir) == [old.file_path]
    assert _row_counts(storage, old.id) == (1, 1, 1)


def test_an_original_without_frontmatter_is_refused_before_anything_is_written(
    storage: VaultStorage, archive_dir: Path
):
    old = _capture_old(storage)
    old.file_path.write_text("a hand-written file with no frontmatter\n", encoding="utf-8")

    with pytest.raises(VaultError, match="no readable frontmatter") as refused:
        _supersede(storage, old.id)

    assert not isinstance(refused.value, SupersedeIncompleteError)
    assert _markdown_files(storage.thoughts_dir) == [old.file_path]
    assert not archive_dir.exists()
    assert _row_counts(storage, old.id) == (1, 1, 1)


def test_an_original_that_vanishes_before_the_move_is_reported_with_the_replacement_named(
    storage: VaultStorage, monkeypatch: pytest.MonkeyPatch
):
    """The file passes the up-front checks, then another process removes it."""
    old = _capture_old(storage)

    def _vanished(**_kwargs: object) -> None:
        raise ThoughtNotFoundError("no file to archive")

    monkeypatch.setattr("engram.storage.facade.archive_thought_file", _vanished)

    with pytest.raises(SupersedeIncompleteError, match="disappeared") as incomplete:
        _supersede(storage, old.id)

    replacement = storage.get_by_id(incomplete.value.replacement_id)
    assert replacement is not None
    assert str(replacement.id) in str(incomplete.value)
    assert _frontmatter(replacement.file_path)["supersedes"] == str(old.id)
    assert incomplete.value.error_code == "supersede_incomplete"
    assert isinstance(incomplete.value, VaultError)


def test_an_archive_helper_refusal_after_the_write_names_the_live_replacement(
    storage: VaultStorage, monkeypatch: pytest.MonkeyPatch
):
    old = _capture_old(storage)

    def _refuse(**_kwargs: object) -> None:
        raise VaultError("archive helper refused")

    monkeypatch.setattr("engram.storage.facade.archive_thought_file", _refuse)

    with pytest.raises(SupersedeIncompleteError, match="still live") as incomplete:
        _supersede(storage, old.id)

    assert str(incomplete.value.replacement_id) in str(incomplete.value)
    assert len(_markdown_files(storage.thoughts_dir)) == 2
    assert _row_counts(storage, old.id) == (1, 1, 1)


def test_read_only_mount_refuses_and_changes_nothing(storage: VaultStorage, archive_dir: Path):
    old = _capture_old(storage)
    storage.set_read_only_role(read_only=True)

    with pytest.raises(VaultReadOnlyError):
        _supersede(storage, old.id)

    assert _markdown_files(storage.thoughts_dir) == [old.file_path]
    assert not archive_dir.exists()
    assert _row_counts(storage, old.id) == (1, 1, 1)


def test_a_replacement_that_cannot_be_indexed_leaves_the_original_untouched(
    storage: VaultStorage, archive_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    old = _capture_old(storage)

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr("engram.storage.facade._q_insert_thought", _fail)

    with pytest.raises(VaultError, match="index insert failed"):
        _supersede(storage, old.id)

    assert _markdown_files(storage.thoughts_dir) == [old.file_path]
    assert not archive_dir.exists()
    assert _row_counts(storage, old.id) == (1, 1, 1)


def test_a_failed_archive_move_leaves_both_thoughts_live(
    storage: VaultStorage, monkeypatch: pytest.MonkeyPatch
):
    """The documented limit: a failure after the capture keeps both thoughts, losing neither."""
    old = _capture_old(storage)

    def _fail(**_kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("engram.storage.facade.archive_thought_file", _fail)

    with pytest.raises(OSError, match="disk full"):
        _supersede(storage, old.id)

    live = _markdown_files(storage.thoughts_dir)
    assert len(live) == 2
    assert old.file_path in live
    (replacement_path,) = [path for path in live if path != old.file_path]
    assert _frontmatter(replacement_path)["supersedes"] == str(old.id)
    assert _row_counts(storage, old.id) == (1, 1, 1)


# === sync ===


def test_sync_receives_the_new_file_the_old_path_and_the_archive_path(
    storage: VaultStorage, archive_dir: Path
):
    old = _capture_old(storage)
    coordinator = _StubCoordinator()
    storage.set_sync_coordinator(coordinator)

    new, archived_path = _supersede(storage, old.id)

    assert new.file_path in coordinator.paths
    assert old.file_path in coordinator.paths
    assert archived_path in coordinator.paths
    assert archived_path.is_relative_to(archive_dir)


def test_a_failing_coordinator_does_not_fail_the_supersede(storage: VaultStorage):
    old = _capture_old(storage)
    storage.set_sync_coordinator(_RaisingCoordinator())

    new, archived_path = _supersede(storage, old.id)

    assert new.file_path.is_file()
    assert archived_path.is_file()


# === the index is regenerable from the markdown ===


def test_full_reindex_keeps_the_replacement_and_does_not_revive_the_original(
    storage: VaultStorage,
):
    old = _capture_old(storage)
    new, _ = _supersede(storage, old.id)

    reindex_vault(storage, mode=ReindexMode.FULL, embed_fn=lambda _text: _NEW_VECTOR)

    assert storage.get_by_id(old.id) is None
    assert storage.get_by_id(new.id) is not None
    assert _row_counts(storage, old.id) == (0, 0, 0)


# === finding the live replacement of an archived thought ===


def _archived_copy(archive_dir: Path, thought_id: UUID, superseded_by: UUID) -> Path:
    """An archived file as supersede and consolidation leave it, written by hand."""
    path = archive_dir / "decision" / f"{thought_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        f'id: "{thought_id}"\n'
        "prefix: Decision\n"
        "portability: portable\n"
        "source: someone\n"
        'created_at: "2026-01-01T00:00:00+00:00"\n'
        'updated_at: "2026-01-01T00:00:00+00:00"\n'
        f'fingerprint: "{"0" * 64}"\n'
        'archived_at: "2026-01-02T00:00:00+00:00"\n'
        f'superseded_by: "{superseded_by}"\n'
        "---\n"
        "[Decision] an archived body\n",
        encoding="utf-8",
    )
    return path


def test_the_replacement_of_a_superseded_thought_is_found(storage: VaultStorage):
    old = _capture_old(storage)
    new, _archived = _supersede(storage, old.id)
    assert storage.replacement_for(old.id) == new.id


def test_a_chain_of_replacements_is_followed_to_the_live_thought(storage: VaultStorage):
    first = _capture_old(storage)
    second, _ = _supersede(storage, first.id)
    third, _ = _supersede(storage, second.id, new_content="[Decision] use 20 s timeout")
    assert storage.replacement_for(first.id) == third.id
    assert storage.replacement_for(second.id) == third.id


def test_a_live_or_unknown_id_has_no_replacement(storage: VaultStorage):
    live = _capture_old(storage)
    assert storage.replacement_for(live.id) is None
    assert storage.replacement_for(uuid4()) is None


def test_a_cycle_or_a_missing_link_in_the_archive_gives_no_replacement(
    storage: VaultStorage, archive_dir: Path
):
    looped_a, looped_b, dangling, gone = uuid4(), uuid4(), uuid4(), uuid4()
    _archived_copy(archive_dir, looped_a, looped_b)
    _archived_copy(archive_dir, looped_b, looped_a)
    _archived_copy(archive_dir, dangling, gone)

    assert storage.replacement_for(looped_a) is None
    assert storage.replacement_for(dangling) is None


def test_a_replacement_in_another_vault_is_never_returned(
    storage: VaultStorage, archive_dir: Path, tmp_path: Path
):
    other = VaultStorage(
        thoughts_dir=tmp_path / "other" / "thoughts",
        index_db_path=tmp_path / "other" / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="other",
    )
    try:
        elsewhere = other.capture(content="[Decision] lives in the other vault")
    finally:
        other.close()
    archived = uuid4()
    _archived_copy(archive_dir, archived, elsewhere.id)
    assert storage.replacement_for(archived) is None


def test_the_replacement_is_found_in_the_vault_root_archive_with_a_nested_thoughts_dir(
    tmp_path: Path,
):
    nested = VaultStorage(
        thoughts_dir=tmp_path / "vault" / "data" / "thoughts",
        index_db_path=tmp_path / "vault" / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_root=tmp_path / "vault",
    )
    try:
        old = _capture_old(nested)
        new, archived = _supersede(nested, old.id)
        assert archived.is_relative_to((tmp_path / "vault" / "archive").resolve())
        assert nested.replacement_for(old.id) == new.id
    finally:
        nested.close()
