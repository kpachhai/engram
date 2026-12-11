"""Hermetic CLI smoke for ``engram init`` writing the per-user config.

A first ``engram init`` on a machine with no per-user config writes one that mounts the
new vault as primary, so ``engram doctor`` finds the vault with no hand edit. A second
``engram init`` leaves that file unchanged. Each run spawns the installed binary under a
temp HOME, so the real per-user config is never read or written.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest


def _engram_bin() -> str:
    binary = shutil.which("engram")
    if binary is None:
        pytest.skip("engram binary not on PATH; run `uv sync` then `uv pip install -e .`")
    return binary


@pytest.fixture
def root() -> Iterator[str]:
    with tempfile.TemporaryDirectory(prefix="eng-init-", dir="/tmp") as folder:
        yield folder


def _env(home: str) -> dict[str, str]:
    return {**os.environ, "HOME": home, "COLUMNS": "200", "NO_COLOR": "1", "TERM": "dumb"}


def _run(command: list[str], home: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - test-controlled args, list form
        command,
        capture_output=True,
        text=True,
        check=False,
        timeout=120.0,
        env=_env(home),
    )


def test_init_then_doctor_mounts_the_new_vault_with_no_hand_edit(root: str) -> None:
    init = _run([_engram_bin(), "init", f"{root}/vault"], root)
    assert init.returncode == 0, init.stderr
    assert (Path(root) / ".config" / "engram" / "config.yaml").is_file()

    doctor = _run([_engram_bin(), "doctor"], root)
    assert doctor.returncode != 2, doctor.stdout + doctor.stderr
    vault = Path(root).resolve() / "vault"
    expected = f"thoughts_dir: readable+writable at {vault / 'thoughts'}"
    assert any(
        line.lstrip().startswith("[OK") and expected in line for line in doctor.stdout.splitlines()
    ), doctor.stdout


def test_a_second_init_leaves_the_config_unchanged(root: str) -> None:
    first = _run([_engram_bin(), "init", f"{root}/vault-a"], root)
    assert first.returncode == 0, first.stderr
    config_file = Path(root) / ".config" / "engram" / "config.yaml"
    before = config_file.read_bytes()

    second = _run([_engram_bin(), "init", f"{root}/vault-b"], root)
    assert second.returncode == 0, second.stderr
    assert config_file.read_bytes() == before
    assert "already exists" in second.stdout


def test_module_form_matches_the_binary(root: str) -> None:
    binary = _run([_engram_bin(), "init", "--help"], root)
    module = _run([sys.executable, "-m", "engram", "init", "--help"], root)
    assert "--no-user-config" in binary.stdout
    assert "--no-user-config" in module.stdout
