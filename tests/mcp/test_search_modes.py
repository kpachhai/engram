"""``search_thoughts`` search modes and recency, end to end through ``fastmcp.Client``.

Both server builders take ``mode`` (default ``auto``) and ``recency_half_life_days``, report
the mode that ran as ``search_mode`` (``auto`` resolves to ``hybrid`` or ``semantic``), and
validate the query before any storage call.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

from engram.errors import EmbeddingError
from engram.mcp.server import build_multivault_server, build_server
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage

DIM = 16
_IDENTIFIER = "OPS-4127"
_DISTRACTORS = 20
#: Cosine between a ``[Decision]`` thought and every other text.
_DECISION_COSINE = 0.9
_MODES = ("auto", "hybrid", "semantic", "keyword")
_EXPLICIT_MODES = ("hybrid", "semantic", "keyword")
_PROSE = "why does the lock stay held"


class _DistantDecisionEmbedder:
    """Every text embeds on one axis except ``[Decision]`` thoughts, at cosine 0.9 from it.

    A query therefore lands among the twenty distractors, and the decision thought that
    names the identifier ranks 21st by vector similarity: outside the top 10, inside the 30
    candidates hybrid search fuses.
    """

    dimension: int = DIM
    model_name: str = "stub-model"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        vector = [0.0] * DIM
        if text.startswith("[Decision]"):
            vector[0] = _DECISION_COSINE
            vector[1] = math.sqrt(1 - _DECISION_COSINE**2)
        else:
            vector[0] = 1.0
        return vector

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


class _FailingEmbedder(_DistantDecisionEmbedder):
    """An embedder whose model is unavailable: every call raises ``EmbeddingError``."""

    def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        raise EmbeddingError("embedding model unavailable")


def _vault_storage(root: Path, name: str = "primary") -> VaultStorage:
    return VaultStorage(
        thoughts_dir=root / name / "thoughts",
        index_db_path=root / name / ".indexes" / "engram.db",
        embedding_dim=DIM,
        vault_name=name,
    )


def _seed(storage: VaultStorage, embedder: _DistantDecisionEmbedder) -> str:
    """Twenty distractors plus one decision that names the identifier; return its id."""
    for number in range(_DISTRACTORS):
        content = f"[Note] general background remark {number}"
        storage.capture(content=content, embedding=embedder.embed(content))
    content = f"[Decision] Close {_IDENTIFIER} after the timeout change ships"
    return str(storage.capture(content=content, embedding=embedder.embed(content)).id)


def _deps(registry: VaultRegistry, root: Path, embedder: _DistantDecisionEmbedder) -> Any:

    from engram.config.models import AggregatorConfig, EffectiveConfig, SyncConfig
    from engram.mcp.deps import HandlerDeps

    config = EffectiveConfig(
        default_user="search-tester",
        vault_path=root,
        thoughts_dir=root / "primary" / "thoughts",
        index_dir=root / "primary" / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
    )
    return HandlerDeps(
        registry=registry,
        embedder=embedder,
        config=config,
    )


def _single(
    root: Path, storages: list[VaultStorage], embedder: _DistantDecisionEmbedder
) -> FastMCP[Any]:
    return build_server(storages[0], embedder, default_user="search-tester")


def _multi(
    root: Path, storages: list[VaultStorage], embedder: _DistantDecisionEmbedder
) -> FastMCP[Any]:
    registry = VaultRegistry()
    registry.mount(name=storages[0].vault_name, storage=storages[0], role="primary")
    for extra in storages[1:]:
        registry.mount(name=extra.vault_name, storage=extra, role="read-only")
    return build_multivault_server(
        registry, embedder, _deps(registry, root, embedder), default_user="search-tester"
    )


_BUILDERS = [pytest.param(_single, id="build_server"), pytest.param(_multi, id="multivault")]


@pytest.fixture
def embedder() -> _DistantDecisionEmbedder:
    return _DistantDecisionEmbedder()


@pytest.fixture
def primary(tmp_path: Path) -> Any:
    storage = _vault_storage(tmp_path)
    yield storage
    storage.close()


async def _call(server: FastMCP[Any], arguments: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as client:
        result = await client.call_tool("search_thoughts", arguments)
    data = result.structured_content
    assert isinstance(data, dict)
    return data


def _result_ids(data: dict[str, Any]) -> list[str]:
    return [row["id"] for row in data["results"]]


# === the advertised schema ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_search_schema_lists_mode_and_recency(tmp_path, primary, embedder, build) -> None:
    tool = await build(tmp_path, [primary], embedder).get_tool("search_thoughts")
    mcp_tool = tool.to_mcp_tool()
    properties = mcp_tool.inputSchema["properties"]
    assert set(properties["mode"]["enum"]) == set(_MODES)
    assert properties["mode"]["default"] == "auto"
    assert "recency_half_life_days" in properties
    description = mcp_tool.description or ""
    for mode in _MODES:
        assert mode in description
    assert "search_mode" in description


def _branch(schema: dict[str, Any], key: str) -> dict[str, Any]:
    """The branch of an optional property's ``anyOf`` that carries ``key``."""
    if key in schema:
        return schema
    return next(branch for branch in schema.get("anyOf", []) if key in branch)


