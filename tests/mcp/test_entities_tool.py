"""Entities over MCP: named at capture, found by ``filter.entity``, counted by ``thought_stats``.

The client names what a thought is about; engram stores the names and finds by them. A
duplicate capture adds its names to the stored thought, and a thought whose text is withheld
shows none of its names, in a result or in the counts.
"""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from engram.models.entities import MAX_ENTITIES
from engram.storage.facade import VaultStorage
from tests.mcp.test_withhold_bodies import _call, _multi, _open, _single

_BUILDERS = [pytest.param(_single, id="build_server"), pytest.param(_multi, id="multivault")]


@pytest.fixture
def vault(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    storage = _open(tmp_path / "primary")
    yield storage
    storage.close()


async def _capture(server: FastMCP[Any], content: str, **metadata: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {"content": content}
    if metadata:
        arguments["metadata"] = metadata
    return await _call(server, "capture_thought", arguments)


@pytest.mark.parametrize("build", _BUILDERS)
async def test_named_entities_are_kept_and_found_by_any_spelling(vault, build) -> None:
    server = build(vault)
    ada = await _capture(server, "[Note] Ada wrote the first program", entities=["Ada Lovelace"])
    await _capture(server, "[Note] Babbage built the engine", entities=["Charles Babbage"])

    fetched = await _call(server, "fetch", {"id": ada["id"]})
    assert fetched["thought"]["entities"] == ["Ada Lovelace"]

    listed = await _call(server, "list_thoughts", {"filter": {"entity": "ADA  lovelace"}})
    assert [row["id"] for row in listed["results"]] == [ada["id"]]
    assert listed["results"][0]["entities"] == ["Ada Lovelace"]

    found = await _call(
        server, "search_thoughts", {"query": "first program", "filter": {"entity": "ada lovelace"}}
    )
    assert [row["id"] for row in found["results"]] == [ada["id"]]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_duplicate_capture_adds_its_entities(vault, build) -> None:
    server = build(vault)
    first = await _capture(server, "[Note] the engine design", entities=["Engine"])

    again = await _capture(server, "[Note] the engine design", entities=["engine", "Ada"])

    assert again["deduplicated"] is True
    assert again["id"] == first["id"]
    fetched = await _call(server, "fetch", {"id": first["id"]})
    assert fetched["thought"]["entities"] == ["Engine", "Ada"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_duplicate_past_the_cap_is_refused_and_writes_nothing(vault, build) -> None:
    server = build(vault)
    full = [f"name {i}" for i in range(MAX_ENTITIES)]
    first = await _capture(server, "[Note] already full", entities=full)
    path = vault.get_by_id(first["id"]).file_path
    before = path.read_bytes()

    async with Client(server) as client:
        with pytest.raises(ToolError, match=str(MAX_ENTITIES)):
            await client.call_tool(
                "capture_thought",
                {
                    "content": "[Note] already full",
                    "metadata": {"entities": ["one more"], "tags": ["x"]},
                },
            )

    assert path.read_bytes() == before


async def test_more_names_than_the_cap_are_refused_at_capture(vault) -> None:
    server = _single(vault)
    async with Client(server) as client:
        with pytest.raises(ToolError):
            await client.call_tool(
                "capture_thought",
                {
                    "content": "[Note] too many",
                    "metadata": {"entities": [f"n{i}" for i in range(MAX_ENTITIES + 1)]},
                },
            )
    assert vault.stats().total_count == 0


@pytest.mark.parametrize("build", _BUILDERS)
async def test_stats_count_entities_and_leave_out_withheld_thoughts(vault, build) -> None:
    server = build(vault, ["block"])
    await _capture(server, "[Note] open one", entities=["Ada"], portability="portable")
    await _capture(server, "[Note] open two", entities=["ada", "Engine"], portability="portable")
    await _capture(server, "[Note] closed", entities=["Ada", "Payroll"], portability="block")

    stats = await _call(server, "thought_stats", {})

    assert stats["by_entity"] == {"Ada": 2, "Engine": 1}


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_withheld_thought_shows_no_entities(vault, build) -> None:
    server = build(vault, ["block"])
    closed = await _capture(server, "[Note] closed", entities=["Payroll"], portability="block")

    fetched = await _call(server, "fetch", {"id": closed["id"]})
    listed = await _call(server, "list_thoughts", {})

    assert fetched["thought"]["entities"] is None
    assert [row["entities"] for row in listed["results"]] == [None]
    assert "Payroll" not in str(fetched) + str(listed)


async def test_the_schemas_advertise_entities(vault) -> None:
    async with Client(_single(vault)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}

    capture = str(tools["capture_thought"].inputSchema)
    listing = str(tools["list_thoughts"].inputSchema)
    search = str(tools["search_thoughts"].inputSchema)
    assert "entities" in capture
    assert "'entity'" in listing
    assert "'entity'" in search
