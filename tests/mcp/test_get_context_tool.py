"""``get_context`` end to end through ``fastmcp.Client``, on both server builders."""

from __future__ import annotations

import logging
from collections.abc import Generator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from engram.config.models import (
    AggregatorConfig,
    BriefConfig,
    CaptureConfig,
    EffectiveConfig,
    SyncConfig,
)
from engram.context import build_brief
from engram.mcp.deps import HandlerDeps
from engram.mcp.server import build_multivault_server, build_server
from engram.models.frontmatter import Portability
from engram.models.mcp import ContextInput, ContextOutput
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage
from tests.conftest import write_harvest_report

_DIM = 4
_VECTOR = [1.0, 0.0, 0.0, 0.0]


class _Embedder:
    dimension: int = _DIM
    model_name: str = "stub-model"

    def embed(self, text: str) -> list[float]:
        del text
        return list(_VECTOR)

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


class _BrokenEmbedder(_Embedder):
    async def aembed(self, text: str) -> list[float]:
        raise RuntimeError(f"embedder is down for {text}")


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


def _seed(storage: VaultStorage) -> dict[str, str]:
    """One thought per tier plus a Decision about zebras; returns their ids by label."""
    rows: dict[str, tuple[str, Portability]] = {
        "portable": ("[Decision] Crossings use the north gate", "portable"),
        "zebra": ("[Note] Zebra herd moved to the east paddock", "portable"),
        "sensitive": ("[Decision] Sensitive vendor picked for hosting", "sensitive"),
        "block": ("[Decision] Blocked payroll detail never leaves", "block"),
        "other": ("[Note] Giraffe enclosure opens in spring", "portable"),
    }
    ids: dict[str, str] = {}
    for label, (content, portability) in rows.items():
        thought = storage.capture(content=content, embedding=list(_VECTOR), portability=portability)
        ids[label] = str(thought.id)
    return ids


def _single(
    storage: VaultStorage, embedder: Any = None, brief: BriefConfig | None = None
) -> FastMCP[Any]:
    return build_server(
        storage,
        embedder or _Embedder(),
        default_user="ctx-tester",
        brief_config=brief,
        index_dir=storage.thoughts_dir.parent / ".indexes",
    )


def _multi(
    storage: VaultStorage,
    embedder: Any = None,
    brief: BriefConfig | None = None,
    extra: VaultStorage | None = None,
) -> FastMCP[Any]:
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    if extra is not None:
        registry.mount(name="team", storage=extra, role="read-only")
    root = storage.thoughts_dir.parent
    config = EffectiveConfig(
        default_user="ctx-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=CaptureConfig(),
        brief=brief or BriefConfig(),
    )
    used = embedder or _Embedder()
    deps = HandlerDeps(
        registry=registry,
        embedder=used,
        config=config,
    )
    return build_multivault_server(registry, used, deps, default_user="ctx-tester")


_BUILDERS = [pytest.param(_single, id="build_server"), pytest.param(_multi, id="multivault")]


