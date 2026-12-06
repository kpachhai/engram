"""Indexing a collection: outside the folder, incremental, and kept to the folder's own text."""

from __future__ import annotations

import fcntl
import os
import sqlite3
from pathlib import Path

import pytest

from engram.collections import (
    SCHEMA_VERSION,
    default_index_path,
    index_collection,
    open_index_readonly,
    read_status,
)
from engram.collections import index as index_module
from engram.collections.index import glob_regex
from engram.config.models import CollectionConfig
from engram.errors import CollectionError


def _config(root: Path, tmp_path: Path, **fields: object) -> CollectionConfig:
    fields.setdefault("index_path", tmp_path / "cache" / "docs.db")
    return CollectionConfig.model_validate({"name": "docs", "path": root, **fields})


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "docs"
    (folder / "guides").mkdir(parents=True)
    (folder / "README.md").write_text("# Readme\n\nThe widget frobnicates.\n")
    (folder / "guides" / "setup.md").write_text("# Setup\n\nInstall the gizmo first.\n")
    (folder / "notes.txt").write_text("plain text about sprockets\n")
    return folder


def _paths(index: Path) -> list[str]:
    conn = open_index_readonly(index)
    assert conn is not None
    try:
        return [row[0] for row in conn.execute("SELECT path FROM files ORDER BY path")]
    finally:
        conn.close()


def test_a_first_run_indexes_every_matching_file(root: Path, tmp_path: Path) -> None:
    config = _config(root, tmp_path)

    report = index_collection(config, vault_paths=[])

    assert (report.added, report.updated, report.removed, report.unchanged) == (3, 0, 0, 0)
    assert report.files == 3
    assert report.chunks == 3
    assert report.rebuilt is True
    assert _paths(report.index_path) == ["README.md", "guides/setup.md", "notes.txt"]


def test_nothing_is_written_into_the_folder(root: Path, tmp_path: Path) -> None:
    before = sorted(p.relative_to(root) for p in root.rglob("*"))

    index_collection(_config(root, tmp_path), vault_paths=[])

    assert sorted(p.relative_to(root) for p in root.rglob("*")) == before


def test_a_second_run_rereads_only_what_changed(root: Path, tmp_path: Path) -> None:
    config = _config(root, tmp_path)
    index_collection(config, vault_paths=[])
    (root / "notes.txt").write_text("plain text about cogs, longer now\n")
    (root / "guides" / "setup.md").unlink()
    (root / "new.md").write_text("# New\n\nfresh\n")

    report = index_collection(config, vault_paths=[])

    assert (report.added, report.updated, report.removed, report.unchanged) == (1, 1, 1, 1)
    assert report.rebuilt is False
    assert _paths(report.index_path) == ["README.md", "new.md", "notes.txt"]
    conn = open_index_readonly(report.index_path)
    assert conn is not None
    try:
        texts = [row[0] for row in conn.execute("SELECT text FROM chunks WHERE path = 'notes.txt'")]
        orphans = conn.execute(
            "SELECT COUNT(*) FROM chunk_fts WHERE rowid NOT IN (SELECT id FROM chunks)"
        ).fetchone()[0]
    finally:
        conn.close()
    assert texts == ["plain text about cogs, longer now"]
    assert orphans == 0


def test_a_touched_file_with_the_same_bytes_is_not_rechunked(root: Path, tmp_path: Path) -> None:
    config = _config(root, tmp_path)
    first = index_collection(config, vault_paths=[])
    stat = (root / "README.md").stat()
    os.utime(root / "README.md", ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000_000))

    report = index_collection(config, vault_paths=[])

    assert (report.added, report.updated, report.unchanged) == (0, 0, 3)
    assert report.chunks == first.chunks