@pytest.mark.parametrize("build", _BUILDERS)
async def test_listed_schema_describes_and_constrains_the_new_parameters(
    tmp_path, primary, embedder, build
) -> None:
    async with Client(build(tmp_path, [primary], embedder)) as client:
        tools = await client.list_tools()
    search = next(tool for tool in tools if tool.name == "search_thoughts")
    properties = search.inputSchema["properties"]
    mode = properties["mode"]
    assert set(_branch(mode, "enum")["enum"]) == set(_MODES)
    assert mode["default"] == "auto"
    assert "identifier" in mode["description"]
    recency = properties["recency_half_life_days"]
    assert _branch(recency, "exclusiveMinimum")["exclusiveMinimum"] == 0
    assert recency.get("default") is None
    assert "days" in recency["description"]


async def test_multivault_description_names_both_mode_fields(tmp_path, primary, embedder) -> None:
    tool = await _multi(tmp_path, [primary], embedder).get_tool("search_thoughts")
    assert tool is not None
    description = tool.to_mcp_tool().description or ""
    assert "search_mode" in description
    assert "mode_used" in description


# === mode and search_mode ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_omitting_mode_routes_a_prose_query_to_semantic(
    tmp_path, primary, embedder, build
) -> None:
    data = await _call(build(tmp_path, [primary], embedder), {"query": _PROSE})
    assert data["search_mode"] == "semantic"
    # ``mode_used`` belongs to the cross-vault response (the aggregator's execution mode).
    assert "mode_used" not in data


@pytest.mark.parametrize("build", _BUILDERS)
async def test_omitting_mode_routes_an_identifier_query_to_hybrid(
    tmp_path, primary, embedder, build
) -> None:
    data = await _call(build(tmp_path, [primary], embedder), {"query": f"what is {_IDENTIFIER}"})
    assert data["search_mode"] == "hybrid"


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize("mode", _EXPLICIT_MODES)
@pytest.mark.parametrize("query", [_PROSE, _IDENTIFIER])
async def test_explicit_modes_are_honoured(tmp_path, primary, embedder, build, mode, query) -> None:
    data = await _call(build(tmp_path, [primary], embedder), {"query": query, "mode": mode})
    assert data["search_mode"] == mode


@pytest.mark.parametrize("build", _BUILDERS)
async def test_explicit_auto_reports_the_mode_it_resolved_to(
    tmp_path, primary, embedder, build
) -> None:
    server = build(tmp_path, [primary], embedder)
    prose = await _call(server, {"query": _PROSE, "mode": "auto"})
    identifier = await _call(server, {"query": _IDENTIFIER, "mode": "auto"})
    assert prose["search_mode"] == "semantic"
    assert identifier["search_mode"] == "hybrid"


@pytest.mark.parametrize("build", _BUILDERS)
async def test_recency_half_life_is_accepted(tmp_path, primary, embedder, build) -> None:
    _seed(primary, embedder)
    data = await _call(
        build(tmp_path, [primary], embedder),
        {"query": _IDENTIFIER, "recency_half_life_days": 30},
    )
    assert data["search_mode"] == "hybrid"
    assert len(data["results"]) == 10