async def _call(server: FastMCP[Any], arguments: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as client:
        result = await client.call_tool("get_context", arguments)
    data = result.structured_content
    assert isinstance(data, dict)
    return data


def _section(data: dict[str, Any], title: str) -> list[str]:
    for section in data["sections"]:
        if section["title"] == title:
            return list(section["ids"])
    return []


@pytest.mark.parametrize("build", _BUILDERS)
async def test_get_context_is_listed_with_its_contract(vault, build) -> None:
    async with Client(build(vault)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert "get_context" in tools
    description = tools["get_context"].description or ""
    assert "compact brief" in description
    assert "include_sensitive" in description
    assert "block" in description
    properties = tools["get_context"].inputSchema["properties"]
    assert set(properties) == {"query", "max_chars", "include_sensitive"}
    assert properties["include_sensitive"]["default"] is False


@pytest.mark.parametrize("build", _BUILDERS)
async def test_output_fields_and_default_excludes_sensitive_and_block(vault, build) -> None:
    ids = _seed(vault)
    data = await _call(build(vault), {})
    parsed = ContextOutput.model_validate(data)
    assert isinstance(parsed.text, str)
    assert parsed.text
    assert ids["portable"] in parsed.included_ids
    assert ids["sensitive"] not in parsed.included_ids
    assert ids["block"] not in parsed.included_ids
    assert parsed.omitted >= 0
    for section in parsed.sections:
        assert set(section) == {"title", "ids"}


@pytest.mark.parametrize("build", _BUILDERS)
async def test_include_sensitive_adds_sensitive_but_never_block(vault, build) -> None:
    ids = _seed(vault)
    data = await _call(build(vault), {"include_sensitive": True})
    assert ids["sensitive"] in data["included_ids"]
    assert ids["block"] not in data["included_ids"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_query_changes_the_relevant_section(vault, build) -> None:
    ids = _seed(vault)
    server = build(vault)
    plain = await _call(server, {})
    asked = await _call(server, {"query": "zebra"})
    assert _section(plain, "Relevant") == []
    assert ids["zebra"] in _section(asked, "Relevant")


@pytest.mark.parametrize("build", _BUILDERS)
async def test_embedder_failure_falls_back_to_keyword_mode(vault, build, caplog) -> None:
    ids = _seed(vault)
    with caplog.at_level(logging.WARNING, logger="engram.mcp.tools"):
        data = await _call(build(vault, _BrokenEmbedder()), {"query": "zebra"})
    assert _section(data, "Relevant") == [ids["zebra"]]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "zebra" not in warnings[0]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_max_chars_below_the_floor_is_rejected(vault, build) -> None:
    _seed(vault)
    with pytest.raises(ToolError):
        await _call(build(vault), {"max_chars": 499})


@pytest.mark.parametrize("build", _BUILDERS)
async def test_max_chars_bounds_the_text(vault, build) -> None:
    _seed(vault)
    data = await _call(build(vault), {"max_chars": 500})
    assert len(data["text"]) <= 500


def test_input_forbids_unknown_fields_and_bounds_max_chars() -> None:
    with pytest.raises(ValidationError, match="bogus"):
        ContextInput.model_validate({"bogus": 1})
    with pytest.raises(ValidationError, match="max_chars"):
        ContextInput(max_chars=50001)
    assert ContextInput().include_sensitive is False


@pytest.mark.parametrize("build", _BUILDERS)
async def test_configured_brief_settings_reach_the_builder(vault, build) -> None:
    ids = _seed(vault)
    default = await _call(build(vault), {})
    assert ids["portable"] in default["included_ids"]
    quiet = await _call(build(vault, brief=BriefConfig(recent_max=0)), {})
    assert ids["portable"] not in quiet["included_ids"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_the_clock_is_read_in_the_handler_as_utc(vault, build, monkeypatch) -> None:
    seen: list[datetime] = []
    real = build_brief

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["now"])
        return real(*args, **kwargs)

    monkeypatch.setattr("engram.mcp.tools.build_brief", spy)
    _seed(vault)
    await _call(build(vault), {})
    assert len(seen) == 1
    assert seen[0].tzinfo is not None
    assert seen[0].utcoffset() == timedelta(0)


async def test_multivault_get_context_reads_the_primary_vault_only(vault, tmp_path: Path) -> None:
    ids = _seed(vault)
    other = VaultStorage(
        thoughts_dir=tmp_path / "team" / "thoughts",
        index_db_path=tmp_path / "team" / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="team",
    )
    try:
        team_thought = other.capture(
            content="[Decision] Team vault decision", embedding=list(_VECTOR)
        )
        data = await _call(_multi(vault, extra=other), {})
    finally:
        other.close()
    assert ids["portable"] in data["included_ids"]
    assert str(team_thought.id) not in data["included_ids"]


class _CountingEmbedder(_Embedder):
    def __init__(self) -> None:
        self.calls = 0

    async def aembed(self, text: str) -> list[float]:
        self.calls += 1
        return self.embed(text)


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize("blank", ["", "   "])
async def test_blank_query_behaves_as_no_query(vault, build, blank) -> None:
    _seed(vault)
    embedder = _CountingEmbedder()
    server = build(vault, embedder)
    omitted = await _call(server, {})
    asked = await _call(server, {"query": blank})
    assert embedder.calls == 0
    assert asked == omitted


@pytest.mark.parametrize("build", _BUILDERS)
async def test_query_with_include_sensitive_returns_sensitive_match_never_block(
    vault, build
) -> None:
    ids = _seed(vault)
    quokka = vault.capture(
        content="[Note] Quokka habitat budget is confidential",
        embedding=list(_VECTOR),
        portability="sensitive",
    )
    blocked = vault.capture(
        content="[Note] Quokka payroll detail never leaves",
        embedding=list(_VECTOR),
        portability="block",
    )
    server = build(vault)
    default = await _call(server, {"query": "quokka"})
    assert str(quokka.id) not in default["included_ids"]
    data = await _call(server, {"query": "quokka", "include_sensitive": True})
    assert str(quokka.id) in _section(data, "Relevant")
    assert str(blocked.id) not in data["included_ids"]
    assert ids["block"] not in data["included_ids"]


_PENDING_LINE = "Pending harvest proposals: {} (review with: engram harvest list)"


@pytest.mark.parametrize("build", _BUILDERS)
async def test_pending_harvest_proposals_add_a_line_to_the_text_only(vault, build) -> None:
    _seed(vault)
    server = build(vault)
    before = await _call(server, {})
    write_harvest_report(vault.thoughts_dir.parent / ".indexes", pending=2, duplicates=3)
    after = await _call(server, {})
    assert set(after) == {"text", "included_ids", "omitted", "sections"}
    lines = after["text"].splitlines()
    assert lines[1] == _PENDING_LINE.format(2)
    assert "\n".join([lines[0], *lines[2:]]) == before["text"]
    assert (after["included_ids"], after["sections"]) == (
        before["included_ids"],
        before["sections"],
    )


@pytest.mark.parametrize("build", _BUILDERS)
async def test_duplicate_only_harvest_reports_leave_the_text_unchanged(vault, build) -> None:
    _seed(vault)
    server = build(vault)
    before = await _call(server, {})
    write_harvest_report(vault.thoughts_dir.parent / ".indexes", pending=0, duplicates=2)
    assert await _call(server, {}) == before


async def test_multivault_counts_the_primary_vaults_harvest_reports_only(
    vault, tmp_path: Path
) -> None:
    _seed(vault)
    other = VaultStorage(
        thoughts_dir=tmp_path / "team" / "thoughts",
        index_db_path=tmp_path / "team" / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="team",
    )
    try:
        write_harvest_report(tmp_path / "team" / ".indexes", pending=4)
        server = _multi(vault, extra=other)
        assert "Pending harvest" not in (await _call(server, {}))["text"]
        write_harvest_report(vault.thoughts_dir.parent / ".indexes", pending=1)
        assert _PENDING_LINE.format(1) in (await _call(server, {}))["text"]
    finally:
        other.close()


async def test_a_server_built_without_index_dir_shows_no_pending_line(vault) -> None:
    _seed(vault)
    server = build_server(vault, _Embedder(), default_user="ctx-tester")
    before = await _call(server, {})
    write_harvest_report(vault.thoughts_dir.parent / ".indexes", pending=2)
    after = await _call(server, {})
    assert "Pending harvest" not in after["text"]
    assert after == before


@pytest.mark.parametrize("build", _BUILDERS)
async def test_reports_scanned_for_another_vault_name_are_not_counted(vault, build) -> None:
    _seed(vault)
    server = build(vault)
    write_harvest_report(vault.thoughts_dir.parent / ".indexes", pending=4, vault="renamed-away")
    write_harvest_report(vault.thoughts_dir.parent / ".indexes", pending=1)
    assert _PENDING_LINE.format(1) in (await _call(server, {}))["text"]
