"""The keyword index (``thought_fts``) tracks ``thoughts`` through every write path.

After any capture, body or metadata update, delete, consolidation, bundle import,
or reindex, each ``thoughts`` row has exactly one ``thought_fts`` row carrying its
current text.
"""

from __future__ import annotations

import logging
import sqlite3
import zlib
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from engram.bundle.exporter import BundleExporter
from engram.bundle.importer import BundleImporter
from engram.consolidate.apply import apply_report
from engram.consolidate.passes import ReportSettings, generate_report
from engram.consolidate.report import consolidate_state_dir
from engram.storage.facade import VaultStorage
from engram.storage.markdown import read_thought, write_thought
from engram.storage.reindex import ReindexMode, reindex_vault
from engram.storage.sqlite import (
    open_connection,
)
from engram.storage.sqlite_queries import (
    count_fts_rows,
    delete_thought_rows,
    get_thought_row,
    insert_thought,
    update_thought_body,
    upsert_fts_row,
)
from engram.utils.fingerprint import compute_fingerprint
from tests.consolidate.drafts import with_merge_drafts

_DIM = 384
_MODEL = "BAAI/bge-small-en-v1.5"
_FP = "0" * 64


def _embed(text: str) -> list[float]:
    """Deterministic fake embedder: one hot slot picked by a stable checksum."""
    vector = [0.0] * _DIM
    vector[zlib.crc32(text.encode("utf-8")) % _DIM] = 1.0
    return vector


def _open_vault(root: Path) -> VaultStorage:
    (root / "thoughts").mkdir(parents=True, exist_ok=True)
    (root / ".indexes").mkdir(parents=True, exist_ok=True)
    return VaultStorage(
        thoughts_dir=root / "thoughts",
        index_db_path=root / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        embedding_model_name=_MODEL,
        vault_name=root.name,
    )


