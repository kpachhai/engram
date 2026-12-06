"""Hermetic CLI smoke for ``engram import-memory-graph`` against the installed binary.

The importer's tests cover the mapping; this drives the real binary so the Typer
registration, the argument plumbing, the refusals and the exit codes are exercised too.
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
def vault_home() -> Iterator[tuple[Path, Path]]:
    with tempfile.TemporaryDirectory(prefix="eng-smk-mg-", dir="/tmp") as root:
        home = Path(root)
        vault = home / "vault"
        (vault / "thoughts").mkdir(parents=True)
        (vault / ".indexes").mkdir(parents=True)
        friend = home / "friend"
        (friend / "thoughts").mkdir(parents=True)
        (friend / ".indexes").mkdir(parents=True)
        cfg_dir = home / ".config" / "engram"
        cfg_dir.mkdir(parents=True)
        (cfg_dir / "config.yaml").write_text(
            f"default_user: engram-test\nvaults:\n  - name: vault\n    path: {vault}\n"
            f"    role: primary\n  - name: friend\n    path: {friend}\n"
            "    role: read-only\n",
            encoding="utf-8",
        )
        yield home, vault


def _run(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "HOME": str(home), "COLUMNS": "200", "NO_COLOR": "1", "TERM": "dumb"}
    return subprocess.run(  # noqa: S603 - test-only, controlled args
        [_engram_bin(), "import-memory-graph", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
        env=env,
    )


def _memory_file(home: Path) -> Path:
    path = home / "memory.jsonl"
    lines = [
        {"type": "entity", "name": "Ada", "entityType": "person", "observations": ["Tea"]},
        {"type": "entity", "name": "Engine", "entityType": "project", "observations": []},
        {"type": "relation", "from": "Ada", "to": "Engine", "relationType": "works_on"},
    ]
    path.write_text(
        "\n".join(json.dumps(line) for line in lines) + "\nnot json\n", encoding="utf-8"
    )
    return path


def _imported(vault: Path) -> list[tuple[str, str]]:
    storage = VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        vault_name="vault",
    )
    try:
        rows = storage.conn.execute(
            "SELECT legacy_id, portability FROM thoughts ORDER BY legacy_id"
        ).fetchall()
    finally:
        storage.close()
    return [(str(row[0]), str(row[1])) for row in rows]


def test_import_writes_thoughts_and_a_second_run_changes_nothing(
    vault_home: tuple[Path, Path],
) -> None:
    home, vault = vault_home
    memory = _memory_file(home)

    first = _run(home, str(memory))

    assert first.returncode == 0, first.stderr
    assert "2 entities; wrote 2 new, 0 updated, 0 unchanged" in first.stdout
    assert "links: 1 new" in first.stdout
    assert "skipped 1 malformed lines: 4" in first.stdout
    assert _imported(vault) == [("Ada", "sensitive"), ("Engine", "sensitive")]

    second = _run(home, str(memory))

    assert second.returncode == 0, second.stderr
    assert "wrote 0 new, 0 updated, 2 unchanged" in second.stdout
    assert "links: 0 new, 1 already there" in second.stdout


def test_dry_run_writes_nothing(vault_home: tuple[Path, Path]) -> None:
    home, vault = vault_home

    result = _run(home, str(_memory_file(home)), "--dry-run", "--portability", "portable")

    assert result.returncode == 0, result.stderr
    assert "would write 2 new" in result.stdout
    assert list((vault / "thoughts").rglob("*.md")) == []


@pytest.mark.parametrize(
    ("args", "code", "needle"),
    [
        pytest.param(["missing.jsonl"], 2, "no such file", id="missing-file"),
        pytest.param(["{memory}", "--portability", "secret"], 2, "--portability", id="tier"),
        pytest.param(["{memory}", "--vault", "friend"], 2, "read-only", id="read-only"),
        pytest.param(["{empty}"], 1, "no entity or relation lines", id="empty-file"),
    ],
)
def test_refusals(vault_home: tuple[Path, Path], args: list[str], code: int, needle: str) -> None:
    home, vault = vault_home
    memory = _memory_file(home)
    empty = home / "empty.jsonl"
    empty.write_text("\n\n", encoding="utf-8")
    filled = [
        arg.format(memory=memory, empty=empty)
        if "{" in arg
        else str(home / arg)
        if arg.endswith(".jsonl")
        else arg
        for arg in args
    ]

    result = _run(home, *filled)

    assert result.returncode == code, result.stdout + result.stderr
    assert needle in result.stderr
    assert list((vault / "thoughts").rglob("*.md")) == []
