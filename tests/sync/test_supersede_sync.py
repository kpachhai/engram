"""``VaultStorage.supersede`` feeding a real ``SyncCoordinator`` over a real git repo.

A superseded thought's old path is queued after the file has moved away. When the thought
was captured and superseded inside one debounce window git never saw it, and a naive
``git add`` of that path fails for the whole batch. These tests drive the commit cycle
directly (no debounce timer) and check the vault ends up committed and the coordinator is
not parked and a push still lands after the other machine has moved the remote.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from engram.errors import VaultError
from engram.storage.facade import VaultStorage
from engram.sync import gitops
from engram.sync.coordinator import CoordinatorConfig, SyncCoordinator, SyncState

from .conftest import commit_file, run_git

_DIM = 4
_OLD_TEXT = "[Decision] use a 5 s timeout for the quokkaweb client"
_NEW_TEXT = "[Decision] use 10 s timeout for the quokkaweb client"


@pytest.fixture
def vault(linked_clones: tuple[Path, Path]) -> Path:
    """The first of two clones of one remote, with the index directory ignored."""
    root, _other_clone = linked_clones
    commit_file(root, ".gitignore", ".indexes/\n")
    assert run_git(["push", "origin", "main"], root).returncode == 0
    return root


@pytest.fixture
def storage(vault: Path) -> Iterator[VaultStorage]:
    store = VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="sync-test",
    )
    yield store
    store.close()


@pytest.fixture
def coordinator(vault: Path, storage: VaultStorage) -> SyncCoordinator:
    coord = SyncCoordinator(
        repo_dir=vault,
        config=CoordinatorConfig(
            user_email="vault@example.com",
            user_name="vault",
            push_retry_count=0,
            push_retry_backoff_seconds=0.0,
            push_timeout_seconds=20.0,
        ),
    )
    storage.set_sync_coordinator(coord)
    return coord


def _head_changes(vault: Path, revision: str = "HEAD") -> set[str]:
    shown = run_git(["show", "--no-renames", "--name-status", "--format=", revision], vault)
    assert shown.returncode == 0, shown.stderr
    return {line for line in shown.stdout.splitlines() if line}


def _commit_count(vault: Path) -> int:
    return int(run_git(["rev-list", "--count", "HEAD"], vault).stdout.strip())


def _relative(vault: Path, path: Path) -> str:
    return path.relative_to(vault).as_posix()


async def test_superseding_a_thought_git_never_saw_commits_the_new_file_and_the_archive(
    vault: Path, storage: VaultStorage, coordinator: SyncCoordinator
):
    old = storage.capture(content=_OLD_TEXT, embedding=[1.0, 0.0, 0.0, 0.0])
    new, archived = storage.supersede(old.id, new_content=_NEW_TEXT, embedding=[0.0, 1.0, 0.0, 0.0])
    before = _commit_count(vault)

    await coordinator._commit_cycle()

    assert coordinator.state is SyncState.IDLE
    assert _commit_count(vault) == before + 1
    assert _head_changes(vault) == {
        f"A\t{_relative(vault, new.file_path)}",
        f"A\t{_relative(vault, archived)}",
    }
    assert run_git(["status", "--porcelain"], vault).stdout == ""


async def test_superseding_a_committed_thought_records_the_move(
    vault: Path, storage: VaultStorage, coordinator: SyncCoordinator
):
    old = storage.capture(content=_OLD_TEXT, embedding=[1.0, 0.0, 0.0, 0.0])
    await coordinator._commit_cycle()
    assert _head_changes(vault) == {f"A\t{_relative(vault, old.file_path)}"}
    old_path = _relative(vault, old.file_path)

    new, archived = storage.supersede(old.id, new_content=_NEW_TEXT, embedding=[0.0, 1.0, 0.0, 0.0])
    await coordinator._commit_cycle()

    assert coordinator.state is SyncState.IDLE
    assert _head_changes(vault) == {
        f"D\t{old_path}",
        f"A\t{_relative(vault, new.file_path)}",
        f"A\t{_relative(vault, archived)}",
    }
    assert run_git(["status", "--porcelain"], vault).stdout == ""


async def test_a_capture_after_an_uncommitted_supersede_is_still_committed(
    vault: Path, storage: VaultStorage, coordinator: SyncCoordinator
):
    old = storage.capture(content=_OLD_TEXT, embedding=[1.0, 0.0, 0.0, 0.0])
    storage.supersede(old.id, new_content=_NEW_TEXT, embedding=[0.0, 1.0, 0.0, 0.0])
    await coordinator._commit_cycle()
    later = storage.capture(content="[Lesson] later", embedding=[0.0, 0.0, 1.0, 0.0])

    await coordinator._commit_cycle()

    assert coordinator.state is SyncState.IDLE
    assert _head_changes(vault) == {f"A\t{_relative(vault, later.file_path)}"}


async def test_a_rolled_back_replacement_does_not_park_the_coordinator(
    vault: Path,
    storage: VaultStorage,
    coordinator: SyncCoordinator,
    monkeypatch: pytest.MonkeyPatch,
):
    old = storage.capture(content=_OLD_TEXT, embedding=[1.0, 0.0, 0.0, 0.0])
    await coordinator._commit_cycle()
    before = _commit_count(vault)

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr("engram.storage.facade._q_insert_thought", _fail)
    with pytest.raises(VaultError, match="index insert failed"):
        storage.supersede(old.id, new_content=_NEW_TEXT, embedding=[0.0, 1.0, 0.0, 0.0])
    monkeypatch.undo()

    await coordinator._commit_cycle()
    assert coordinator.state is SyncState.IDLE
    assert _commit_count(vault) == before

    later = storage.capture(content="[Lesson] later", embedding=[0.0, 0.0, 1.0, 0.0])
    await coordinator._commit_cycle()
    assert coordinator.state is SyncState.IDLE
    assert _head_changes(vault) == {f"A\t{_relative(vault, later.file_path)}"}


async def test_a_push_after_superseding_committed_and_uncommitted_thoughts_lands(
    vault: Path,
    linked_clones: tuple[Path, Path],
    storage: VaultStorage,
    coordinator: SyncCoordinator,
):
    _, other_clone = linked_clones
    committed_old = storage.capture(content=_OLD_TEXT, embedding=[1.0, 0.0, 0.0, 0.0])
    await coordinator._commit_cycle()
    await coordinator._push_cycle()
    assert coordinator.state is SyncState.IDLE
    # The other machine moves the remote while this one has unpushed work to do.
    assert run_git(["pull", "--ff-only", "origin", "main"], other_clone).returncode == 0
    commit_file(other_clone, "notes/other.md", "from the other machine")
    assert run_git(["push", "origin", "main"], other_clone).returncode == 0
    fresh_old = storage.capture(content="[Lesson] fresh", embedding=[0.0, 1.0, 0.0, 0.0])
    storage.supersede(committed_old.id, new_content=_NEW_TEXT, embedding=[0.0, 0.0, 1.0, 0.0])
    storage.supersede(fresh_old.id, new_content="[Lesson] fresher", embedding=[0.0, 0.0, 0.0, 1.0])

    await coordinator._commit_cycle()
    await coordinator._push_cycle()

    assert coordinator.state is SyncState.IDLE
    assert run_git(["fetch", "origin"], vault).returncode == 0
    assert await gitops.ahead_behind_count(vault, "main") == (0, 0)
    assert run_git(["status", "--porcelain"], vault).stdout == ""
    assert (vault / "notes" / "other.md").read_text() == "from the other machine"
    assert run_git(["pull", "--ff-only", "origin", "main"], other_clone).returncode == 0
    assert len(list((other_clone / "archive").rglob("*.md"))) == 2
    assert len(list((other_clone / "thoughts").rglob("*.md"))) == 2


async def test_superseding_a_linked_thought_commits_the_rewritten_linking_file(
    vault: Path, storage: VaultStorage, coordinator: SyncCoordinator
):
    """The thought linking to the original is rewritten to the replacement and committed too."""
    friction = storage.capture(content="[Friction] the export times out", embedding=[1.0, 0, 0, 0])
    resolution = storage.capture(content="[Resolution] raise the timeout", embedding=[0, 1.0, 0, 0])
    storage.add_link(resolution.id, friction.id, "resolves")
    await coordinator._commit_cycle()
    assert run_git(["status", "--porcelain"], vault).stdout == ""
    friction_path = _relative(vault, friction.file_path)

    new, archived = storage.supersede(
        friction.id, new_content="[Friction] the export times out at 10 minutes"
    )
    await coordinator._commit_cycle()

    assert coordinator.state is SyncState.IDLE
    assert _head_changes(vault) == {
        f"D\t{friction_path}",
        f"A\t{_relative(vault, new.file_path)}",
        f"A\t{_relative(vault, archived)}",
        f"M\t{_relative(vault, resolution.file_path)}",
    }
    committed = run_git(["show", f"HEAD:{_relative(vault, resolution.file_path)}"], vault)
    assert committed.returncode == 0, committed.stderr
    assert str(new.id) in committed.stdout
    assert str(friction.id) not in committed.stdout
    assert run_git(["status", "--porcelain"], vault).stdout == ""
