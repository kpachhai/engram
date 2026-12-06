"""Tests for the ``memory_20250818`` adapter over a vault's memory files."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import engram.config.loader as loader_module
from engram.adapters import memory_tool
from engram.adapters.memory_tool import (
    COMMAND_NAMES,
    TOOL_DEFINITION,
    TOOL_NAME,
    TOOL_TYPE,
    MemoryToolHandler,
    VaultBusyError,
)
from engram.memfiles import SOURCE
from engram.storage.facade import VaultStorage

_DIM = 384


class _StubEmbedder:
    @property
    def model_name(self) -> str:
        return "stub"

    @property
    def dimension(self) -> int:
        return _DIM

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * _DIM
        vector[len(text) % _DIM] = 1.0
        return vector

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


class _Command:
    """Stands in for an SDK command object: fields plus ``model_dump``."""

    def __init__(self, **fields: Any) -> None:
        self._fields = fields

    def model_dump(self, *, exclude_none: bool = False, **_: Any) -> dict[str, Any]:
        if exclude_none:
            return {k: v for k, v in self._fields.items() if v is not None}
        return dict(self._fields)


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[VaultStorage]:
    vault = VaultStorage(
        thoughts_dir=tmp_path / "thoughts",
        index_db_path=tmp_path / ".indexes" / "engram.db",
        embedding_dim=_DIM,
    )
    yield vault
    vault.close()


@pytest.fixture
def handler(storage: VaultStorage) -> MemoryToolHandler:
    return MemoryToolHandler(storage, embedder=_StubEmbedder())


# === the declaration ===


def test_tool_definition_is_what_a_request_declares() -> None:
    assert TOOL_TYPE == "memory_20250818"
    assert TOOL_NAME == "memory"
    assert dict(TOOL_DEFINITION) == {"type": "memory_20250818", "name": "memory"}
    assert json.loads(json.dumps(dict(TOOL_DEFINITION))) == dict(TOOL_DEFINITION)


def test_tool_definition_cannot_be_changed_in_place() -> None:
    with pytest.raises(TypeError):
        TOOL_DEFINITION["name"] = "other"  # type: ignore[index]


def test_command_names_are_the_six_the_tool_sends() -> None:
    assert set(COMMAND_NAMES) == {"view", "create", "str_replace", "insert", "delete", "rename"}


# === a whole tool_use input ===


def test_execute_takes_the_tool_use_input_as_a_mapping(handler: MemoryToolHandler) -> None:
    created = handler.execute(
        {"command": "create", "path": "/memories/notes.md", "file_text": "one\ntwo\n"}
    )
    assert "notes.md" in created
    shown = handler.execute({"command": "view", "path": "/memories/notes.md"})
    assert "one" in shown
    assert "two" in shown


def test_execute_takes_an_object_with_model_dump(handler: MemoryToolHandler) -> None:
    handler.execute(
        _Command(command="create", path="/memories/a.md", file_text="alpha\n", view_range=None)
    )
    assert "alpha" in handler.execute(_Command(command="view", path="/memories/a.md"))


def test_none_fields_are_dropped_from_a_mapping(handler: MemoryToolHandler) -> None:
    handler.execute({"command": "create", "path": "/memories/a.md", "file_text": "x\n"})
    result = handler.result({"command": "view", "path": "/memories/a.md", "view_range": None})
    assert not result.is_error, result.text


def test_a_refusal_comes_back_as_error_text_not_an_exception(
    handler: MemoryToolHandler,
) -> None:
    result = handler.result({"command": "view", "path": "/memories/missing.md"})
    assert result.is_error
    assert "missing.md" in result.text
    assert handler.execute({"command": "view", "path": "/memories/missing.md"}) == result.text


def test_a_path_outside_memories_is_refused(handler: MemoryToolHandler) -> None:
    result = handler.result({"command": "create", "path": "/etc/passwd", "file_text": "x"})
    assert result.is_error
    result = handler.result(
        {"command": "create", "path": "/memories/../outside.md", "file_text": "x"}
    )
    assert result.is_error


def test_an_unknown_command_is_refused(handler: MemoryToolHandler) -> None:
    result = handler.result({"command": "chmod", "path": "/memories/a.md"})
    assert result.is_error


def test_a_command_of_another_type_is_a_type_error(handler: MemoryToolHandler) -> None:
    with pytest.raises(TypeError, match="mapping or has model_dump"):
        handler.execute("view /memories")  # type: ignore[arg-type]


async def test_the_async_path_matches_the_sync_one(handler: MemoryToolHandler) -> None:
    await handler.aexecute({"command": "create", "path": "/memories/a.md", "file_text": "hi\n"})
    result = await handler.aresult({"command": "view", "path": "/memories/a.md"})
    assert not result.is_error
    assert "hi" in result.text


# === one method per command ===


def test_each_method_sets_its_own_command(handler: MemoryToolHandler) -> None:
    # A stale or missing "command" key is overwritten by the method's own name.
    handler.create({"command": "view", "path": "/memories/p.md", "file_text": "red\nblue\n"})
    handler.str_replace(_Command(path="/memories/p.md", old_str="red", new_str="green"))
    handler.insert({"path": "/memories/p.md", "insert_line": 0, "insert_text": "top"})
    shown = handler.view({"path": "/memories/p.md"})
    assert "green" in shown
    assert "red" not in shown
    assert shown.index("top") < shown.index("green")

    handler.rename({"old_path": "/memories/p.md", "new_path": "/memories/dir/q.md"})
    assert "q.md" in handler.view({"path": "/memories/dir"})
    assert "p.md" not in handler.view({"path": "/memories"})

    handler.delete({"path": "/memories/dir"})
    assert "dir" not in handler.view({"path": "/memories"})


def test_a_written_file_is_a_thought_in_the_vault(
    handler: MemoryToolHandler, storage: VaultStorage
) -> None:
    handler.create({"path": "/memories/prefs.md", "file_text": "aisle seats\n"})
    rows = storage.conn.execute(
        "SELECT legacy_id, portability FROM thoughts WHERE source = ?", (SOURCE,)
    ).fetchall()
    assert [(str(r[0]), str(r[1])) for r in rows] == [("/memories/prefs.md", "sensitive")]


def test_portability_sets_the_tier_of_a_new_file(storage: VaultStorage) -> None:
    handler = MemoryToolHandler(storage, embedder=_StubEmbedder(), portability="portable")
    handler.create({"path": "/memories/a.md", "file_text": "x\n"})
    tier = storage.conn.execute(
        "SELECT portability FROM thoughts WHERE source = ?", (SOURCE,)
    ).fetchone()[0]
    assert tier == "portable"


def test_block_files_are_withheld_by_default(storage: VaultStorage) -> None:
    writer = MemoryToolHandler(storage, embedder=_StubEmbedder(), portability="block")
    writer.create({"path": "/memories/secret.md", "file_text": "the door code\n"})
    reader = MemoryToolHandler(storage, embedder=_StubEmbedder())
    result = reader.result({"command": "view", "path": "/memories/secret.md"})
    assert "the door code" not in result.text


def test_withholding_can_be_turned_off(storage: VaultStorage) -> None:
    writer = MemoryToolHandler(storage, embedder=_StubEmbedder(), portability="block")
    writer.create({"path": "/memories/secret.md", "file_text": "the door code\n"})
    reader = MemoryToolHandler(storage, embedder=_StubEmbedder(), withhold_bodies_for=())
    assert "the door code" in reader.view({"path": "/memories/secret.md"})


def test_without_an_embedder_files_are_kept_pending(storage: VaultStorage) -> None:
    handler = MemoryToolHandler(storage)
    handler.create({"path": "/memories/a.md", "file_text": "x\n"})
    status = storage.conn.execute(
        "SELECT embedding_status FROM thoughts WHERE source = ?", (SOURCE,)
    ).fetchone()[0]
    assert status == "pending"


def test_a_read_only_vault_answers_view_and_refuses_changes(storage: VaultStorage) -> None:
    MemoryToolHandler(storage, embedder=_StubEmbedder()).create(
        {"path": "/memories/a.md", "file_text": "kept\n"}
    )
    storage.set_read_only_role(read_only=True)
    handler = MemoryToolHandler(storage, embedder=_StubEmbedder())
    assert "kept" in handler.view({"path": "/memories/a.md"})
    result = handler.result({"command": "delete", "path": "/memories/a.md"})
    assert result.is_error
    assert "read-only" in result.text


# === opening a vault from the per-user config ===


def _vault(root: Path, name: str) -> Path:
    path = root / name
    (path / "thoughts").mkdir(parents=True)
    (path / ".indexes").mkdir(parents=True)
    return path


@pytest.fixture
def user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    primary = _vault(tmp_path, "primary")
    friend = _vault(tmp_path, "friend")
    config_file = tmp_path / ".config" / "engram" / "config.yaml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text(
        f"default_user: engram-test\nvaults:\n  - name: primary\n    path: {primary}\n"
        f"    role: primary\n  - name: friend\n    path: {friend}\n    role: read-only\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(loader_module, "_USER_CONFIG_FILE", config_file)
    return primary, friend


def test_open_resolves_the_primary_and_writes_there(user_config: tuple[Path, Path]) -> None:
    primary, _ = user_config
    with MemoryToolHandler.open(embedder=_StubEmbedder()) as handler:
        assert not handler.result(
            {"command": "create", "path": "/memories/a.md", "file_text": "x\n"}
        ).is_error
    files = list((primary / "thoughts").rglob("*.md"))
    assert len(files) == 1


def test_open_serves_a_read_only_mount_read_only(user_config: tuple[Path, Path]) -> None:
    _, friend = user_config
    with MemoryToolHandler.open("friend", embedder=_StubEmbedder()) as handler:
        result = handler.result({"command": "create", "path": "/memories/a.md", "file_text": "x"})
        assert result.is_error
        assert "read-only" in result.text
        assert not handler.result({"command": "view", "path": "/memories"}).is_error
    assert list((friend / "thoughts").rglob("*.md")) == []


def test_open_refuses_while_a_server_holds_the_vault(user_config: tuple[Path, Path]) -> None:
    primary, _ = user_config
    (primary / ".indexes" / "engram.lock").write_text(json.dumps({"pid": 4242}), "utf-8")
    with (
        pytest.raises(VaultBusyError, match="pid=4242") as excinfo,
        MemoryToolHandler.open(embedder=_StubEmbedder()),
    ):
        pass
    assert "memory_files" in str(excinfo.value)
    assert "engram daemon stop" in str(excinfo.value)


def test_open_closes_the_vault_on_exit(
    user_config: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[bool] = []
    original = VaultStorage.close

    def spy(self: VaultStorage) -> None:
        closed.append(True)
        original(self)

    monkeypatch.setattr(VaultStorage, "close", spy)
    with pytest.raises(RuntimeError), MemoryToolHandler.open(embedder=_StubEmbedder()):
        raise RuntimeError("caller failed")
    assert closed == [True]


def test_open_withholds_what_the_vault_config_names(
    user_config: tuple[Path, Path], tmp_path: Path
) -> None:
    config_file = loader_module._USER_CONFIG_FILE
    config_file.write_text(
        config_file.read_text("utf-8") + "mcp:\n  withhold_bodies_for: []\n", "utf-8"
    )
    with MemoryToolHandler.open(portability="block", embedder=_StubEmbedder()) as handler:
        handler.create({"path": "/memories/s.md", "file_text": "the door code\n"})
        assert "the door code" in handler.view({"path": "/memories/s.md"})


# === the module stays SDK-free ===


def test_the_adapter_imports_no_sdk() -> None:
    source = Path(memory_tool.__file__).read_text(encoding="utf-8")
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith(("import ", "from ")):
            assert "anthropic" not in stripped, stripped


def test_core_does_not_import_the_adapter() -> None:
    src = Path(memory_tool.__file__).resolve().parents[1]
    offenders = [
        str(path.relative_to(src))
        for path in src.rglob("*.py")
        if "adapters" not in path.relative_to(src).parts
        and "cli" not in path.relative_to(src).parts
        and "memory_tool" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
