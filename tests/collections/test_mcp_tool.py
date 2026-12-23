"""``search_collections`` over MCP, on both builders: hits, statuses, withholding, refusals."""

from __future__ import annotations

from collections.abc import Generator, Sequence
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from engram.collections import index_collection
from engram.config.models import CollectionConfig, McpConfig
from engram.mcp.server import build_multivault_server, build_server
from engram.models.frontmatter import Portability
from engram.storage.facade import VaultStorage
from tests.mcp.test_withhold_bodies import _call, _deps, _Embedder, _open


def _mcp_config(withhold: Sequence[Portability]) -> McpConfig:
    return McpConfig(serve_search_collections=True, withhold_bodies_for=list(withhold))


def _single(
    storage: VaultStorage, collections: Sequence[CollectionConfig], withhold: Sequence[Portability]
) -> FastMCP[Any]:
    return build_server(
        storage,
        _Embedder(),
        mcp_config=_mcp_config(withhold),
        collections=collections,
    )


def _multi(
    storage: VaultStorage, collections: Sequence[CollectionConfig], withhold: Sequence[Portability]
) -> FastMCP[Any]:
    deps = _deps(storage, withhold)
    deps.config = deps.config.model_copy(
        update={"collections": list(collections), "mcp": _mcp_config(withhold)}
    )
    return build_multivault_server(deps.registry, deps.embedder, deps)


_BUILDERS = [pytest.param(_single, id="build_server"), pytest.param(_multi, id="multivault")]


@pytest.fixture
def vault(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    storage = _open(tmp_path / "primary")
    yield storage
    storage.close()


def _collection(tmp_path: Path, name: str, text: str, **fields: Any) -> CollectionConfig:
    root = tmp_path / "folders" / name
    root.mkdir(parents=True)
    (root / "guide.md").write_text(text)
    return CollectionConfig.model_validate(
        {"name": name, "path": root, "index_path": tmp_path / "cache" / f"{name}.db", **fields}
    )


@pytest.fixture
def collections(tmp_path: Path) -> list[CollectionConfig]:
    docs = _collection(
        tmp_path, "docs", "# Install\n\nRun the gizmo installer.\n", contexts={"": "team docs"}
    )
    hr = _collection(tmp_path, "hr", "# Pay\n\ngizmo salary bands\n", portability="block")
    index_collection(docs, vault_paths=[])
    index_collection(hr, vault_paths=[])
    return [docs, hr]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_search_returns_hits_and_statuses(vault, collections, build) -> None:
    server = build(vault, collections, ["block"])

    output = await _call(server, "search_collections", {"query": "gizmo"})

    by_collection = {hit["collection"]: hit for hit in output["results"]}
    docs = by_collection["docs"]
    assert docs["path"] == "guide.md"
    assert docs["heading"] == "Install"
    assert docs["text"] == "# Install\n\nRun the gizmo installer."
    assert docs["contexts"] == ["team docs"]
    assert docs["withheld"] is False
    hr = by_collection["hr"]
    assert hr["withheld"] is True
    assert hr["heading"] is None
    assert hr["text"] == "[withheld: portability=block]"
    assert (hr["path"], hr["line_start"], hr["line_end"]) == ("guide.md", 1, 3)
    assert "salary" not in str(output)
    assert [s["name"] for s in output["collections"]] == ["docs", "hr"]
    assert all(s["problem"] is None and s["indexed_at"] for s in output["collections"])


@pytest.mark.parametrize("build", _BUILDERS)
async def test_names_and_k_limit_the_search(vault, collections, build) -> None:
    server = build(vault, collections, [])

    output = await _call(server, "search_collections", {"query": "gizmo", "collections": ["hr"]})
    assert [hit["collection"] for hit in output["results"]] == ["hr"]
    assert output["results"][0]["text"] == "# Pay\n\ngizmo salary bands"

    limited = await _call(server, "search_collections", {"query": "gizmo", "k": 1})
    assert len(limited["results"]) == 1


@pytest.mark.parametrize("build", _BUILDERS)
async def test_an_unknown_name_is_refused_with_the_known_ones(vault, collections, build) -> None:
    server = build(vault, collections, [])

    async with Client(server) as client:
        with pytest.raises(ToolError, match=r"nope.*known: docs, hr"):
            await client.call_tool("search_collections", {"query": "x", "collections": ["nope"]})


@pytest.mark.parametrize("build", _BUILDERS)
async def test_with_none_configured_the_search_is_empty(vault, build) -> None:
    server = build(vault, [], [])

    output = await _call(server, "search_collections", {"query": "gizmo"})

    assert output == {"results": [], "collections": []}


@pytest.mark.parametrize("build", _BUILDERS)
async def test_an_unindexed_collection_reports_its_problem(vault, tmp_path, build) -> None:
    fresh = _collection(tmp_path, "fresh", "words\n")
    server = build(vault, [fresh], [])

    output = await _call(server, "search_collections", {"query": "words"})

    assert output["results"] == []
    assert "engram collections index fresh" in output["collections"][0]["problem"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_bad_arguments_are_refused_by_the_schema(vault, collections, build) -> None:
    server = build(vault, collections, [])

    async with Client(server) as client:
        for arguments in (
            {"query": ""},
            {"query": "x", "k": 0},
            {"query": "x", "k": 51},
            {"query": "x", "collections": []},
        ):
            with pytest.raises(ToolError):
                await client.call_tool("search_collections", arguments)


@pytest.mark.parametrize("build", _BUILDERS)
async def test_collection_text_never_reaches_thought_tools(vault, collections, build) -> None:
    server = build(vault, collections, [])

    searched = await _call(server, "search_thoughts", {"query": "gizmo", "mode": "keyword"})
    context = await _call(server, "get_context", {})

    assert searched["results"] == []
    assert "gizmo" not in str(context)
    assert vault.stats().total_count == 0


async def test_the_schema_advertises_the_parameters(vault, collections) -> None:
    async with Client(_single(vault, collections, [])) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}

    schema = tools["search_collections"].inputSchema
    assert schema["required"] == ["query"]
    assert set(schema["properties"]) == {"query", "collections", "k"}
    assert "keyword" in (tools["search_collections"].description or "")


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_collection_over_the_served_vault_is_not_searched(vault, tmp_path, build) -> None:
    # The per-user config check cannot see a vault served by --config from outside the
    # vaults: list, so an index built over it must still never answer.
    (vault.vault_root / "notes.md").write_text("gizmo private note\n")
    over = CollectionConfig.model_validate(
        {"name": "over", "path": vault.vault_root, "index_path": tmp_path / "cache" / "over.db"}
    )
    index_collection(over, vault_paths=[])
    server = build(vault, [over], [])

    output = await _call(server, "search_collections", {"query": "gizmo"})

    assert output["results"] == []
    assert "overlaps a vault" in output["collections"][0]["problem"]
