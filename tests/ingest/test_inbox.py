"""The inbox reads only settled regular files directly inside it, and never a vault."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from engram.errors import IngestError
from engram.ingest.inbox import (
    FAILED_DIR,
    INGESTED_DIR,
    default_inbox_dir,
    pending_files,
    prepare_inbox,
    read_inbox_file,
    settle_file,
)

OLD = time.time() - 3600


def _file(folder: Path, name: str, body: bytes = b"text", *, mtime: float = OLD) -> Path:
    path = folder / name
    path.write_bytes(body)
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def inbox(tmp_path: Path) -> Path:
    return prepare_inbox(tmp_path / "inbox", vault_paths=[tmp_path / "vault"])


def test_prepare_creates_a_private_folder(inbox: Path) -> None:
    assert inbox.is_dir()
    assert inbox.stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("where", ["vault", "vault/inside", "."])
def test_prepare_refuses_any_overlap_with_a_vault(tmp_path: Path, where: str) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    target = tmp_path if where == "." else tmp_path / where
    with pytest.raises(IngestError, match="overlaps the vault"):
        prepare_inbox(target, vault_paths=[vault])


def test_prepare_refuses_a_symlink_into_a_vault(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    (vault / "thoughts").mkdir(parents=True)
    link = tmp_path / "inbox"
    link.symlink_to(vault / "thoughts")
    with pytest.raises(IngestError, match="overlaps"):
        prepare_inbox(link, vault_paths=[vault])


def test_prepare_refuses_a_file(tmp_path: Path) -> None:
    (tmp_path / "inbox").write_text("x")
    with pytest.raises(IngestError):
        prepare_inbox(tmp_path / "inbox", vault_paths=[])


def test_default_folder_is_under_the_data_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert default_inbox_dir() == tmp_path / "data" / "engram" / "inbox"


def test_pending_takes_only_settled_plain_files(inbox: Path, tmp_path: Path) -> None:
    _file(inbox, "b.pdf")
    _file(inbox, "a.md")
    _file(inbox, "fresh.md", mtime=time.time())
    _file(inbox, ".hidden.md")
    _file(inbox, "report.pdf.crdownload")
    _file(inbox, "draft.PART")
    (inbox / "sub").mkdir()
    _file(inbox / "sub", "nested.md")
    outside = _file(tmp_path, "secret.md")
    (inbox / "link.md").symlink_to(outside)
    (inbox / "dirlink").symlink_to(tmp_path)
    os.mkfifo(inbox / "pipe.md")
    names = [item.name for item in pending_files(inbox, settle_seconds=5)]
    assert names == ["a.md", "b.pdf"]


def test_settle_zero_takes_fresh_files(inbox: Path) -> None:
    _file(inbox, "fresh.md", mtime=time.time())
    assert [item.name for item in pending_files(inbox, settle_seconds=0)] == ["fresh.md"]


def test_read_never_follows_a_symlink(inbox: Path, tmp_path: Path) -> None:
    outside = _file(tmp_path, "secret.md", b"secret")
    (inbox / "link.md").symlink_to(outside)
    with pytest.raises(IngestError, match="never followed"):
        read_inbox_file(inbox, "link.md", max_bytes=100)


@pytest.mark.parametrize("name", ["../secret.md", "sub/x.md", "..", ".", "", "a\0b"])
def test_read_refuses_a_name_outside_the_folder(inbox: Path, name: str) -> None:
    with pytest.raises(IngestError):
        read_inbox_file(inbox, name, max_bytes=100)


def test_read_refuses_a_fifo_without_blocking(inbox: Path) -> None:
    os.mkfifo(inbox / "pipe.md")
    with pytest.raises(IngestError, match="not a regular file"):
        read_inbox_file(inbox, "pipe.md", max_bytes=100)


def test_read_refuses_a_directory_as_an_ingest_error(inbox: Path) -> None:
    (inbox / "folder.md").mkdir()
    with pytest.raises(IngestError, match="not a regular file"):
        read_inbox_file(inbox, "folder.md", max_bytes=100)


def test_read_enforces_the_cap(inbox: Path) -> None:
    _file(inbox, "big.md", b"x" * 101)
    with pytest.raises(IngestError, match="cap"):
        read_inbox_file(inbox, "big.md", max_bytes=100)
    assert read_inbox_file(inbox, "big.md", max_bytes=101) == b"x" * 101


def test_settle_moves_and_never_overwrites(inbox: Path) -> None:
    _file(inbox, "a.md", b"one")
    assert settle_file(inbox, "a.md", "ingested") == "a.md"
    _file(inbox, "a.md", b"two")
    second = settle_file(inbox, "a.md", "ingested")
    assert second != "a.md"
    assert second.startswith("a.")
    assert second.endswith(".md")
    assert (inbox / INGESTED_DIR / "a.md").read_bytes() == b"one"
    assert (inbox / INGESTED_DIR / second).read_bytes() == b"two"
    assert not (inbox / "a.md").exists()


def test_a_failure_leaves_a_note(inbox: Path) -> None:
    _file(inbox, "bad.pdf")
    target = settle_file(inbox, "bad.pdf", "failed", note="bad.pdf: could not be converted")
    folder = inbox / FAILED_DIR
    assert (folder / target).exists()
    assert (folder / f"{target}.error.txt").read_text() == "bad.pdf: could not be converted\n"


def test_settled_files_are_not_pending_again(inbox: Path) -> None:
    _file(inbox, "a.md")
    settle_file(inbox, "a.md", "ingested")
    assert pending_files(inbox, settle_seconds=0) == []
