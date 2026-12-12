"""Hermetic CLI smoke for how ``engram doctor`` treats the vault config.

engram calls no model and has no ``llm:`` setting, so a config carrying one is refused
with exit 2 and a message naming the key, rather than loaded with the block ignored. A
clean config runs every row without a model-provider row. Both halves are wiring, which
only a run of the installed binary can catch.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

_BASE_CONFIG = """\
vault_name: doctor-smoke
sync:
  disabled: true
  auto_pull_on_startup: false
"""

_LLM_BLOCK = """\
llm:
  provider: openai_compatible
  base_url: http://untrusted.example.invalid/v1
  daily_cost_cap_usd: 1.0
"""


def _engram_bin() -> str:
    binary = shutil.which("engram")
    if binary is None:
        pytest.skip("engram binary not on PATH; run `uv sync` then `uv pip install -e .`")
    return binary


@pytest.fixture
def make_vault() -> Iterator[Callable[[str], Path]]:
    with tempfile.TemporaryDirectory(prefix="eng-doc-", dir="/tmp") as root:

        def _make(config: str) -> Path:
            vault = Path(root) / "vault"
            (vault / "thoughts").mkdir(parents=True, exist_ok=True)
            (vault / ".indexes").mkdir(parents=True, exist_ok=True)
            (vault / "engram.config.yaml").write_text(config, encoding="utf-8")
            return vault

        yield _make


def _run_doctor(vault: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixture-controlled paths
        [_engram_bin(), "doctor", "--config", str(vault / "engram.config.yaml")],
        capture_output=True,
        text=True,
        check=False,
        timeout=120.0,
        env={
            **os.environ,
            "HOME": str(vault.parent),
            "COLUMNS": "200",
            "NO_COLOR": "1",
            "TERM": "dumb",
        },
    )


def test_a_config_with_an_llm_block_is_refused(make_vault: Callable[[str], Path]) -> None:
    result = _run_doctor(make_vault(_BASE_CONFIG + _LLM_BLOCK))
    assert result.returncode == 2, f"{result.stdout}\n{result.stderr}"
    assert "llm" in result.stderr


def test_a_clean_config_runs_with_no_model_rows(make_vault: Callable[[str], Path]) -> None:
    result = _run_doctor(make_vault(_BASE_CONFIG))
    assert result.returncode != 2, f"doctor failed outright:\n{result.stdout}\n{result.stderr}"
    lines = result.stdout.splitlines()
    assert any("[OK" in line for line in lines), lines
    assert not [line for line in lines if "llm_" in line]
