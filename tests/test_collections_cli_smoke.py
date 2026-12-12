"""Hermetic CLI smoke for ``engram collections`` against the installed binary.

Every run sets HOME and XDG_CACHE_HOME to a short temporary directory, writes the per-user
config there, and passes ``--config`` for a temporary vault, so no run can read a real vault,
a real per-user config or a real collection index. The cases pin the wiring (the group is
registered, each subcommand reaches the library), the exit codes, and the two promises the
command line makes about a collection's folder: nothing is written into it, and its index
lives under the cache directory, readable by its owner alone.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_SECRET = "zqblockcollectionmarker"


def _engram_bin() -> str:
    binary = shutil.which("engram")
    if binary is None:
        pytest.skip("engram binary not on PATH; run `uv sync` then `uv pip install -e .`")
    return binary


@dataclass(frozen=True)
class Home:
    """A temporary HOME holding a vault, two folders and the per-user config."""

    root: Path

    @property
    def vault(self) -> Path:
        return self.root / "vault"

    @property
    def notes(self) -> Path:
        return self.root / "notes"

    @property
    def private(self) -> Path:
        return self.root / "private"

    @property
    def cache(self) -> Path:
        return self.root / ".cache"

    def write_user_config(self, collections: list[dict[str, Any]]) -> None:
        config_dir = self.root / ".config" / "engram"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.yaml").write_text(json.dumps({"collections": collections}))

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        inherited = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "XDG_"))}
        env = {
            **inherited,
            "HOME": str(self.root),
            "XDG_CACHE_HOME": str(self.cache),
            "COLUMNS": "200",
            "NO_COLOR": "1",
            "TERM": "dumb",
        }
        return subprocess.run(  # noqa: S603 - test-only, controlled args
            [
                _engram_bin(),
                "collections",
                *args,
                "--config",
                str(self.vault / "engram.config.yaml"),
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=60.0,
            env=env,
            stdin=subprocess.DEVNULL,
        )


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    """Every entry under ``root`` with its size and modification time, to prove no write."""
    entries: dict[str, tuple[int, int]] = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        entries[str(path.relative_to(root))] = (info.st_size, info.st_mtime_ns)
    entries["."] = (0, root.lstat().st_mtime_ns)
    return entries


@pytest.fixture
def home() -> Iterator[Home]:
    with tempfile.TemporaryDirectory(prefix="eng-coll-", dir="/tmp") as root:
        home = Home(Path(root))
        (home.vault / "thoughts").mkdir(parents=True)
        (home.vault / "engram.config.yaml").write_text("vault_name: primary\n")
        (home.notes / "work").mkdir(parents=True)
        (home.notes / "work" / "setup.md").write_text("# Setup\n\nInstall the gizmo with care.\n")
        (home.notes / "todo.txt").write_text("buy a new gizmo\n")
        home.private.mkdir()
        (home.private / "pay.md").write_text(f"# Pay\n\ngizmo {_SECRET}\n")
        yield home


@pytest.fixture
def configured(home: Home) -> Home:
    home.write_user_config(
        [
            {"name": "notes", "path": str(home.notes), "contexts": {"work": "work notes"}},
            {"name": "private", "path": str(home.private), "portability": "block"},
        ]
    )
    return home


def test_the_group_is_registered(home: Home) -> None:
    result = subprocess.run(  # noqa: S603 - test-only, controlled args
        [_engram_bin(), "--help"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
        env={**os.environ, "HOME": str(home.root), "COLUMNS": "200", "NO_COLOR": "1"},
    )

    assert result.returncode == 0
    assert "collections" in result.stdout


def test_with_none_configured_list_says_so_and_the_others_refuse(home: Home) -> None:
    listed = home.run("list")
    indexed = home.run("index")
    searched = home.run("search", "gizmo")

    assert listed.returncode == 0
    assert "no collections are configured" in listed.stdout
    assert indexed.returncode == 2
    assert "no collections are configured" in indexed.stderr
    assert searched.returncode == 2


def test_index_then_search_and_the_folder_is_never_written(configured: Home) -> None:
    before = _snapshot(configured.notes)

    unindexed = configured.run("search", "gizmo", "-c", "notes")
    listed_before = json.loads(configured.run("list", "--json").stdout)
    indexed = configured.run("index", "notes")
    searched = configured.run("search", "gizmo", "-c", "notes")
    as_json = json.loads(configured.run("search", "gizmo", "-c", "notes", "--json").stdout)
    listed_after = json.loads(configured.run("list", "--json").stdout)

    assert unindexed.returncode == 1
    assert "engram collections index notes" in unindexed.stderr
    assert listed_before["collections"][0]["problem"].startswith("not indexed yet")
    assert indexed.returncode == 0, indexed.stderr
    assert "notes: 2 files, 2 chunks; 2 added" in indexed.stdout
    assert searched.returncode == 0, searched.stderr
    assert "notes  work/setup.md:1-3  (Setup)" in searched.stdout
    assert "[work notes]" in searched.stdout
    assert {hit["path"] for hit in as_json["results"]} == {"work/setup.md", "todo.txt"}
    notes_row = listed_after["collections"][0]
    assert (notes_row["files"], notes_row["chunks"], notes_row["problem"]) == (2, 2, None)
    assert _snapshot(configured.notes) == before
    index = configured.cache / "engram" / "collections" / "notes.db"
    assert stat.S_IMODE(index.stat().st_mode) == 0o600


def test_reindexing_rereads_only_what_changed(configured: Home) -> None:
    configured.run("index", "notes")
    (configured.notes / "todo.txt").write_text("buy two new gizmos\n")
    (configured.notes / "work" / "setup.md").unlink()

    again = configured.run("index", "notes")
    full = configured.run("index", "notes", "--full")

    assert again.returncode == 0, again.stderr
    assert "0 added, 1 updated, 1 removed" in again.stdout
    assert full.returncode == 0, full.stderr
    assert "built from nothing" in full.stdout


def test_the_command_line_shows_a_block_collection_a_model_never_sees(configured: Home) -> None:
    configured.run("index")

    searched = configured.run("search", "gizmo", "-c", "private", "--json")

    hit = json.loads(searched.stdout)["results"][0]
    assert hit["withheld"] is False
    assert _SECRET in hit["text"]


def test_a_collection_over_the_vault_is_neither_indexed_nor_searched(home: Home) -> None:
    # The vault is served by --config and is not on the per-user list, so the config load
    # cannot see the overlap; both commands must.
    home.write_user_config([{"name": "everything", "path": str(home.root)}])

    indexed = home.run("index")
    searched = home.run("search", "gizmo")

    assert indexed.returncode == 1
    assert "overlaps a vault" in indexed.stderr
    assert not (home.cache / "engram" / "collections" / "everything.db").exists()
    assert searched.returncode == 1
    assert "overlaps a vault" in searched.stderr


def test_bad_arguments_exit_2(configured: Home) -> None:
    unknown = configured.run("index", "nope")
    bad_k = configured.run("search", "gizmo", "-k", "0")

    assert unknown.returncode == 2
    assert "unknown collection(s): nope; known: notes, private" in unknown.stderr
    assert bad_k.returncode == 2
    assert "-k must be between 1 and 50" in bad_k.stderr


def test_one_collection_failing_does_not_stop_the_others(configured: Home) -> None:
    shutil.rmtree(configured.private)

    indexed = configured.run("index")

    assert indexed.returncode == 1
    assert "notes: 2 files" in indexed.stdout
    assert "private:" in indexed.stderr
    assert "1 of 2 collection(s) not indexed" in indexed.stderr
