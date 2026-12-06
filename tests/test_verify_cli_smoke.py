"""Hermetic CLI smoke for ``engram verify`` against the installed binary.

The handler tests cover what ``VaultStorage.verify`` records; this drives the real binary
so the Typer registration, the argument plumbing and the exit codes are exercised too.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from engram.storage.facade import VaultStorage
from engram.storage.markdown import read_thought_file


def _engram_bin() -> str:
    binary = shutil.which("engram")
    if binary is None:
        pytest.skip("engram binary not on PATH; run `uv sync` then `uv pip install -e .`")
    return binary


@pytest.fixture
def vault_home() -> Iterator[tuple[Path, Path]]:
    with tempfile.TemporaryDirectory(prefix="eng-smk-vf-", dir="/tmp") as root:
        home = Path(root)
        vault = home / "vault"
        (vault / "thoughts").mkdir(parents=True)
        (vault / ".indexes").mkdir(parents=True)
        cfg_dir = home / ".config" / "engram"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "config.yaml").write_text(
            f"default_user: engram-test\nvaults:\n  - name: vault\n    path: {vault}\n"
            "    role: primary\n",
            encoding="utf-8",
        )
        yield home, vault


def _run(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(home), "COLUMNS": "200", "NO_COLOR": "1", "TERM": "dumb"}
    return subprocess.run(  # noqa: S603 - test-only, controlled args
        [_engram_bin(), "verify", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
        env=env,
    )


def _capture(vault: Path, content: str, extra: dict[str, object]) -> tuple[str, Path]:
    storage = VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        vault_name="vault",
    )
    try:
        thought = storage.capture(content=content, extra_frontmatter=extra)
    finally:
        storage.close()
    assert thought.file_path is not None
    return str(thought.id), thought.file_path


def test_verify_bumps_checked_at_and_clears_a_due_recheck(
    vault_home: tuple[Path, Path],
) -> None:
    home, vault = vault_home
    thought_id, path = _capture(
        vault,
        "[Decision] keep sqlite",
        {
            "sources": [
                {
                    "ref": "https://example.org/a",
                    "kind": "url",
                    "checked_at": "2020-01-01T00:00:00Z",
                }
            ],
            "recheck_after": "2020-06-01",
            "status": "active",
        },
    )
    before = path.read_text(encoding="utf-8")

    result = _run(home, thought_id, "--add", "file=notes/bench.md")

    assert result.returncode == 0, result.stderr
    assert f"Verified {thought_id}" in result.stdout
    assert "freshness: sourced" in result.stdout
    read = read_thought_file(path)
    assert read is not None
    assert read.thought is not None
    thought = read.thought
    assert thought.sources is not None
    assert [s.ref for s in thought.sources] == ["https://example.org/a", "notes/bench.md"]
    assert all(s.checked_at is not None and s.checked_at.year > 2020 for s in thought.sources)
    assert thought.recheck_after is None
    assert "recheck_after" not in path.read_text(encoding="utf-8")
    assert thought.status == "active"
    assert before.split("---", 2)[2] == path.read_text(encoding="utf-8").split("---", 2)[2]


_SOURCED = {"sources": [{"ref": "https://example.org", "kind": "url"}]}


@pytest.mark.parametrize(
    ("extra", "args", "needle"),
    [
        pytest.param({}, ["--status", "revisit"], "Decision thoughts only", id="status-on-note"),
        pytest.param({}, ["--add", "web=x"], "KIND=REF", id="bad-kind"),
        pytest.param({}, ["--recheck-after", "soon"], "YYYY-MM-DD", id="bad-date"),
        pytest.param({}, [], "nothing to verify", id="nothing"),
        pytest.param(_SOURCED, ["--ref", "https://elsewhere"], "records no source", id="bad-ref"),
    ],
)
def test_verify_refuses_and_leaves_the_file_alone(
    vault_home: tuple[Path, Path], extra: dict[str, object], args: list[str], needle: str
) -> None:
    home, vault = vault_home
    thought_id, path = _capture(vault, "[Note] a claim", extra)
    before = path.read_text(encoding="utf-8")

    result = _run(home, thought_id, *args)

    assert result.returncode == 2, (result.stdout, result.stderr)
    assert needle in result.stderr
    assert path.read_text(encoding="utf-8") == before


def test_verify_refuses_a_malformed_id(vault_home: tuple[Path, Path]) -> None:
    result = _run(vault_home[0], "not-a-uuid")
    assert result.returncode == 2
    assert "invalid UUID" in result.stderr


def test_verify_reports_an_unknown_id_as_not_found(vault_home: tuple[Path, Path]) -> None:
    home, _ = vault_home
    result = _run(home, "00000000-0000-7000-8000-000000000000")
    assert result.returncode == 1
    assert "not found" in result.stderr