def test_an_unchanged_file_is_not_read_again(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Size and modification time decide; the file's bytes are read only when either moved.
    config = _config(root, tmp_path)
    index_collection(config, vault_paths=[])
    read: list[Path] = []
    original = index_module._read_text

    def counting(path: Path) -> tuple[str, str] | None:
        read.append(path)
        return original(path)

    monkeypatch.setattr(index_module, "_read_text", counting)
    (root / "notes.txt").write_text("plain text about cogs, longer now\n")

    report = index_collection(config, vault_paths=[])

    assert read == [root / "notes.txt"]
    assert (report.updated, report.unchanged) == (1, 2)


def test_full_rebuilds(root: Path, tmp_path: Path) -> None:
    config = _config(root, tmp_path)
    index_collection(config, vault_paths=[])

    report = index_collection(config, vault_paths=[], full=True)

    assert report.rebuilt is True
    assert (report.added, report.unchanged) == (3, 0)


def test_include_and_exclude_globs(root: Path, tmp_path: Path) -> None:
    config = _config(root, tmp_path, include=["**/*.md"], exclude=["guides/**"])

    report = index_collection(config, vault_paths=[])

    assert _paths(report.index_path) == ["README.md"]


def test_a_newly_excluded_file_is_removed(root: Path, tmp_path: Path) -> None:
    index_collection(_config(root, tmp_path), vault_paths=[])

    report = index_collection(_config(root, tmp_path, exclude=["*.txt"]), vault_paths=[])

    assert report.removed == 1
    assert _paths(report.index_path) == ["README.md", "guides/setup.md"]


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("**/*.md", "a.md", True),
        ("**/*.md", "x/y/a.md", True),
        ("*.md", "x/a.md", False),
        ("guides/**", "guides/a/b.md", True),
        ("guides/**", "guidesx/a.md", False),
        ("a?.txt", "ab.txt", True),
        ("a?.txt", "a/.txt", False),
        ("[x].md", "[x].md", True),
    ],
)
def test_glob_semantics(pattern: str, path: str, matches: bool) -> None:
    assert bool(glob_regex(pattern).match(path)) is matches


