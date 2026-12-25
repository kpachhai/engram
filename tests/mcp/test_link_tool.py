"""``link_thoughts`` and the link-aware inputs and outputs, end to end through ``fastmcp.Client``.

An assistant links one thought to another (``relates_to``, ``resolves``, ``derived_from``),
sees the links and backlinks on ``fetch``, attaches links at capture, lists the Frictions
nothing resolves with ``filter.unresolved``, and asks hybrid search to add the thoughts one
link away from its results. Both server builders carry all of it and act on the primary vault.
"""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from ruamel.yaml import YAML

from engram.config.models import (
    AggregatorConfig,
    CaptureConfig,
    EffectiveConfig,
    SyncConfig,
)
from engram.errors import ThoughtNotFoundError
from engram.mcp.deps import HandlerDeps
from engram.mcp.server import build_multivault_server, build_server
from engram.mcp.tools import capture_thought_handler, supersede_thought_handler
from engram.models.frontmatter import ThoughtLink
from engram.models.mcp import (
    CaptureInput,
    CaptureInputMetadata,
    Filter,
    SupersedeInput,
    SupersedeOutput,
)
from engram.models.thought import Thought
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage
from engram.storage.markdown import split_frontmatter
from engram.storage.sqlite_queries import outgoing_links

_DIM = 4
_QUERY = [1.0, 0.0, 0.0, 0.0]
_NEAR = [0.99, (1 - 0.99**2) ** 0.5, 0.0, 0.0]
_FAR = [0.0, 0.0, 1.0, 0.0]
_DISTRACTORS = 30
_LINK_TYPES = {"relates_to", "resolves", "derived_from"}


class _ShapeEmbedder:
    """Places a text by its prefix: notes near the query axis, resolutions and lessons far
    from it, everything else (queries, frictions) on it."""

    dimension: int = _DIM
    model_name: str = "stub-model"

    def embed(self, text: str) -> list[float]:
        if text.startswith("[Note]"):
            return list(_NEAR)
        if text.startswith(("[Resolution]", "[Lesson]")):
            return list(_FAR)
        return list(_QUERY)

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


def _storage(root: Path, name: str = "primary") -> VaultStorage:
    return VaultStorage(
        thoughts_dir=root / name / "thoughts",
        index_db_path=root / name / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name=name,
    )


