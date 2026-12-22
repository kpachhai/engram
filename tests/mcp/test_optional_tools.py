"""The ``mcp.serve_*`` flags decide whether ``memory_files`` and ``search_collections`` are served.

Both default to on through v1.x (ADR 002), so a machine that sets neither sees all twelve
tools; setting one to ``false`` leaves only that tool out of ``tools/list``, in both builders.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from pydantic import ValidationError

from engram.config.loader import load_config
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
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage

TWELVE = frozenset(
    {
        "capture_thought",
        "search_thoughts",
        "list_thoughts",
        "thought_stats",
        "fetch",
        "delete_thought",
        "supersede_thought",
        "link_thoughts",
        "verify_thought",
        "get_context",
        "memory_files",
        "search_collections",
    }
)

_DIM = 4


class _Embedder:
    dimension: int = _DIM
    model_name: str = "stub-model"

    def embed(self, text: str) -> list[float]:
        del text
        return [1.0, 0.0, 0.0, 0.0]

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


@pytest.fixture
def vault(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    storage = VaultStorage(
        thoughts_dir=tmp_path / "primary" / "thoughts",
        index_db_path=tmp_path / "primary" / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="primary",
    )
    yield storage
    storage.close()


def _single(storage: VaultStorage, mcp_config: McpConfig) -> FastMCP[Any]:
    return build_server(
        storage,
        _Embedder(),
        default_user="surface-tester",
        index_dir=storage.thoughts_dir.parent / ".indexes",
        mcp_config=mcp_config,
    )


def _multi(storage: VaultStorage, mcp_config: McpConfig) -> FastMCP[Any]:
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    root = storage.thoughts_dir.parent
    config = EffectiveConfig(
        default_user="surface-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=CaptureConfig(),
        brief=BriefConfig(),
        mcp=mcp_config,
    )
    embedder = _Embedder()
    deps = HandlerDeps(
        registry=registry,
        embedder=embedder,
        config=config,
    )
    return build_multivault_server(registry, embedder, deps, default_user="surface-tester")


_Builder = Callable[[VaultStorage, McpConfig], FastMCP[Any]]


async def names(server: FastMCP[Any]) -> set[str]:
    async with Client(server) as client:
        return {tool.name for tool in await client.list_tools()}


@pytest.mark.parametrize("build", [_single, _multi])
async def test_the_default_config_serves_all_twelve_tools(
    vault: VaultStorage, build: _Builder
) -> None:
    assert McpConfig().serve_memory_files is True
    assert McpConfig().serve_search_collections is True
    assert await names(build(vault, McpConfig())) == TWELVE


@pytest.mark.parametrize("build", [_single, _multi])
@pytest.mark.parametrize(
    ("flag", "tool"),
    [("serve_memory_files", "memory_files"), ("serve_search_collections", "search_collections")],
)
async def test_a_flag_set_false_leaves_only_its_tool_out(
    vault: VaultStorage, build: _Builder, flag: str, tool: str
) -> None:
    assert await names(build(vault, McpConfig.model_validate({flag: False}))) == TWELVE - {tool}


@pytest.mark.parametrize("build", [_single, _multi])
async def test_both_flags_set_false_leave_the_other_ten_tools(
    vault: VaultStorage, build: _Builder
) -> None:
    both_off = McpConfig(serve_memory_files=False, serve_search_collections=False)
    served = await names(build(vault, both_off))
    assert served == TWELVE - {"memory_files", "search_collections"}
    assert len(served) == 10


def test_a_misspelt_flag_is_refused() -> None:
    with pytest.raises(ValidationError, match="serve_memory_file"):
        McpConfig.model_validate({"serve_memory_file": False})
    assert McpConfig.model_validate({"serve_memory_files": False}).serve_memory_files is False


def test_a_non_boolean_flag_is_refused() -> None:
    with pytest.raises(ValidationError, match="valid boolean"):
        McpConfig.model_validate({"serve_search_collections": "sometimes"})


def test_the_flags_load_from_the_per_user_yaml(user_config_home: Path, tmp_path: Path) -> None:
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    config_file = user_config_home / ".config" / "engram" / "config.yaml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(
        "default_user: testuser\nmcp:\n  serve_memory_files: false\nvaults:\n  - name: personal\n"
        f"    path: {vault_dir}\n    role: primary\n",
        encoding="utf-8",
    )
    effective = load_config()
    assert effective.mcp.serve_memory_files is False
    assert effective.mcp.serve_search_collections is True
