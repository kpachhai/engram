"""The ``optional_tools`` doctor row: an optional tool this machine used that 2.0 left off."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from engram.config.models import (
    DEFAULT_EMBEDDING_MODEL,
    CollectionConfig,
    EffectiveConfig,
    McpConfig,
    SyncConfig,
)
from engram.diagnostics.check_codes import OPTIONAL_TOOLS
from engram.diagnostics.doctor import CheckResult, CheckStatus, run_diagnostics
from engram.memfiles import MemoryFileStore
from engram.storage.facade import VaultStorage
from tests.diagnostics.test_doctor import _DIM, _stub_factory


def _rows(
    tmp_path: Path, *, mcp: dict[str, Any], memory_file: bool, collection: bool
) -> list[CheckResult]:
    vault = tmp_path / "vault"
    config = EffectiveConfig(
        default_user="test-user",
        vault_path=vault,
        thoughts_dir=vault / "thoughts",
        index_dir=vault / ".indexes",
        embedding_model=DEFAULT_EMBEDDING_MODEL,
        vault_name="default",
        sync=SyncConfig(),
        mcp=McpConfig.model_validate(mcp),
        collections=[CollectionConfig(name="docs", path=tmp_path / "docs")] if collection else [],
    )
    storage = VaultStorage(
        thoughts_dir=config.thoughts_dir,
        index_db_path=config.index_dir / "engram.db",
        embedding_dim=_DIM,
        embedding_model_name=DEFAULT_EMBEDDING_MODEL,
    )
    if memory_file:
        store = MemoryFileStore(storage)
        store.run(lambda: store.plan_create("/memories/seats.md", "Aisle seats\n"))
    storage.close()
    report = run_diagnostics(config, embedder_factory=_stub_factory, skip_sync_checks=True)
    return [check for check in report.checks if check.name == OPTIONAL_TOOLS]


def test_the_code_is_stable() -> None:
    assert OPTIONAL_TOOLS == "optional_tools"


def test_no_row_when_neither_store_is_in_use(tmp_path: Path) -> None:
    assert _rows(tmp_path, mcp={}, memory_file=False, collection=False) == []


@pytest.mark.parametrize(
    ("memory_file", "collection", "named", "unnamed"),
    [
        (True, False, "mcp.serve_memory_files", "mcp.serve_search_collections"),
        (False, True, "mcp.serve_search_collections", "mcp.serve_memory_files"),
    ],
)
def test_a_store_in_use_with_its_flag_unset_warns(
    tmp_path: Path, memory_file: bool, collection: bool, named: str, unnamed: str
) -> None:
    (row,) = _rows(tmp_path, mcp={}, memory_file=memory_file, collection=collection)

    assert row.status is CheckStatus.WARN
    assert named in row.message
    assert unnamed not in row.message
    assert "\n" not in row.message


@pytest.mark.parametrize("value", [True, False])
def test_a_flag_set_either_way_is_an_answer_and_adds_no_row(tmp_path: Path, value: bool) -> None:
    flags = {"serve_memory_files": value, "serve_search_collections": value}
    assert _rows(tmp_path, mcp=flags, memory_file=True, collection=True) == []


def test_both_flags_are_named_in_one_row(tmp_path: Path) -> None:
    (row,) = _rows(tmp_path, mcp={}, memory_file=True, collection=True)

    assert "mcp.serve_memory_files" in row.message
    assert "mcp.serve_search_collections" in row.message
