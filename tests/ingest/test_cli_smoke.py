"""Hermetic smoke of ``engram ingest`` against the installed binary.

These catch wiring the in-process tests cannot: that the command is registered, that its
help and usage errors reach the terminal, and that a dry run converts a real file in a
fresh process with the network guard watching.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.ingest.samples import MARKER, SAMPLES


def _engram_bin() -> str:
    binary = shutil.which("engram")
    if binary is None:
        pytest.skip("engram binary not on PATH; run `uv sync` then `uv pip install -e .`")
    return binary


def _run(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update({"HOME": str(home), "COLUMNS": "200", "NO_COLOR": "1", "TERM": "dumb"})
    env.pop("XDG_CONFIG_HOME", None)
    env.pop("XDG_DATA_HOME", None)
    return subprocess.run(  # noqa: S603
        [_engram_bin(), "ingest", *args],
        env=env,
        cwd=home,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_help_names_the_options(tmp_path: Path) -> None:
    result = _run(tmp_path, "--help")
    assert result.returncode == 0, result.stderr
    for option in ("--inbox", "--dry-run", "--portability", "--download-voice-model"):
        assert option in result.stdout


def test_no_source_exits_2(tmp_path: Path) -> None:
    result = _run(tmp_path)
    assert result.returncode == 2
    assert "give at least one SOURCE" in result.stderr


def test_a_dry_run_converts_a_docx_in_a_fresh_process(tmp_path: Path) -> None:
    doc = tmp_path / "minutes.docx"
    doc.write_bytes(SAMPLES[".docx"]())
    result = _run(tmp_path, str(doc), "--dry-run", "--json")
    assert result.returncode == 0, result.stderr
    [row] = json.loads(result.stdout)
    assert row["status"] == "dry-run"
    assert row["source_ref"].startswith("minutes.docx#sha256=")
    assert any(MARKER in part for part in row["parts"])


def test_a_corrupt_file_exits_1_and_stores_nothing(tmp_path: Path) -> None:
    bad = tmp_path / "broken.pdf"
    bad.write_bytes(b"%PDF-1.4 not really")
    result = _run(tmp_path, str(bad), "--dry-run")
    assert result.returncode == 1
    assert "failed    " in result.stdout
