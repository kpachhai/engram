"""The ``collection_indexes`` doctor row (ADR 014): one row over every collection, or none."""

from __future__ import annotations

from pathlib import Path

import pytest

from engram.collections import index_collection
from engram.config.models import (
    DEFAULT_EMBEDDING_MODEL,
    CollectionConfig,
    EffectiveConfig,
    SyncConfig,
)
from engram.diagnostics.check_codes import ALL_COLLECTION_CHECK_CODES, COLLECTION_INDEXES
from engram.diagnostics.collections_checks import check_collection_indexes
from engram.diagnostics.doctor import CheckStatus, DoctorReport, run_diagnostics
from engram.storage.facade import VaultStorage
from tests.diagnostics.test_doctor import _DIM, _stub_factory


def _config(tmp_path: Path, collections: list[CollectionConfig]) -> EffectiveConfig:
    vault = tmp_path / "vault"
    (vault / "thoughts").mkdir(parents=True, exist_ok=True)
    (vault / ".indexes").mkdir(exist_ok=True)
    return EffectiveConfig(
        default_user="test-user",
        vault_path=vault,
        thoughts_dir=vault / "thoughts",
        index_dir=vault / ".indexes",
        embedding_model=DEFAULT_EMBEDDING_MODEL,
        vault_name="default",
        sync=SyncConfig(),
        collections=collections,
    )


def _collection(tmp_path: Path, name: str, *, path: Path | None = None) -> CollectionConfig:
    root = path if path is not None else tmp_path / "folders" / name
    root.mkdir(parents=True, exist_ok=True)
    (root / "a.md").write_text("# A\n\nwords\n")
    return CollectionConfig.model_validate(
        {"name": name, "path": root, "index_path": tmp_path / "cache" / f"{name}.db"}
    )


def _row(report: DoctorReport):
    rows = [check for check in report.checks if check.name == COLLECTION_INDEXES]
    assert len(rows) == 1
    return rows[0]


def test_the_code_is_registered() -> None:
    assert ALL_COLLECTION_CHECK_CODES == ("collection_indexes",)


def test_no_collection_adds_no_row(tmp_path: Path) -> None:
    report = DoctorReport()

    check_collection_indexes(report, _config(tmp_path, []))

    assert report.checks == []


def test_every_collection_indexed_is_ok(tmp_path: Path) -> None:
    docs, notes = _collection(tmp_path, "docs"), _collection(tmp_path, "notes")
    for collection in (docs, notes):
        index_collection(collection, vault_paths=[])
    report = DoctorReport()

    check_collection_indexes(report, _config(tmp_path, [docs, notes]))

    row = _row(report)
    assert row.status is CheckStatus.OK
    assert row.message == "2 collection(s) indexed and searchable"
    assert "docs: 1 files, 1 chunks" in (row.detail or "")


def test_an_unindexed_or_missing_folder_warns(tmp_path: Path) -> None:
    docs, notes = _collection(tmp_path, "docs"), _collection(tmp_path, "notes")
    gone = _collection(tmp_path, "gone")
    index_collection(docs, vault_paths=[])
    index_collection(gone, vault_paths=[])
    for child in gone.path.iterdir():
        child.unlink()
    gone.path.rmdir()
    report = DoctorReport()

    check_collection_indexes(report, _config(tmp_path, [docs, notes, gone]))

    row = _row(report)
    assert row.status is CheckStatus.WARN
    assert "2 of 3 collection(s) cannot be searched yet: notes, gone" in row.message
    assert "notes: not indexed yet" in (row.detail or "")
    assert "is not a directory" in (row.detail or "")


def test_a_collection_over_the_vault_fails(tmp_path: Path) -> None:
    config = _config(tmp_path, [])
    over = _collection(tmp_path, "over", path=config.vault_path)
    index_collection(over, vault_paths=[])
    report = DoctorReport()

    check_collection_indexes(report, config.model_copy(update={"collections": [over]}))

    row = _row(report)
    assert row.status is CheckStatus.FAIL
    assert "overlap a vault" in row.message


def test_run_diagnostics_reports_the_row(tmp_path: Path) -> None:
    docs = _collection(tmp_path, "docs")
    config = _config(tmp_path, [docs])
    VaultStorage(
        thoughts_dir=config.thoughts_dir,
        index_db_path=config.index_dir / "engram.db",
        embedding_dim=_DIM,
        embedding_model_name=DEFAULT_EMBEDDING_MODEL,
    ).close()

    report = run_diagnostics(config, embedder_factory=_stub_factory, skip_sync_checks=True)

    assert _row(report).status is CheckStatus.WARN
    assert "collection_checks_internal" not in {check.name for check in report.checks}


def test_a_raising_check_becomes_an_internal_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_args: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr("engram.diagnostics.collections_checks.check_collection_indexes", boom)
    config = _config(tmp_path, [])

    report = run_diagnostics(config, embedder_factory=_stub_factory, skip_sync_checks=True)

    internal = [c for c in report.checks if c.name == "collection_checks_internal"]
    assert len(internal) == 1
    assert internal[0].status is CheckStatus.FAIL
