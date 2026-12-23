"""The ``memory_files`` MCP tool end to end through ``fastmcp.Client``, on both builders.

The command set itself is covered in ``tests/memfiles/test_store.py``. These tests hold
what the tool adds: its listed schema, the round trip through a real client, that its files
are thoughts the other tools see, that it acts on the primary vault, that the server's
withheld tiers apply to it, and that every write is queued for git sync.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from engram.config.models import (
    AggregatorConfig,
    BriefConfig,
    CaptureConfig,
    EffectiveConfig,
    McpConfig,
    SyncConfig,
)
from engram.mcp.deps import HandlerDeps
from engram.mcp.server import build_multivault_server, build_server
from engram.memfiles import COMMANDS, SOURCE, TAG
from engram.models.frontmatter import Portability
from engram.models.thought import Thought
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage

_DIM = 4
_PROPERTIES = {
    "command",
    "path",
    "view_range",
    "file_text",
    "old_str",
    "new_str",
    "insert_line",
    "insert_text",
    "old_path",
    "new_path",
}


class _Embedder:
    dimension: int = _DIM
    model_name: str = "stub-model"

    def embed(self, text: str) -> list[float]:
        del text
        return [1.0, 0.0, 0.0, 0.0]

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


class _Coordinator:
    def __init__(self) -> None:
        self.paths: list[Path] = []

    def enqueue(self, path: Path) -> None:
        self.paths.append(path)


def _open(root: Path, name: str = "primary") -> VaultStorage:
    return VaultStorage(
        thoughts_dir=root / "thoughts",
        index_db_path=root / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name=name,
    )


@pytest.fixture
def vault(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    storage = _open(tmp_path / "primary")
    yield storage
    storage.close()


def _mcp_config(withhold: list[Portability] | None) -> McpConfig:
    """The tool switched on, with the default withheld tiers unless ``withhold`` names some."""
    if withhold is None:
        return McpConfig(serve_memory_files=True)
    return McpConfig(serve_memory_files=True, withhold_bodies_for=withhold)


def _single(
    storage: VaultStorage,
    withhold: list[Portability] | None = None,
    *,
    extra: VaultStorage | None = None,
) -> FastMCP[Any]:
    del extra
    return build_server(
        storage, _Embedder(), default_user="memfiles-tester", mcp_config=_mcp_config(withhold)
    )


def _multi(
    storage: VaultStorage,
    withhold: list[Portability] | None = None,
    *,
    extra: VaultStorage | None = None,
) -> FastMCP[Any]:
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    if extra is not None:
        registry.mount(name="team", storage=extra, role="read-only")
    root = storage.thoughts_dir.parent
    config = EffectiveConfig(
        default_user="memfiles-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=CaptureConfig(),
        brief=BriefConfig(),
        mcp=_mcp_config(withhold),
    )
    deps = HandlerDeps(registry=registry, embedder=_Embedder(), config=config)
    return build_multivault_server(registry, deps.embedder, deps, default_user="memfiles-tester")


def _thoughts(storage: VaultStorage) -> list[Thought]:
    thoughts, _total = storage.list_thoughts(limit=10)
    return thoughts


_BUILDERS = [pytest.param(_single, id="build_server"), pytest.param(_multi, id="multivault")]


async def _call(server: FastMCP[Any], tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    data = result.structured_content
    assert isinstance(data, dict)
    return data


async def _memory(server: FastMCP[Any], **arguments: Any) -> dict[str, Any]:
    return await _call(server, "memory_files", arguments)


@pytest.mark.parametrize("build", _BUILDERS)
async def test_memory_files_is_listed_with_its_commands(vault: VaultStorage, build: Any) -> None:
    async with Client(build(vault)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    tool = tools["memory_files"]
    schema = tool.inputSchema
    assert set(schema["properties"]) == _PROPERTIES
    assert schema["required"] == ["command"]
    assert tuple(schema["properties"]["command"]["enum"]) == COMMANDS
    for name in _PROPERTIES:
        assert schema["properties"][name].get("description"), name
    assert schema["properties"]["insert_line"]["anyOf"][0]["minimum"] == 0
    description = tool.description or ""
    assert "/memories" in description
    assert "withholds" in description
    assert "primary vault" in description


@pytest.mark.parametrize("build", _BUILDERS)
async def test_create_then_view_round_trips(vault: VaultStorage, build: Any) -> None:
    server = build(vault)
    created = await _memory(
        server, command="create", path="/memories/notes.md", file_text="alpha\nbeta\n"
    )
    assert created == {"text": "File created successfully at /memories/notes.md", "is_error": False}
    viewed = await _memory(server, command="view", path="/memories/notes.md")
    assert viewed["is_error"] is False
    assert "   1: alpha" in viewed["text"]
    assert "   2: beta" in viewed["text"]
    listing = await _memory(server, command="view", path="/memories")
    assert listing["text"] == "Directory: /memories\n- notes.md"
    ranged = await _memory(server, command="view", path="/memories/notes.md", view_range=[2, -1])
    assert "alpha" not in ranged["text"]
    assert "   2: beta" in ranged["text"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_every_command_runs_through_the_tool(vault: VaultStorage, build: Any) -> None:
    server = build(vault)
    await _memory(server, command="create", path="/memories/a/one.md", file_text="red\n")
    replaced = await _memory(
        server, command="str_replace", path="/memories/a/one.md", old_str="red", new_str="green"
    )
    assert replaced["is_error"] is False
    inserted = await _memory(
        server,
        command="insert",
        path="/memories/a/one.md",
        insert_line=0,
        insert_text="first",
    )
    assert inserted["is_error"] is False
    renamed = await _memory(
        server, command="rename", old_path="/memories/a", new_path="/memories/b"
    )
    assert renamed["is_error"] is False
    viewed = await _memory(server, command="view", path="/memories/b/one.md")
    assert "   1: first" in viewed["text"]
    assert "   2: green" in viewed["text"]
    deleted = await _memory(server, command="delete", path="/memories/b")
    assert deleted["is_error"] is False
    gone = await _memory(server, command="view", path="/memories/b/one.md")
    assert gone["is_error"] is True
    assert _thoughts(vault) == []


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_memory_file_is_a_thought_the_other_tools_see(
    vault: VaultStorage, build: Any
) -> None:
    server = build(vault)
    await _memory(
        server, command="create", path="/memories/tools.md", file_text="prefers ripgrep\n"
    )
    [thought] = _thoughts(vault)
    assert thought.prefix == "Note"
    assert thought.source == SOURCE
    assert thought.tags == [TAG]
    assert thought.legacy_id == "/memories/tools.md"
    assert thought.portability == "sensitive"
    fetched = await _call(server, "fetch", {"id": str(thought.id)})
    assert "prefers ripgrep" in fetched["thought"]["content"]
    found = await _call(server, "search_thoughts", {"query": "ripgrep", "mode": "keyword", "k": 5})
    assert [r["id"] for r in found["results"]] == [str(thought.id)]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_refusal_is_an_error_result_that_changes_nothing(
    vault: VaultStorage, build: Any
) -> None:
    server = build(vault)
    outside = await _memory(server, command="create", path="/etc/passwd", file_text="x")
    assert outside["is_error"] is True
    assert "/memories" in outside["text"]
    escape = await _memory(server, command="create", path="/memories/../etc/passwd", file_text="x")
    assert escape["is_error"] is True
    assert "escape" in escape["text"]
    missing = await _memory(server, command="create", path="/memories/x.md")
    assert missing == {"text": "Missing required parameter: file_text", "is_error": True}
    assert _thoughts(vault) == []


@pytest.mark.parametrize("build", _BUILDERS)
async def test_the_schema_refuses_an_unknown_command_and_a_negative_line(
    vault: VaultStorage, build: Any
) -> None:
    server = build(vault)
    async with Client(server) as client:
        with pytest.raises(ToolError):
            await client.call_tool("memory_files", {"command": "chmod", "path": "/memories/x"})
        with pytest.raises(ToolError):
            await client.call_tool(
                "memory_files",
                {
                    "command": "insert",
                    "path": "/memories/x",
                    "insert_line": -1,
                    "insert_text": "y",
                },
            )
        with pytest.raises(ToolError):
            await client.call_tool("memory_files", {"command": "view", "colour": "red"})
    assert _thoughts(vault) == []


@pytest.mark.parametrize("build", _BUILDERS)
async def test_the_default_config_withholds_a_block_file(vault: VaultStorage, build: Any) -> None:
    server = build(vault)
    await _memory(server, command="create", path="/memories/pay.md", file_text="zqsecret salary\n")
    [thought] = _thoughts(vault)
    vault.update_metadata(thought.id, portability="block")
    viewed = await _memory(server, command="view", path="/memories/pay.md")
    assert viewed["is_error"] is True
    assert "zqsecret" not in viewed["text"]
    probe = await _memory(
        server, command="str_replace", path="/memories/pay.md", old_str="zqsecret", new_str="x"
    )
    assert probe["is_error"] is True
    assert "zqsecret" not in probe["text"]
    listing = await _memory(server, command="view", path="/memories")
    assert listing["text"] == "Directory: /memories\n- pay.md"


@pytest.mark.parametrize("build", _BUILDERS)
async def test_withholding_nothing_shows_a_block_file(vault: VaultStorage, build: Any) -> None:
    server = build(vault, withhold=[])
    await _memory(server, command="create", path="/memories/pay.md", file_text="zqopen\n")
    [thought] = _thoughts(vault)
    vault.update_metadata(thought.id, portability="block")
    viewed = await _memory(server, command="view", path="/memories/pay.md")
    assert viewed["is_error"] is False
    assert "zqopen" in viewed["text"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_configured_tier_is_withheld(vault: VaultStorage, build: Any) -> None:
    server = build(vault, withhold=["sensitive", "block"])
    await _memory(server, command="create", path="/memories/n.md", file_text="zqsens\n")
    viewed = await _memory(server, command="view", path="/memories/n.md")
    assert viewed["is_error"] is True
    assert "zqsens" not in viewed["text"]
    assert "sensitive" in viewed["text"]


async def test_the_multivault_server_writes_to_the_primary_only(tmp_path: Path) -> None:
    primary = _open(tmp_path / "primary")
    team = _open(tmp_path / "team", name="team")
    try:
        team.capture(
            content="[Note] team fact",
            prefix="Note",
            portability="portable",
            source=SOURCE,
            tags=[TAG],
            legacy_id="/memories/team.md",
            embedding=[1.0, 0.0, 0.0, 0.0],
        )
        server = _multi(primary, extra=team)
        listing = await _memory(server, command="view", path="/memories")
        assert listing["text"] == "Directory: /memories\n(empty)"
        await _memory(server, command="create", path="/memories/mine.md", file_text="mine\n")
        assert [t.legacy_id for t in _thoughts(primary)] == ["/memories/mine.md"]
        assert [t.legacy_id for t in _thoughts(team)] == ["/memories/team.md"]
    finally:
        primary.close()
        team.close()


@pytest.mark.parametrize("build", _BUILDERS)
async def test_every_write_is_queued_for_sync(vault: VaultStorage, build: Any) -> None:
    coordinator = _Coordinator()
    vault.set_sync_coordinator(coordinator)
    server = build(vault)
    await _memory(server, command="create", path="/memories/s.md", file_text="one\n")
    after_create = len(coordinator.paths)
    assert after_create >= 1
    await _memory(server, command="str_replace", path="/memories/s.md", old_str="one", new_str="2")
    await _memory(server, command="rename", old_path="/memories/s.md", new_path="/memories/t.md")
    await _memory(server, command="delete", path="/memories/t.md")
    assert len(coordinator.paths) >= after_create + 3
    await _memory(server, command="view", path="/memories")
    queued = len(coordinator.paths)
    await _memory(server, command="view", path="/memories")
    assert len(coordinator.paths) == queued