@pytest.fixture
def vault(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    storage = _storage(tmp_path)
    yield storage
    storage.close()


@pytest.fixture
def second(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    storage = _storage(tmp_path, "second")
    yield storage
    storage.close()


def _single(storage: VaultStorage, *, others: dict[str, VaultStorage] | None = None) -> Any:
    del others
    return build_server(storage, _ShapeEmbedder(), default_user="link-tester")


def _multi(storage: VaultStorage, *, others: dict[str, VaultStorage] | None = None) -> Any:
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    for name, other in (others or {}).items():
        registry.mount(name=name, storage=other, role="read-only")
    root = storage.thoughts_dir.parent
    config = EffectiveConfig(
        default_user="link-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=CaptureConfig(),
    )
    embedder = _ShapeEmbedder()
    deps = HandlerDeps(
        registry=registry,
        embedder=embedder,
        config=config,
    )
    return build_multivault_server(registry, embedder, deps, default_user="link-tester")


_BUILDERS = [pytest.param(_single, id="build_server"), pytest.param(_multi, id="multivault")]


async def _call(server: FastMCP[Any], tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    data = result.structured_content
    assert isinstance(data, dict)
    return data


async def _link(server: FastMCP[Any], source: Any, target: Any, **extra: Any) -> dict[str, Any]:
    return await _call(
        server, "link_thoughts", {"from_id": str(source), "to_id": str(target), **extra}
    )


def _capture(storage: VaultStorage, content: str, **overrides: Any) -> Thought:
    return storage.capture(content=content, embedding=_ShapeEmbedder().embed(content), **overrides)


def _file_links(path: Path) -> list[dict[str, str]]:
    split = split_frontmatter(path.read_text(encoding="utf-8"))
    assert split is not None
    loaded = YAML(typ="safe").load(split[0])
    return list(loaded.get("links") or [])


def _ids(data: dict[str, Any]) -> list[str]:
    return [row["id"] for row in data["results"]]


# === the advertised surface ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_link_thoughts_is_listed_with_its_typed_inputs(vault, build) -> None:
    async with Client(build(vault)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    assert "link_thoughts" in tools
    schema = tools["link_thoughts"].inputSchema
    properties = schema["properties"]
    assert set(properties) == {"from_id", "to_id", "link_type", "remove"}
    assert set(schema["required"]) == {"from_id", "to_id"}
    assert set(properties["link_type"]["enum"]) == _LINK_TYPES
    assert properties["link_type"]["default"] == "relates_to"
    assert properties["remove"]["default"] is False
    description = tools["link_thoughts"].description or ""
    for link_type in _LINK_TYPES:
        assert link_type in description


@pytest.mark.parametrize("build", _BUILDERS)
async def test_every_required_write_parameter_is_described(vault, build) -> None:
    """A required parameter without a description leaves the client guessing, on ``confirm`` too."""
    async with Client(build(vault)) as client:
        tools = {t.name: t.inputSchema for t in await client.list_tools()}
    for name in ("delete_thought", "supersede_thought", "link_thoughts", "verify_thought"):
        for parameter in tools[name]["required"]:
            assert tools[name]["properties"][parameter].get("description"), f"{name}.{parameter}"


@pytest.mark.parametrize("build", _BUILDERS)
async def test_search_lists_expand_links_and_the_filter_lists_unresolved(vault, build) -> None:
    async with Client(build(vault)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    search = tools["search_thoughts"].inputSchema
    expand = search["properties"]["expand_links"]
    assert expand["default"] is False
    assert "hybrid" in expand["description"]
    # The listed schema inlines the Filter model as the object branch of ``anyOf``.
    filter_model = next(
        branch for branch in search["properties"]["filter"]["anyOf"] if "properties" in branch
    )
    unresolved = filter_model["properties"]["unresolved"]
    assert "resolves" in unresolved["description"]
    assert "expand_links" in (tools["search_thoughts"].description or "")
    fetch_description = tools["fetch"].description or ""
    assert "backlinks" in fetch_description


# === link, see it, unlink ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_link_round_trip_shows_links_and_backlinks_on_fetch(vault, build) -> None:
    friction = _capture(vault, "[Friction] the cache misses on every run")
    resolution = _capture(vault, "[Resolution] key the cache on the lockfile hash")
    server = build(vault)

    added = await _link(server, resolution.id, friction.id, link_type="resolves")
    again = await _link(server, resolution.id, friction.id, link_type="resolves")

    assert added["changed"] is True
    assert added["from_id"] == str(resolution.id)
    assert added["to_id"] == str(friction.id)
    assert added["link_type"] == "resolves"
    assert again["changed"] is False
    assert "already" in again["message"]
    source = await _call(server, "fetch", {"id": str(resolution.id)})
    target = await _call(server, "fetch", {"id": str(friction.id)})
    assert source["links"] == [{"id": str(friction.id), "type": "resolves"}]
    assert source["backlinks"] == []
    assert target["links"] == []
    assert target["backlinks"] == [{"id": str(resolution.id), "type": "resolves"}]

    removed = await _link(server, resolution.id, friction.id, link_type="resolves", remove=True)
    removed_again = await _link(
        server, resolution.id, friction.id, link_type="resolves", remove=True
    )

    assert removed["changed"] is True
    assert removed_again["changed"] is False
    assert "nothing changed" in removed_again["message"]
    target_after = await _call(server, "fetch", {"id": str(friction.id)})
    assert target_after["backlinks"] == []


@pytest.mark.parametrize("build", _BUILDERS)
async def test_link_type_defaults_to_relates_to(vault, build) -> None:
    first = _capture(vault, "[Lesson] first")
    second_thought = _capture(vault, "[Lesson] second")
    data = await _link(build(vault), first.id, second_thought.id)
    assert data["changed"] is True
    assert data["link_type"] == "relates_to"
    assert _file_links(first.file_path) == [{"to": str(second_thought.id), "type": "relates_to"}]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_an_unknown_link_type_is_rejected_by_validation(vault, build) -> None:
    first = _capture(vault, "[Lesson] first")
    second_thought = _capture(vault, "[Lesson] second")
    async with Client(build(vault)) as client:
        with pytest.raises(ToolError, match="link_type"):
            await client.call_tool(
                "link_thoughts",
                {
                    "from_id": str(first.id),
                    "to_id": str(second_thought.id),
                    "link_type": "contradicts",
                },
            )
    assert _file_links(first.file_path) == []


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_link_to_an_unknown_thought_is_refused_with_a_message(vault, build) -> None:
    source = _capture(vault, "[Lesson] source")
    before = source.file_path.read_bytes()
    missing = uuid4()
    data = await _link(build(vault), source.id, missing)
    assert data["changed"] is False
    assert data["message"].startswith("Not found")
    assert str(missing) in data["message"]
    assert source.file_path.read_bytes() == before


def _superseded(storage: VaultStorage) -> tuple[Thought, str]:
    """A thought superseded by another; the replacement's id."""
    old = _capture(storage, "[Decision] retry three times")
    new, _archived = storage.supersede(old.id, new_content="[Decision] retry twice")
    return old, str(new.id)


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize("end", ["to", "from"])
async def test_a_link_naming_a_superseded_thought_names_its_replacement(vault, build, end) -> None:
    other = _capture(vault, "[Lesson] another thought")
    old, new_id = _superseded(vault)
    source, target = (other.id, old.id) if end == "to" else (old.id, other.id)

    data = await _link(build(vault), source, target)

    assert data["changed"] is False
    assert data["message"].startswith("Not found")
    assert f"{old.id} was superseded by {new_id}; use that id" in data["message"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_superseding_a_superseded_thought_names_its_replacement(vault, build) -> None:
    old, new_id = _superseded(vault)
    data = await _call(
        build(vault), "supersede_thought", {"id": str(old.id), "content": "[Decision] once"}
    )
    assert data["superseded"] is False
    assert f"{old.id} was superseded by {new_id}; use that id" in data["message"]
    assert "no replacement was written" in data["message"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_capture_linking_to_a_superseded_thought_names_its_replacement(vault, build) -> None:
    old, new_id = _superseded(vault)
    before = sorted(vault.thoughts_dir.rglob("*.md"))
    async with Client(build(vault)) as client:
        with pytest.raises(ToolError) as refused:
            await client.call_tool(
                "capture_thought",
                {
                    "content": "[Resolution] points at the old decision",
                    "metadata": {"links": [{"to": str(old.id), "type": "relates_to"}]},
                },
            )
    assert f"{old.id} was superseded by {new_id}; use that id" in str(refused.value)
    assert sorted(vault.thoughts_dir.rglob("*.md")) == before


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_self_link_is_refused_with_a_message(vault, build) -> None:
    thought = _capture(vault, "[Lesson] alone")
    data = await _link(build(vault), thought.id, thought.id)
    assert data["changed"] is False
    assert data["message"].startswith("Refused")
    assert _file_links(thought.file_path) == []


async def test_a_read_only_vault_refuses_with_a_message(vault) -> None:
    first = _capture(vault, "[Lesson] first")
    second_thought = _capture(vault, "[Lesson] second")
    vault.set_read_only_role(read_only=True)
    data = await _link(_single(vault), first.id, second_thought.id)
    assert data["changed"] is False
    assert "read-only" in data["message"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_fetch_of_an_unknown_id_has_no_links(vault, build) -> None:
    data = await _call(build(vault), "fetch", {"id": str(uuid4())})
    assert data["thought"] is None
    assert data["links"] == []
    assert data["backlinks"] == []


async def test_multivault_refuses_a_link_to_a_thought_in_another_vault(vault, second) -> None:
    source = _capture(vault, "[Lesson] in the primary")
    elsewhere = _capture(second, "[Lesson] in the second vault")
    server = _multi(vault, others={"second": second})

    data = await _link(server, source.id, elsewhere.id)

    assert data["changed"] is False
    assert data["message"].startswith("Not found")
    assert "'second'" in data["message"]
    assert _file_links(source.file_path) == []


async def test_multivault_acts_on_the_primary_only(vault, second) -> None:
    first = _capture(second, "[Lesson] first in the second vault")
    other = _capture(second, "[Lesson] other in the second vault")
    server = _multi(vault, others={"second": second})

    data = await _link(server, first.id, other.id)

    assert data["changed"] is False
    assert "'second'" in data["message"]
    assert outgoing_links(second.conn, first.id) == []


# === capture with links ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_capture_stores_the_links_it_is_given(vault, build) -> None:
    friction = _capture(vault, "[Friction] deploys hang on the migration lock")
    server = build(vault)

    captured = await _call(
        server,
        "capture_thought",
        {
            "content": "[Resolution] release the lock before the health check",
            "metadata": {"links": [{"to": str(friction.id), "type": "resolves"}]},
        },
    )

    fetched = await _call(server, "fetch", {"id": captured["id"]})
    assert fetched["links"] == [{"id": str(friction.id), "type": "resolves"}]
    target = await _call(server, "fetch", {"id": str(friction.id)})
    assert target["backlinks"] == [{"id": captured["id"], "type": "resolves"}]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_capture_with_a_link_to_an_unknown_thought_writes_nothing(vault, build) -> None:
    before = sorted(vault.thoughts_dir.rglob("*.md"))
    async with Client(build(vault)) as client:
        with pytest.raises(ToolError, match="no thought"):
            await client.call_tool(
                "capture_thought",
                {
                    "content": "[Resolution] points at nothing",
                    "metadata": {"links": [{"to": str(uuid4()), "type": "resolves"}]},
                },
            )
    assert sorted(vault.thoughts_dir.rglob("*.md")) == before


class _YieldingEmbedder(_ShapeEmbedder):
    """Yields to the event loop while embedding, as FastEmbed's ``aembed`` (a thread) does."""

    async def aembed(self, text: str) -> list[float]:
        await asyncio.sleep(0.05)
        return self.embed(text)


async def test_a_capture_whose_link_target_is_superseded_meanwhile_writes_nothing(vault) -> None:
    """The target is checked again after the embedding, right before the write.

    A supersede that runs while the capture waits for its embedding archives the target; a
    Resolution written then would resolve an archived Friction and leave the replacement
    listed as unresolved.
    """
    friction = _capture(vault, "[Friction] the nightly export times out")
    capture = capture_thought_handler(
        vault,
        _YieldingEmbedder(),
        payload=CaptureInput(
            content="[Resolution] raised the export timeout to 30 minutes",
            metadata=CaptureInputMetadata(links=[ThoughtLink(to=friction.id, type="resolves")]),
        ),
    )
    supersede = supersede_thought_handler(
        vault,
        _ShapeEmbedder(),
        payload=SupersedeInput(
            id=friction.id, content="[Friction] the nightly export times out after 10 minutes"
        ),
    )

    captured, superseded = await asyncio.gather(capture, supersede, return_exceptions=True)

    assert isinstance(superseded, SupersedeOutput)
    assert superseded.superseded is True
    assert isinstance(captured, ThoughtNotFoundError)
    resolutions, total = vault.list_thoughts(filter_=Filter(prefix="Resolution"))
    assert (resolutions, total) == ([], 0)
    assert not list((vault.thoughts_dir / "resolution").rglob("*.md"))
    unresolved, _ = vault.list_thoughts(filter_=Filter(prefix="Friction", unresolved=True))
    assert [str(thought.id) for thought in unresolved] == [str(superseded.new_id)]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_duplicate_capture_adds_its_links_to_the_stored_thought(vault, build) -> None:
    friction = _capture(vault, "[Friction] flaky test on the sync path")
    stored = _capture(vault, "[Resolution] pin the clock in the sync tests")
    server = build(vault)

    data = await _call(
        server,
        "capture_thought",
        {
            "content": "[Resolution] pin the clock in the sync tests",
            "metadata": {"links": [{"to": str(friction.id), "type": "resolves"}]},
        },
    )

    assert data["deduplicated"] is True
    assert data["id"] == str(stored.id)
    assert outgoing_links(vault.conn, stored.id) == [(str(friction.id), "resolves")]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_duplicate_capture_cannot_link_the_thought_to_itself(vault, build) -> None:
    stored = _capture(vault, "[Lesson] already here")
    before = stored.file_path.read_bytes()
    async with Client(build(vault)) as client:
        with pytest.raises(ToolError, match="itself"):
            await client.call_tool(
                "capture_thought",
                {
                    "content": "[Lesson] already here",
                    "metadata": {
                        "tags": ["new"],
                        "links": [{"to": str(stored.id), "type": "relates_to"}],
                    },
                },
            )
    assert stored.file_path.read_bytes() == before


@pytest.mark.parametrize("build", _BUILDERS)
async def test_supersede_takes_links_in_its_metadata(vault, build) -> None:
    old = _capture(vault, "[Decision] retry three times")
    basis = _capture(vault, "[Lesson] the third retry never succeeds")
    data = await _call(
        build(vault),
        "supersede_thought",
        {
            "id": str(old.id),
            "content": "[Decision] retry twice",
            "metadata": {"links": [{"to": str(basis.id), "type": "derived_from"}]},
        },
    )
    assert data["superseded"] is True
    assert outgoing_links(vault.conn, data["new_id"]) == [(str(basis.id), "derived_from")]


# === filter.unresolved ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_list_thoughts_finds_the_frictions_nothing_resolves(vault, build) -> None:
    open_friction = _capture(vault, "[Friction] nobody fixed this")
    closed_friction = _capture(vault, "[Friction] this one was fixed")
    resolution = _capture(vault, "[Resolution] the fix")
    server = build(vault)
    await _link(server, resolution.id, closed_friction.id, link_type="resolves")

    data = await _call(
        server, "list_thoughts", {"filter": {"prefix": "Friction", "unresolved": True}}
    )

    assert _ids(data) == [str(open_friction.id)]
    assert data["total_count"] == 1


# === expand_links ===


def _linked_corpus(storage: VaultStorage) -> tuple[Thought, Thought]:
    """A seed both legs find, thirty distractors, and a resolution neither leg finds."""
    seed = _capture(storage, "[Friction] quokkaweb timeout spikes")
    for number in range(_DISTRACTORS):
        _capture(storage, f"[Note] background remark {number}")
    fixed = _capture(storage, "[Resolution] raised the client deadline")
    storage.add_link(fixed.id, seed.id, "resolves")
    return seed, fixed


@pytest.mark.parametrize("build", _BUILDERS)
async def test_expand_links_adds_a_linked_thought_neither_leg_found(vault, build) -> None:
    seed, fixed = _linked_corpus(vault)
    server = build(vault)
    arguments = {"query": "quokkaweb timeout", "k": 4, "mode": "hybrid"}

    plain = await _call(server, "search_thoughts", arguments)
    expanded = await _call(server, "search_thoughts", {**arguments, "expand_links": True})

    assert str(fixed.id) not in _ids(plain)
    assert _ids(expanded)[0] == str(seed.id)
    row = next(row for row in expanded["results"] if row["id"] == str(fixed.id))
    assert row["matched_by"] == ["link"]
    assert len(expanded["results"]) == 4


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize("mode", ["semantic", "keyword"])
async def test_expand_links_outside_hybrid_is_rejected(vault, build, mode) -> None:
    async with Client(build(vault)) as client:
        with pytest.raises(ToolError, match="expand_links"):
            await client.call_tool(
                "search_thoughts", {"query": "anything", "mode": mode, "expand_links": True}
            )


@pytest.mark.parametrize("build", _BUILDERS)
async def test_expand_links_with_auto_is_ignored_when_it_routes_to_semantic(vault, build) -> None:
    _seed, fixed = _linked_corpus(vault)
    data = await _call(
        build(vault),
        "search_thoughts",
        {"query": "quokkaweb timeout", "k": 4, "expand_links": True},
    )
    assert data["search_mode"] == "semantic"
    assert str(fixed.id) not in _ids(data)


async def test_cross_vault_expansion_never_returns_a_block_neighbour(vault, second) -> None:
    """The second vault is empty, so every row is the primary's: k // 2 = 3 neighbour slots,
    two linked neighbours. A block neighbour let through the push-down would take a slot and
    then be stripped after the merge, leaving five rows instead of six."""
    seed, fixed = _linked_corpus(vault)
    blocked = _capture(vault, "[Resolution] the private workaround", portability="block")
    vault.add_link(blocked.id, seed.id, "resolves")
    server = _multi(vault, others={"second": second})

    data = await _call(
        server,
        "search_thoughts",
        {
            "query": "quokkaweb timeout",
            "k": 6,
            "mode": "hybrid",
            "expand_links": True,
            "filter": {"vault": "*"},
        },
    )

    assert str(fixed.id) in _ids(data)
    assert str(blocked.id) not in _ids(data)
    assert len(data["results"]) == 6


# === one rewrite per change, and links supersede could not move ===


class _StubCoordinator:
    def __init__(self) -> None:
        self.paths: list[Path] = []

    def enqueue(self, path: Path, **_kwargs: object) -> None:
        self.paths.append(path)


async def test_a_duplicate_capture_with_several_links_rewrites_the_file_once(
    vault, monkeypatch
) -> None:
    stored = _capture(vault, "[Lesson] stored once")
    targets = [_capture(vault, f"[Lesson] target {number}") for number in range(3)]
    coordinator = _StubCoordinator()
    vault.set_sync_coordinator(coordinator)
    from engram.storage import markdown

    real_write = markdown.write_thought
    writes: list[Path] = []

    def counting_write(thought: Thought, **kwargs: Any) -> Path:
        writes.append(thought.file_path)
        return real_write(thought, **kwargs)

    monkeypatch.setattr("engram.storage.facade.write_thought", counting_write)
    payload = CaptureInput(
        content="[Lesson] stored once",
        metadata=CaptureInputMetadata(
            links=[ThoughtLink(to=target.id, type="relates_to") for target in targets]
        ),
    )

    result = await capture_thought_handler(vault, _ShapeEmbedder(), payload=payload)

    assert result.deduplicated is True
    assert writes == [stored.file_path]
    assert coordinator.paths == [stored.file_path]
    assert len(outgoing_links(vault.conn, stored.id)) == 3


@pytest.mark.parametrize("build", _BUILDERS)
async def test_supersede_names_the_links_it_could_not_move(vault, build, monkeypatch) -> None:
    friction = _capture(vault, "[Friction] the queue stalls overnight")
    resolution = _capture(vault, "[Resolution] restart the consumer on a timer")
    vault.add_link(resolution.id, friction.id, "resolves")
    from engram.storage import markdown

    real_write = markdown.write_thought

    def refuse_the_resolution(thought: Thought, **kwargs: Any) -> Path:
        if thought.id == resolution.id:
            raise OSError("disk full")
        return real_write(thought, **kwargs)

    monkeypatch.setattr("engram.storage.facade.write_thought", refuse_the_resolution)

    data = await _call(
        build(vault),
        "supersede_thought",
        {"id": str(friction.id), "content": "[Friction] the queue stalls at 02:00"},
    )

    assert data["superseded"] is True
    assert str(resolution.id) in data["message"]
    assert "link_thoughts" in data["message"]