async def test_recency_reorders_a_default_search_routed_to_hybrid(
    tmp_path, primary, embedder
) -> None:
    """The default (``auto``) sends "gamma OPS-0001" to hybrid. Neither word matches either
    thought, so only recency can put the newer, less similar thought first."""
    from datetime import UTC, datetime, timedelta

    old_content = "[Note] alpha"
    old = primary.capture(
        content=old_content,
        embedding=embedder.embed(old_content),
        created_at=datetime.now(UTC) - timedelta(days=365),
    )
    new_content = "[Decision] beta"
    new = primary.capture(content=new_content, embedding=embedder.embed(new_content))
    server = _single(tmp_path, [primary], embedder)

    plain = await _call(server, {"query": "gamma OPS-0001"})
    recent = await _call(server, {"query": "gamma OPS-0001", "recency_half_life_days": 30})

    assert plain["search_mode"] == recent["search_mode"] == "hybrid"
    assert _result_ids(plain) == [str(old.id), str(new.id)]
    assert _result_ids(recent) == [str(new.id), str(old.id)]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_recency_with_auto_is_accepted_when_it_routes_to_semantic(
    tmp_path, primary, embedder, build
) -> None:
    _seed(primary, embedder)
    data = await _call(
        build(tmp_path, [primary], embedder),
        {"query": _PROSE, "recency_half_life_days": 30},
    )
    assert data["search_mode"] == "semantic"
    assert len(data["results"]) == 10


@pytest.mark.parametrize("build", _BUILDERS)
async def test_default_search_lifts_the_identifier_vector_search_ranks_too_low(
    tmp_path, primary, embedder, build
) -> None:
    target = _seed(primary, embedder)
    server = build(tmp_path, [primary], embedder)

    hybrid = await _call(server, {"query": _IDENTIFIER})
    semantic = await _call(server, {"query": _IDENTIFIER, "mode": "semantic"})

    assert target in _result_ids(hybrid)
    assert target not in _result_ids(semantic)
    row = next(row for row in hybrid["results"] if row["id"] == target)
    assert row["matched_by"] == ["keyword", "semantic"]
    assert row["similarity"] == pytest.approx(_DECISION_COSINE, abs=1e-5)
    assert row["score"] > 0


# === validation at the boundary ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_invalid_mode_is_rejected(tmp_path, primary, embedder, build) -> None:
    async with Client(build(tmp_path, [primary], embedder)) as client:
        with pytest.raises(ToolError, match=r"mode[\s\S]*Input should be 'auto'"):
            await client.call_tool("search_thoughts", {"query": "anything", "mode": "fuzzy"})


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize("half_life", [0, -1.5])
async def test_non_positive_recency_is_rejected(
    tmp_path, primary, embedder, build, half_life
) -> None:
    async with Client(build(tmp_path, [primary], embedder)) as client:
        with pytest.raises(ToolError, match="recency_half_life_days"):
            await client.call_tool(
                "search_thoughts", {"query": "anything", "recency_half_life_days": half_life}
            )


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize("mode", ["semantic", "keyword"])
async def test_recency_outside_hybrid_is_rejected(tmp_path, primary, embedder, build, mode) -> None:
    async with Client(build(tmp_path, [primary], embedder)) as client:
        with pytest.raises(ToolError, match="recency_half_life_days"):
            await client.call_tool(
                "search_thoughts",
                {"query": "anything", "mode": mode, "recency_half_life_days": 30},
            )


_CROSS_VAULT = {"vault": "*"}


@pytest.mark.parametrize(
    ("build", "search_filter"),
    [
        pytest.param(_single, None, id="build_server"),
        pytest.param(_multi, None, id="multivault-primary"),
        pytest.param(_multi, _CROSS_VAULT, id="multivault-cross-vault"),
    ],
)
@pytest.mark.parametrize("query", [chr(0xD800), f"{_IDENTIFIER} {chr(0xDFFF)} tail"])
async def test_lone_surrogate_query_fails_validation_before_storage(
    tmp_path, primary, embedder, monkeypatch, build, search_filter, query
) -> None:
    storage_calls: list[dict[str, Any]] = []

    def recording_search(**kwargs: Any) -> Any:
        storage_calls.append(kwargs)
        raise AssertionError("storage was reached")

    monkeypatch.setattr(primary, "search", recording_search)
    arguments: dict[str, Any] = {"query": query}
    if search_filter is not None:
        arguments["filter"] = search_filter
    async with Client(build(tmp_path, [primary], embedder)) as client:
        with pytest.raises(ToolError, match="query"):
            await client.call_tool("search_thoughts", arguments)
    assert storage_calls == []
    assert embedder.calls == []