def test_symlinks_are_not_followed(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "secret"
    outside.mkdir()
    (outside / "key.md").write_text("private key material\n")
    (root / "linked-dir").symlink_to(outside)
    (root / "linked-file.md").symlink_to(outside / "key.md")

    report = index_collection(_config(root, tmp_path), vault_paths=[])

    assert report.skipped_links == 2
    assert all("linked" not in p for p in _paths(report.index_path))


def test_hidden_entries_are_skipped(root: Path, tmp_path: Path) -> None:
    (root / ".git").mkdir()
    (root / ".git" / "HEAD.md").write_text("ref\n")
    (root / ".draft.md").write_text("hidden\n")

    report = index_collection(_config(root, tmp_path), vault_paths=[])

    assert report.files == 3


def test_large_and_non_text_files_are_skipped_and_counted(root: Path, tmp_path: Path) -> None:
    (root / "big.md").write_text("x" * 2000)
    (root / "latin1.txt").write_bytes("caf\xe9\n".encode("latin-1"))
    (root / "nul.md").write_bytes(b"abc\x00def")

    report = index_collection(_config(root, tmp_path, max_file_bytes=1000), vault_paths=[])

    assert report.skipped_large == 1
    assert report.skipped_unreadable == 2
    assert report.files == 3


def test_a_file_that_becomes_unreadable_leaves_the_index(root: Path, tmp_path: Path) -> None:
    config = _config(root, tmp_path)
    index_collection(config, vault_paths=[])
    (root / "notes.txt").write_bytes(b"\xff\xfe broken now")

    report = index_collection(config, vault_paths=[])

    assert report.removed == 1
    assert "notes.txt" not in _paths(report.index_path)


def test_too_many_files_refuses_and_keeps_the_old_index(root: Path, tmp_path: Path) -> None:
    index_collection(_config(root, tmp_path), vault_paths=[])
    (root / "four.md").write_text("four\n")

    with pytest.raises(CollectionError, match="more than 3 files"):
        index_collection(_config(root, tmp_path, max_files=3), vault_paths=[])

    assert len(_paths(tmp_path / "cache" / "docs.db")) == 3


def test_a_missing_folder_is_refused(tmp_path: Path) -> None:
    with pytest.raises(CollectionError, match="not a directory"):
        index_collection(_config(tmp_path / "nope", tmp_path), vault_paths=[])


@pytest.mark.parametrize("where", ["same", "inside", "around"])
def test_a_folder_overlapping_a_vault_is_refused(root: Path, tmp_path: Path, where: str) -> None:
    vault = {"same": root, "inside": root / "guides", "around": tmp_path}[where]

    with pytest.raises(CollectionError, match="overlaps a vault"):
        index_collection(_config(root, tmp_path), vault_paths=[vault])

    assert not (tmp_path / "cache" / "docs.db").exists()


def test_a_symlinked_folder_overlapping_a_vault_is_refused(root: Path, tmp_path: Path) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(root)

    with pytest.raises(CollectionError, match="overlaps a vault"):
        index_collection(_config(alias, tmp_path), vault_paths=[root])


def test_an_index_inside_the_folder_is_refused(root: Path, tmp_path: Path) -> None:
    config = _config(root, tmp_path, index_path=root / ".cache" / "docs.db")

    with pytest.raises(CollectionError, match="inside the folder"):
        index_collection(config, vault_paths=[])

    assert not (root / ".cache").exists()


def test_a_busy_index_is_refused(root: Path, tmp_path: Path) -> None:
    config = _config(root, tmp_path)
    index = tmp_path / "cache" / "docs.db"
    index.parent.mkdir(parents=True)
    with index.with_name("docs.db.lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        with pytest.raises(CollectionError, match="being indexed"):
            index_collection(config, vault_paths=[])


def test_a_moved_folder_rebuilds(root: Path, tmp_path: Path) -> None:
    index_collection(_config(root, tmp_path), vault_paths=[])
    moved = tmp_path / "moved"
    root.rename(moved)

    report = index_collection(_config(moved, tmp_path), vault_paths=[])

    assert report.rebuilt is True
    assert report.added == 3


def test_status_records_root_version_and_time(root: Path, tmp_path: Path) -> None:
    report = index_collection(_config(root, tmp_path), vault_paths=[])
    conn = open_index_readonly(report.index_path)
    assert conn is not None
    try:
        status = read_status(conn)
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM files")
    finally:
        conn.close()

    assert status.root == str(root.resolve())
    assert status.schema_version == SCHEMA_VERSION
    assert status.indexed_at == report.indexed_at
    assert (status.files, status.chunks) == (3, 3)


def test_an_unbuilt_index_opens_as_none(tmp_path: Path) -> None:
    assert open_index_readonly(tmp_path / "missing.db") is None


def test_the_default_index_lives_in_the_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    assert default_index_path("docs") == tmp_path / "xdg" / "engram" / "collections" / "docs.db"

    monkeypatch.delenv("XDG_CACHE_HOME")
    assert (
        default_index_path("docs") == Path.home() / ".cache" / "engram" / "collections" / "docs.db"
    )


def test_the_index_file_is_private(root: Path, tmp_path: Path) -> None:
    report = index_collection(_config(root, tmp_path), vault_paths=[])

    assert report.index_path.stat().st_mode & 0o077 == 0


def test_the_search_connection_cannot_write(root: Path, tmp_path: Path) -> None:
    # Two layers: the file is opened read-only, and the connection is query-only. Turning
    # the second off must not be enough to write.
    report = index_collection(_config(root, tmp_path), vault_paths=[])
    conn = open_index_readonly(report.index_path)
    assert conn is not None
    try:
        assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("DELETE FROM files")
        conn.execute("PRAGMA query_only = OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM files")
    finally:
        conn.close()
    assert _paths(report.index_path) == ["README.md", "guides/setup.md", "notes.txt"]