@pytest.fixture
def vault(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    storage = _open_vault(tmp_path / "default")
    yield storage
    storage.close()


@pytest.fixture
def conn(tmp_path: Path) -> Generator[sqlite3.Connection, None, None]:
    connection = open_connection(tmp_path / "engram.db")
    yield connection
    connection.close()


def _matches(connection: sqlite3.Connection, fts_query: str) -> set[str]:
    rows = connection.execute(
        "SELECT thought_id FROM thought_fts WHERE thought_fts MATCH ?", (fts_query,)
    ).fetchall()
    return {row[0] for row in rows}


def _fts_ids(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT thought_id FROM thought_fts")}


def _assert_one_fts_row_per_thought(connection: sqlite3.Connection) -> None:
    thought_ids = sorted(row[0] for row in connection.execute("SELECT id FROM thoughts"))
    fts_ids = sorted(row[0] for row in connection.execute("SELECT thought_id FROM thought_fts"))
    assert fts_ids == thought_ids


# === schema ===


def test_tokenizer_stems_and_folds_diacritics(vault: VaultStorage) -> None:
    thought = vault.capture(
        content="[Lesson] retrying connections to the café proxy", embedding=_embed("a")
    )

    assert _matches(vault.conn, "retry") == {str(thought.id)}
    assert _matches(vault.conn, "connect") == {str(thought.id)}
    assert _matches(vault.conn, "cafe") == {str(thought.id)}


# === capture and update ===


def test_capture_writes_fts_row(vault: VaultStorage) -> None:
    thought = vault.capture(
        content="[Lesson] SQLITE_BUSY means another writer holds the lock", embedding=_embed("a")
    )

    assert _matches(vault.conn, '"sqlite_busy"') == {str(thought.id)}


def test_capture_indexes_prefix_and_tags_as_columns(vault: VaultStorage) -> None:
    thought = vault.capture(
        content="[Lesson] columns are searchable apart",
        tags=["infra", "ops"],
        embedding=_embed("a"),
    )

    assert _matches(vault.conn, "prefix:lesson") == {str(thought.id)}
    assert _matches(vault.conn, "tags:infra") == {str(thought.id)}
    assert _matches(vault.conn, "tags:ops") == {str(thought.id)}
    assert _matches(vault.conn, "prefix:infra") == set()


def test_capture_without_embedding_still_writes_fts_row(vault: VaultStorage) -> None:
    thought = vault.capture(content="[Lesson] awaiting its embedding")

    row = get_thought_row(vault.conn, thought.id)
    assert row is not None
    assert row["embedding_status"] == "pending"
    assert _matches(vault.conn, "awaiting") == {str(thought.id)}


def test_update_body_refreshes_fts_row(vault: VaultStorage) -> None:
    thought = vault.capture(
        content="[Lesson] SQLITE_BUSY means another writer holds the lock", embedding=_embed("a")
    )

    assert vault.update_body(
        thought.id, new_content="[Lesson] retry on ECONNRESET", embedding=_embed("b")
    )

    assert _matches(vault.conn, '"sqlite_busy"') == set()
    assert _matches(vault.conn, "econnreset") == {str(thought.id)}
    _assert_one_fts_row_per_thought(vault.conn)


def test_update_body_keeps_prefix_and_tags_in_the_fts_row(vault: VaultStorage) -> None:
    thought = vault.capture(content="[Lesson] first wording", tags=["infra"], embedding=_embed("a"))

    assert vault.update_body(thought.id, new_content="[Lesson] second wording")

    assert _matches(vault.conn, "tags:infra") == {str(thought.id)}
    assert _matches(vault.conn, "prefix:lesson") == {str(thought.id)}


def test_update_metadata_refreshes_prefix_and_tags(vault: VaultStorage) -> None:
    thought = vault.capture(
        content="[Lesson] metadata edit target", tags=["old"], embedding=_embed("a")
    )

    assert vault.update_metadata(thought.id, prefix="Pattern", tags=["infra"])

    assert _matches(vault.conn, "tags:infra") == {str(thought.id)}
    assert _matches(vault.conn, "tags:old") == set()
    assert _matches(vault.conn, "prefix:pattern") == {str(thought.id)}
    assert _matches(vault.conn, "prefix:lesson") == set()
    assert _matches(vault.conn, "target") == {str(thought.id)}


def test_update_metadata_clearing_tags_clears_the_tags_column(vault: VaultStorage) -> None:
    thought = vault.capture(content="[Lesson] tags to clear", tags=["old"], embedding=_embed("a"))

    assert vault.update_metadata(thought.id, tags=[])

    assert _matches(vault.conn, "tags:old") == set()
    assert _matches(vault.conn, "prefix:lesson") == {str(thought.id)}


@pytest.mark.parametrize(
    ("changes", "still_matching"),
    [
        pytest.param({"tags": ["infra"]}, ("prefix:lesson", "target"), id="tags-only"),
        pytest.param({"prefix": "Pattern"}, ("tags:old", "target"), id="prefix-only"),
        pytest.param(
            {"source": "elsewhere", "portability": "sensitive"},
            ("prefix:lesson", "tags:old", "target"),
            id="other-fields",
        ),
    ],
)
def test_update_metadata_leaves_the_columns_it_was_not_given(
    vault: VaultStorage, changes: dict[str, Any], still_matching: tuple[str, ...]
) -> None:
    thought = vault.capture(
        content="[Lesson] partial edit target", tags=["old"], embedding=_embed("a")
    )

    assert vault.update_metadata(thought.id, **changes)

    for query in still_matching:
        assert _matches(vault.conn, query) == {str(thought.id)}, query


# === delete ===


def test_delete_removes_fts_row(vault: VaultStorage) -> None:
    keep = vault.capture(content="[Lesson] keep this one", embedding=_embed("a"))
    gone = vault.capture(content="[Lesson] delete this soon", embedding=_embed("b"))

    vault.delete(gone.id)

    assert _matches(vault.conn, "soon") == set()
    assert _fts_ids(vault.conn) == {str(keep.id)}


def test_delete_thought_rows_removes_fts_rows(vault: VaultStorage) -> None:
    first = vault.capture(content="[Lesson] first of three", embedding=_embed("a"))
    second = vault.capture(content="[Lesson] second of three", embedding=_embed("b"))
    third = vault.capture(content="[Lesson] third of three", embedding=_embed("c"))

    # Mixed UUID and str ids: both forms are accepted by the other row helpers.
    assert delete_thought_rows(vault.conn, [first.id, str(second.id)]) == 2

    assert _fts_ids(vault.conn) == {str(third.id)}
    _assert_one_fts_row_per_thought(vault.conn)


# === transactions ===


def test_upsert_fts_row_joins_the_callers_transaction(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")
    upsert_fts_row(conn, uuid4(), prefix="Lesson", tags=["a"], body="rolled back")
    conn.execute("ROLLBACK")

    assert count_fts_rows(conn) == 0


def test_failed_insert_leaves_no_fts_row(conn: sqlite3.Connection) -> None:
    thought_id = uuid4()

    with pytest.raises(sqlite3.OperationalError):
        insert_thought(
            conn,
            thought_id=thought_id,
            prefix="Lesson",
            portability="portable",
            source="test",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            fingerprint=_FP,
            file_path="lesson/a.md",
            embedding=[1.0, 0.0],  # wrong dimension: the embedding insert fails
            body="never indexed",
        )

    assert get_thought_row(conn, thought_id) is None
    assert count_fts_rows(conn) == 0


def test_failed_body_update_keeps_the_old_fts_text(vault: VaultStorage) -> None:
    thought = vault.capture(content="[Lesson] original quokka text", embedding=_embed("a"))

    with pytest.raises(sqlite3.OperationalError):
        update_thought_body(
            vault.conn,
            thought.id,
            fingerprint="f" * 64,
            updated_at=datetime.now(UTC),
            embedding=[1.0, 0.0],  # wrong dimension: the embedding insert fails
            body="[Lesson] replacement wombat text",
        )

    assert _matches(vault.conn, "quokka") == {str(thought.id)}
    assert _matches(vault.conn, "wombat") == set()


def test_insert_without_body_adds_no_fts_row(conn: sqlite3.Connection) -> None:
    insert_thought(
        conn,
        thought_id=uuid4(),
        prefix="Lesson",
        portability="portable",
        source="test",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        fingerprint=_FP,
        file_path="lesson/a.md",
    )

    assert count_fts_rows(conn) == 0


def test_update_body_writes_the_markdown_before_it_touches_the_index(
    vault: VaultStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    thought = vault.capture(content="[Lesson] original aardvark wording", embedding=_embed("a"))
    seen_on_disk: list[str] = []

    def index_update_that_looks_at_the_file(
        connection: sqlite3.Connection, *args: Any, **kwargs: Any
    ) -> bool:
        result = read_thought(thought.file_path)
        assert result is not None
        assert result[0] is not None
        seen_on_disk.append(result[0].content)
        return update_thought_body(connection, *args, **kwargs)

    monkeypatch.setattr("engram.storage.facade._q_update_body", index_update_that_looks_at_the_file)

    assert vault.update_body(thought.id, new_content="[Lesson] edited pangolin wording")

    assert [text.strip() for text in seen_on_disk] == ["[Lesson] edited pangolin wording"]


def test_update_body_changes_nothing_when_the_markdown_write_fails(
    vault: VaultStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    thought = vault.capture(content="[Lesson] original aardvark wording", embedding=_embed("a"))

    def failing_write(*_args: Any, **_kwargs: Any) -> None:
        msg = "disk full"
        raise OSError(msg)

    monkeypatch.setattr("engram.storage.facade.write_thought", failing_write)

    with pytest.raises(OSError, match="disk full"):
        vault.update_body(thought.id, new_content="[Lesson] edited pangolin wording")

    row = get_thought_row(vault.conn, thought.id)
    assert row is not None
    assert row["fingerprint"] == thought.fingerprint
    assert _matches(vault.conn, "aardvark") == {str(thought.id)}
    assert _matches(vault.conn, "pangolin") == set()


def test_update_body_keeps_the_new_markdown_when_the_index_update_fails(
    vault: VaultStorage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    thought = vault.capture(content="[Lesson] original aardvark wording", embedding=_embed("a"))

    def failing_index_update(*_args: Any, **_kwargs: Any) -> bool:
        msg = "database is locked"
        raise sqlite3.OperationalError(msg)

    with monkeypatch.context() as index_down:
        index_down.setattr("engram.storage.facade._q_update_body", failing_index_update)
        with (
            caplog.at_level(logging.WARNING, logger="engram.storage.facade"),
            pytest.raises(sqlite3.OperationalError, match="locked"),
        ):
            vault.update_body(thought.id, new_content="[Lesson] edited pangolin wording")

    # The markdown is the source of truth and now holds the edit; the log says so and
    # the next incremental reindex reconciles the index to it.
    assert str(thought.id) in caplog.text
    report = reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)
    assert report.body_reindexed == 1
    assert _matches(vault.conn, "pangolin") == {str(thought.id)}
    assert _matches(vault.conn, "aardvark") == set()


def test_update_body_logs_any_index_failure_after_the_markdown_write(
    vault: VaultStorage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    thought = vault.capture(content="[Lesson] original aardvark wording", embedding=_embed("a"))

    def index_update_with_a_bad_vector(*_args: Any, **_kwargs: Any) -> bool:
        msg = "could not convert string to float"
        raise ValueError(msg)

    with monkeypatch.context() as index_down:
        index_down.setattr("engram.storage.facade._q_update_body", index_update_with_a_bad_vector)
        with (
            caplog.at_level(logging.WARNING, logger="engram.storage.facade"),
            pytest.raises(ValueError, match="float"),
        ):
            vault.update_body(thought.id, new_content="[Lesson] edited pangolin wording")

    assert str(thought.id) in caplog.text


def test_update_body_does_not_bring_back_a_thought_deleted_while_it_ran(
    vault: VaultStorage, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    thought = vault.capture(content="[Lesson] original aardvark wording", embedding=_embed("a"))

    def write_after_a_concurrent_delete(*args: Any, **kwargs: Any) -> Path:
        # A delete lands between update_body's lookup and its markdown write: the file
        # and the row are gone, and the edit would otherwise write the file back.
        vault.delete(thought.id)
        return write_thought(*args, **kwargs)

    monkeypatch.setattr("engram.storage.facade.write_thought", write_after_a_concurrent_delete)

    with caplog.at_level(logging.WARNING, logger="engram.storage.facade"):
        assert not vault.update_body(thought.id, new_content="[Lesson] edited pangolin wording")

    assert not thought.file_path.exists()
    assert str(thought.id) in caplog.text
    report = reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)
    assert report.inserted == 0
    assert vault.get_by_id(thought.id) is None


# === reindex ===


def test_reindex_full_rebuilds_fts(vault: VaultStorage) -> None:
    first = vault.capture(
        content="[Lesson] full rebuild alpha", tags=["one"], embedding=_embed("a")
    )
    second = vault.capture(content="[Pattern] full rebuild bravo", embedding=_embed("b"))
    vault.conn.execute("DELETE FROM thought_fts")
    assert count_fts_rows(vault.conn) == 0

    report = reindex_vault(vault, mode=ReindexMode.FULL, embed_fn=_embed)

    assert report.inserted == 2
    assert count_fts_rows(vault.conn) == 2
    assert _matches(vault.conn, "alpha") == {str(first.id)}
    assert _matches(vault.conn, "tags:one") == {str(first.id)}
    assert _matches(vault.conn, "prefix:pattern") == {str(second.id)}
    _assert_one_fts_row_per_thought(vault.conn)


def test_reindex_full_drops_fts_rows_of_thoughts_that_are_gone(vault: VaultStorage) -> None:
    keep = vault.capture(content="[Lesson] still on disk", embedding=_embed("a"))
    gone = vault.capture(content="[Lesson] removed from disk", embedding=_embed("b"))
    gone.file_path.unlink()

    reindex_vault(vault, mode=ReindexMode.FULL, embed_fn=_embed)

    assert _fts_ids(vault.conn) == {str(keep.id)}
    _assert_one_fts_row_per_thought(vault.conn)


def test_incremental_reindex_indexes_a_row_missing_from_the_index(vault: VaultStorage) -> None:
    thought = vault.capture(content="[Lesson] kangaroo needs reindexing", embedding=_embed("a"))
    thought_id = str(thought.id)
    vault.conn.execute("DELETE FROM thoughts WHERE id = ?", (thought_id,))
    vault.conn.execute("DELETE FROM thought_embeddings WHERE thought_id = ?", (thought_id,))
    vault.conn.execute("DELETE FROM thought_fts WHERE thought_id = ?", (thought_id,))

    report = reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert report.inserted == 1
    assert _matches(vault.conn, "kangaroo") == {thought_id}
    _assert_one_fts_row_per_thought(vault.conn)


def test_reinserting_a_row_replaces_its_stale_fts_row(vault: VaultStorage) -> None:
    thought = vault.capture(content="[Lesson] platypus twin", embedding=_embed("a"))
    thought_id = str(thought.id)
    # Only the thoughts row is lost; a keyword row with outdated text is left behind.
    vault.conn.execute(
        "UPDATE thought_fts SET body = ? WHERE thought_id = ?", ("outdated leftover", thought_id)
    )
    vault.conn.execute("DELETE FROM thoughts WHERE id = ?", (thought_id,))
    vault.conn.execute("DELETE FROM thought_embeddings WHERE thought_id = ?", (thought_id,))

    reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert _matches(vault.conn, "leftover") == set()
    assert _matches(vault.conn, "platypus") == {thought_id}
    _assert_one_fts_row_per_thought(vault.conn)


def test_incremental_reindex_refreshes_fts_after_a_body_edit_on_disk(vault: VaultStorage) -> None:
    thought = vault.capture(content="[Lesson] original aardvark wording", embedding=_embed("a"))
    edited_content = "[Lesson] revised pangolin wording"
    edited = thought.model_copy(
        update={
            "content": edited_content,
            "fingerprint": compute_fingerprint(edited_content),
            "updated_at": thought.updated_at + timedelta(seconds=10),
        }
    )
    write_thought(edited, base_dir=vault.thoughts_dir)

    report = reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert report.body_reindexed == 1
    assert _matches(vault.conn, "aardvark") == set()
    assert _matches(vault.conn, "pangolin") == {str(thought.id)}
    _assert_one_fts_row_per_thought(vault.conn)


def test_incremental_reindex_refreshes_fts_after_a_tag_edit_on_disk(vault: VaultStorage) -> None:
    thought = vault.capture(content="[Lesson] tags edited by hand", embedding=_embed("a"))
    edited = thought.model_copy(
        update={"tags": ["marsupial"], "updated_at": thought.updated_at + timedelta(seconds=10)}
    )
    write_thought(edited, base_dir=vault.thoughts_dir)

    report = reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert report.metadata_reindexed == 1
    assert _matches(vault.conn, "tags:marsupial") == {str(thought.id)}


def test_remove_orphans_removes_fts_rows(vault: VaultStorage) -> None:
    keep = vault.capture(content="[Lesson] file still present", embedding=_embed("a"))
    orphan = vault.capture(content="[Lesson] file went missing", embedding=_embed("b"))
    orphan.file_path.unlink()

    report = reindex_vault(vault, mode=ReindexMode.REMOVE_ORPHANS)

    assert report.orphans_removed == 1
    assert _fts_ids(vault.conn) == {str(keep.id)}
    _assert_one_fts_row_per_thought(vault.conn)


# === incremental reindex repairs the keyword index ===


def test_incremental_reindex_adds_a_missing_keyword_row(vault: VaultStorage) -> None:
    thought = vault.capture(
        content="[Lesson] heron lost its keyword row", tags=["infra"], embedding=_embed("a")
    )
    vault.conn.execute("DELETE FROM thought_fts WHERE thought_id = ?", (str(thought.id),))

    report = reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert (report.fts_rows_added, report.fts_rows_removed) == (1, 0)
    assert _matches(vault.conn, "heron") == {str(thought.id)}
    assert _matches(vault.conn, "tags:infra") == {str(thought.id)}
    _assert_one_fts_row_per_thought(vault.conn)


def test_incremental_reindex_removes_keyword_rows_that_belong_to_no_thought(
    vault: VaultStorage,
) -> None:
    thought = vault.capture(content="[Lesson] the only thought", embedding=_embed("a"))
    vault.conn.execute(
        "INSERT INTO thought_fts(thought_id, prefix, tags, body) VALUES (?, ?, ?, ?)",
        (str(uuid4()), "Lesson", "", "stray row left by a deleted thought"),
    )

    report = reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert (report.fts_rows_added, report.fts_rows_removed) == (0, 1)
    assert _fts_ids(vault.conn) == {str(thought.id)}
    assert _matches(vault.conn, "stray") == set()


def test_incremental_reindex_repairs_drift_that_keeps_the_counts_equal(vault: VaultStorage) -> None:
    lost = vault.capture(content="[Lesson] lost its keyword row", embedding=_embed("a"))
    vault.capture(content="[Lesson] keeps its keyword row", embedding=_embed("b"))
    vault.conn.execute("DELETE FROM thought_fts WHERE thought_id = ?", (str(lost.id),))
    vault.conn.execute(
        "INSERT INTO thought_fts(thought_id, prefix, tags, body) VALUES (?, ?, ?, ?)",
        (str(uuid4()), "Lesson", "", "stray row left by a deleted thought"),
    )
    assert count_fts_rows(vault.conn) == 2  # as many as there are thoughts, so opening cannot tell

    report = reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert (report.fts_rows_added, report.fts_rows_removed) == (1, 1)
    _assert_one_fts_row_per_thought(vault.conn)


def test_incremental_reindex_has_nothing_to_repair_in_a_sound_index(vault: VaultStorage) -> None:
    vault.capture(content="[Lesson] sound", embedding=_embed("a"))

    report = reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert (report.fts_rows_added, report.fts_rows_removed) == (0, 0)


def test_a_keyword_row_restored_by_reindex_carries_the_tags_on_disk(vault: VaultStorage) -> None:
    thought = vault.capture(
        content="[Lesson] row lost and tags edited", tags=["old"], embedding=_embed("a")
    )
    vault.conn.execute("DELETE FROM thought_fts WHERE thought_id = ?", (str(thought.id),))
    edited = thought.model_copy(
        update={"tags": ["marsupial"], "updated_at": thought.updated_at + timedelta(seconds=10)}
    )
    write_thought(edited, base_dir=vault.thoughts_dir)

    report = reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_embed)

    assert (report.metadata_reindexed, report.fts_rows_added) == (1, 1)
    assert _matches(vault.conn, "tags:marsupial") == {str(thought.id)}
    assert _matches(vault.conn, "tags:old") == set()


# === bundle import and consolidation ===


def test_bundle_import_indexes_imported_thoughts(tmp_path: Path) -> None:
    source = _open_vault(tmp_path / "source")
    target = _open_vault(tmp_path / "target")
    try:
        source.capture(
            content="[Pattern] imported zebra thought",
            portability="portable",
            tags=["shared"],
            embedding=_embed("a"),
        )
        bundle = tmp_path / "bundle.tar.gz"
        BundleExporter(storage=source).export_to(bundle)

        result = BundleImporter(target=target).import_into(bundle)

        assert result.imported_count == 1
        imported_ids = {row[0] for row in target.conn.execute("SELECT id FROM thoughts")}
        assert _matches(target.conn, "zebra") == imported_ids
        assert _matches(target.conn, "tags:shared") == imported_ids
        _assert_one_fts_row_per_thought(target.conn)
    finally:
        source.close()
        target.close()


def test_consolidation_apply_keeps_fts_consistent(tmp_path: Path) -> None:
    now = datetime(2026, 6, 9, 12, 0, 0, tzinfo=UTC)
    vault_root = tmp_path / "consolidating"
    storage = VaultStorage(
        thoughts_dir=vault_root / "thoughts",
        index_db_path=vault_root / ".indexes" / "engram.db",
        embedding_dim=4,
        embedding_model_name="test-model",
        vault_name="test-vault",
    )
    try:
        first = storage.capture(
            content="[Lesson] near duplicate alpha",
            embedding=[1.0, 0.0, 0.0, 0.0],
            created_at=now - timedelta(days=5),
        )
        storage.capture(
            content="[Lesson] near duplicate beta",
            embedding=[1.0, 0.05, 0.0, 0.0],
            created_at=now - timedelta(days=4),
        )

        def load_content(thought_id: str) -> str:
            thought = storage.get_by_id(thought_id)
            assert thought is not None
            return thought.content

        def distill(members: list[tuple[str, str]], prefix: str) -> str:
            return f"[{prefix}] distilled: " + " + ".join(content for _, content in members)

        report = with_merge_drafts(
            generate_report(
                conn=storage.conn,
                vault_name="test-vault",
                configured_model="test-model",
                now=now,
                settings=ReportSettings(),
            ),
            load_content,
            distill,
        )
        state_dir = consolidate_state_dir(storage.index_db_path.parent)

        result = apply_report(
            storage=storage,
            report=report,
            report_path=state_dir / "report-test.json",
            archive_dir=vault_root / "archive",
            journal_dir=state_dir,
            embed_fn=lambda _content: [0.5, 0.5, 0.0, 0.0],
            now=now + timedelta(minutes=5),
            commit=False,
        )

        assert result.applied == 1
        merged_id = result.id_map[str(first.id)]
        assert _fts_ids(storage.conn) == {merged_id}
        assert _matches(storage.conn, "distilled") == {merged_id}
        assert _matches(storage.conn, "alpha") == {merged_id}
        _assert_one_fts_row_per_thought(storage.conn)
    finally:
        storage.close()