# === the cross-vault branch ===


@pytest.mark.parametrize(
    ("mode", "finds_target"), [("hybrid", True), ("keyword", True), ("semantic", False)]
)
async def test_cross_vault_search_passes_the_mode_and_text_to_every_vault(
    tmp_path, primary, embedder, mode, finds_target
) -> None:
    second = _vault_storage(tmp_path, "second")
    try:
        _seed(primary, embedder)
        target = _seed(second, embedder)
        server = _multi(tmp_path, [primary, second], embedder)
        data = await _call(server, {"query": _IDENTIFIER, "mode": mode, "filter": _CROSS_VAULT})
    finally:
        second.close()
    assert (target in _result_ids(data)) is finds_target
    assert data["search_mode"] == mode
    # The cross-vault response already used ``mode_used`` for the aggregator's execution
    # mode before search modes existed; that key keeps its meaning.
    assert data["mode_used"] == "ATTACH"


@pytest.mark.parametrize(("query", "resolved"), [(_IDENTIFIER, "hybrid"), (_PROSE, "semantic")])
async def test_cross_vault_auto_reports_the_resolved_mode(
    tmp_path, primary, embedder, query, resolved
) -> None:
    second = _vault_storage(tmp_path, "second")
    try:
        _seed(primary, embedder)
        _seed(second, embedder)
        server = _multi(tmp_path, [primary, second], embedder)
        data = await _call(server, {"query": query, "filter": _CROSS_VAULT})
    finally:
        second.close()
    assert data["search_mode"] == resolved
    assert data["mode_used"] == "ATTACH"


async def test_cross_vault_hybrid_merge_follows_the_fused_ranking(
    tmp_path, primary, embedder
) -> None:
    """Each vault's decision thought tops its own fused ranking, so the merge puts the two
    first, although every distractor has the higher cosine (1.0 against 0.9)."""
    second = _vault_storage(tmp_path, "second")
    try:
        first_target = _seed(primary, embedder)
        second_target = _seed(second, embedder)
        server = _multi(tmp_path, [primary, second], embedder)
        data = await _call(server, {"query": _IDENTIFIER, "filter": _CROSS_VAULT})
    finally:
        second.close()
    assert set(_result_ids(data)[:2]) == {first_target, second_target}
    similarities = [row["similarity"] for row in data["results"]]
    assert similarities != sorted(similarities, reverse=True)


# === an embedder that fails ===

_SEARCH_PATHS = [
    pytest.param(_single, None, id="build_server"),
    pytest.param(_multi, None, id="multivault-primary"),
    pytest.param(_multi, _CROSS_VAULT, id="multivault-cross-vault"),
]


def _failing_embedder_arguments(mode: str, search_filter: dict[str, Any] | None) -> dict[str, Any]:
    arguments: dict[str, Any] = {"query": _IDENTIFIER, "mode": mode}
    if search_filter is not None:
        arguments["filter"] = search_filter
    return arguments


@pytest.mark.parametrize(("build", "search_filter"), _SEARCH_PATHS)
async def test_keyword_search_runs_without_similarity_when_the_embedder_fails(
    tmp_path, primary, caplog, build, search_filter
) -> None:
    target = _seed(primary, _DistantDecisionEmbedder())
    server = build(tmp_path, [primary], _FailingEmbedder())
    with caplog.at_level(logging.WARNING):
        data = await _call(server, _failing_embedder_arguments("keyword", search_filter))
    assert target in _result_ids(data)
    assert data["search_mode"] == "keyword"
    assert [row["similarity"] for row in data["results"]] == [0.0] * len(data["results"])
    assert any("without similarity" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(("build", "search_filter"), _SEARCH_PATHS)
@pytest.mark.parametrize("mode", ["semantic", "hybrid", "auto"])
async def test_other_search_modes_still_fail_when_the_embedder_fails(
    tmp_path, primary, build, search_filter, mode
) -> None:
    _seed(primary, _DistantDecisionEmbedder())
    server = build(tmp_path, [primary], _FailingEmbedder())
    with pytest.raises(ToolError, match="embedding model unavailable"):
        await _call(server, _failing_embedder_arguments(mode, search_filter))
