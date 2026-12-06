"""Tests for the ``engram reindex`` CLI (Typer runner level)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from uuid import uuid4

import yaml  # type: ignore[import-untyped]
from typer.testing import CliRunner

from engram.cli import app
from engram.diagnostics import check_codes
from engram.diagnostics.doctor import CheckStatus, DoctorReport, _check_fts_index_consistency
from engram.storage.facade import VaultStorage
from engram.storage.sqlite import ENGRAM_SCHEMA_VERSION, get_user_version, open_connection_readonly
from engram.storage.sqlite_queries import count_fts_rows, count_thought_rows

runner = CliRunner()

_DIM = 384
_MODEL = "BAAI/bge-small-en-v1.5"


def _setup_vault_with_keyword_drift(tmp_path: Path) -> Path:
    """Vault whose keyword index lost one row and holds a stray one.

    The counts still match the thoughts, so only a check by thought id sees the
    drift; the reindex walk repairs it. Nothing here needs the embedding model: no
    thought is new or edited, so the reindex embeds nothing.
    """
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "engram.config.yaml").write_text(
        yaml.safe_dump({"vault_name": "primary", "thoughts_dir": str(vault / "thoughts")})
    )
    vector = [0.0] * _DIM
    vector[0] = 1.0
    storage = VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        embedding_model_name=_MODEL,
        vault_name="primary",
    )
    try:
        lost = storage.capture(content="[Lesson] loses its keyword row", embedding=vector)
        storage.capture(content="[Lesson] keeps its keyword row", embedding=vector)
        storage.conn.execute("DELETE FROM thought_fts WHERE thought_id = ?", (str(lost.id),))
        storage.conn.execute(
            "INSERT INTO thought_fts(thought_id, prefix, tags, body) VALUES (?, ?, ?, ?)",
            (str(uuid4()), "Lesson", "", "stray row left by a deleted thought"),
        )
    finally:
        storage.close()
    return vault


def test_reindex_reports_the_keyword_rows_it_repaired(tmp_path: Path):
    vault = _setup_vault_with_keyword_drift(tmp_path)
    args = ["reindex", "--config", str(vault / "engram.config.yaml")]

    first = runner.invoke(app, args)

    assert first.exit_code == 0, first.output
    assert "fts_rows_added: 1" in first.output
    assert "fts_rows_removed: 1" in first.output

    second = runner.invoke(app, args)

    assert second.exit_code == 0, second.output
    assert "fts_rows" not in second.output  # nothing left to repair, so nothing to report


def _open_vault_storage(vault: Path) -> VaultStorage:
    return VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        embedding_model_name=_MODEL,
        vault_name="primary",
    )


def _row_counts_on_disk(vault: Path) -> tuple[int, int]:
    """``(keyword rows, thought rows)`` read without opening the vault for writing."""
    connection = open_connection_readonly(vault / ".indexes" / "engram.db")
    try:
        return count_fts_rows(connection), count_thought_rows(connection)
    finally:
        connection.close()


def _keyword_check(storage: VaultStorage):
    report = DoctorReport()
    _check_fts_index_consistency(report, storage)
    return next(row for row in report.checks if row.name == check_codes.FTS_INDEX_CONSISTENCY)


def test_reindex_says_to_commit_the_link_files_it_rewrote(tmp_path: Path, monkeypatch) -> None:
    import engram.cli.reindex as reindex_cli
    from engram.storage.reindex import ReindexMode, ReindexReport

    def _report_two_repointed(*_args: object, **_kwargs: object) -> ReindexReport:
        return ReindexReport(mode=ReindexMode.INCREMENTAL, links_repointed=2)

    vault, _first_id = _setup_sound_vault(tmp_path)
    monkeypatch.setattr(reindex_cli, "reindex_vault", _report_two_repointed)
    result = runner.invoke(app, ["reindex", "--config", str(vault / "engram.config.yaml")])

    assert result.exit_code == 0, result.output
    assert "links_repointed: 2" in result.output
    assert "commit" in result.output


def _setup_sound_vault(tmp_path: Path) -> tuple[Path, str]:
    """A vault whose keyword index is in step; returns it and the id of its first thought."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "engram.config.yaml").write_text(
        yaml.safe_dump({"vault_name": "primary", "thoughts_dir": str(vault / "thoughts")})
    )
    vector = [0.0] * _DIM
    vector[0] = 1.0
    storage = _open_vault_storage(vault)
    try:
        first = storage.capture(content="[Lesson] duplicated marker row", embedding=vector)
        storage.capture(content="[Lesson] another thought", embedding=vector)
    finally:
        storage.close()
    return vault, str(first.id)


def test_reindex_clears_a_duplicated_keyword_row(tmp_path: Path):
    """A second keyword row for one thought makes the counts differ, so the doctor warns and
    names ``engram reindex``; the incremental pass gives the thought exactly one row again."""
    vault, duplicated = _setup_sound_vault(tmp_path)
    storage = _open_vault_storage(vault)
    try:
        storage.conn.execute(
            "INSERT INTO thought_fts(thought_id, prefix, tags, body) VALUES (?, ?, ?, ?)",
            (duplicated, "Lesson", "", "[Lesson] duplicated marker row"),
        )
        hits, _ = storage.search(query_embedding=None, query_text="marker", mode="keyword", k=10)
        assert [str(hit.id) for hit in hits].count(duplicated) == 2  # the symptom
        before = _keyword_check(storage)
    finally:
        storage.close()

    assert before.status is CheckStatus.WARN
    assert "engram reindex" in before.message
    assert "--full" not in before.message
    assert _row_counts_on_disk(vault) == (3, 2)  # the duplicate persisted; nothing repaired it

    result = runner.invoke(app, ["reindex", "--config", str(vault / "engram.config.yaml")])

    assert result.exit_code == 0, result.output
    assert "fts_rows_added: 1" in result.output
    assert _row_counts_on_disk(vault) == (2, 2)
    storage = _open_vault_storage(vault)
    try:
        assert _keyword_check(storage).status is CheckStatus.OK
        hits, _ = storage.search(query_embedding=None, query_text="marker", mode="keyword", k=10)
        assert [str(hit.id) for hit in hits].count(duplicated) == 1
    finally:
        storage.close()


def test_reindex_full_rebuilds_an_index_built_with_another_schema_version(
    tmp_path: Path, monkeypatch
) -> None:
    """Every other command refuses the index and names ``engram reindex --full``; that
    command deletes the file and builds a current one from the markdown."""
    import engram.cli.reindex as reindex_cli

    class _UnitEmbedder:
        dimension = _DIM

        def __init__(self, **_kwargs: object) -> None:
            pass

        def embed(self, _text: str) -> list[float]:
            vector = [0.0] * _DIM
            vector[0] = 1.0
            return vector

    vault, first_id = _setup_sound_vault(tmp_path)
    db_path = vault / ".indexes" / "engram.db"
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA user_version = 1")
    connection.close()
    config_args = ["--config", str(vault / "engram.config.yaml")]
    monkeypatch.setattr(reindex_cli, "FastEmbedProvider", _UnitEmbedder)

    refused = runner.invoke(app, ["reindex", *config_args])

    assert refused.exit_code == 2
    assert "engram reindex --full" in refused.output

    rebuilt = runner.invoke(app, ["reindex", "--full", *config_args])

    assert rebuilt.exit_code == 0, rebuilt.output
    assert "inserted: 2" in rebuilt.output
    storage = _open_vault_storage(vault)
    try:
        assert get_user_version(storage.conn) == ENGRAM_SCHEMA_VERSION
        assert storage.get_by_id(first_id) is not None
    finally:
        storage.close()
