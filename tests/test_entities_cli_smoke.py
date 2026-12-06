"""Hermetic CLI smoke for ``engram entities`` against the installed binary.

Every run sets HOME to a short temporary directory and passes ``--config`` for a temporary
vault, so no run can read a real vault or per-user config.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from engram.storage.facade import VaultStorage


def _engram_bin() -> str:
    binary = shutil.which("engram")
    if binary is None:
        pytest.skip("engram binary not on PATH; run `uv sync` then `uv pip install -e .`")
    return binary


@pytest.fixture
def vault() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="eng-ent-", dir="/tmp") as root:
        home = Path(root)
        vault_dir = home / "vault"
        (vault_dir / "thoughts").mkdir(parents=True)
        (vault_dir / "engram.config.yaml").write_text("vault_name: primary\n", encoding="utf-8")
        storage = VaultStorage(
            thoughts_dir=vault_dir / "thoughts",
            index_db_path=vault_dir / ".indexes" / "engram.db",
            vault_name="primary",
        )
        try:
            storage.capture(content="[Note] gasket order for the mill", entities=["Mill"])
            storage.capture(
                content="[Note] zqblock mill payroll", portability="block", entities=["Mill"]
            )
        finally:
            storage.close()
        yield vault_dir


def _entities(vault: Path, *args: str) -> subprocess.CompletedProcess[str]:
    inherited = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env = {**inherited, "HOME": str(vault.parent), "COLUMNS": "200", "NO_COLOR": "1"}
    return subprocess.run(  # noqa: S603
        [_engram_bin(), "entities", *args, "--config", str(vault / "engram.config.yaml")],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )


def test_help_names_the_command() -> None:
    result = subprocess.run(  # noqa: S603
        [_engram_bin(), "entities", "--help"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--include-sensitive" in result.stdout


def test_the_binary_lists_entities_and_the_thoughts_naming_one(vault: Path) -> None:
    listed = _entities(vault, "--json")
    assert listed.returncode == 0, listed.stderr
    assert json.loads(listed.stdout) == [{"entity": "Mill", "thoughts": 1}]
    named = _entities(vault, "mill")
    assert named.returncode == 0, named.stderr
    assert "[Note] gasket order for the mill" in named.stdout
    assert "zqblock" not in named.stdout


def test_the_binary_exits_2_on_a_blank_name(vault: Path) -> None:
    result = _entities(vault, "  ")
    assert result.returncode == 2
    assert "the entity name is blank" in result.stderr
