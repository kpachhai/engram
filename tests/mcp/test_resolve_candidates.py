"""``capture_thought`` lists the open loops a new ``[Resolution]`` may close.

A new Resolution capture that names nothing it resolves comes back with
``resolve_candidates``: the open loops in the vault it lands in that nothing resolves
yet, closest in meaning first, or newest first when no embedding is available.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from engram.config.models import (
    AggregatorConfig,
    BriefConfig,
    CaptureConfig,
    EffectiveConfig,
    SyncConfig,
)
from engram.errors import EmbeddingError
from engram.mcp.deps import HandlerDeps
from engram.mcp.server import build_multivault_server, build_server
from engram.mcp.tools import capture_thought_handler
from engram.models.frontmatter import Portability, ThoughtLink
from engram.models.mcp import CaptureInput, CaptureInputMetadata, CaptureOutput
from engram.models.thought import Thought
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage

DIM = 16
#: The slot every text the embedder does not know lands in.
_UNKNOWN_SLOT = DIM - 1
_NOW = datetime.now(UTC)


def _one_hot(slot: int) -> list[float]:
    vector = [0.0] * DIM
    vector[slot] = 1.0
    return vector


class _SlotEmbedder:
    """Maps known texts to one-hot vectors; unknown text goes to the last slot."""

    dimension: int = DIM
    model_name: str = "slot-test"

    def __init__(self, slots: dict[str, int] | None = None, *, failing: bool = False) -> None:
        self.slots = dict(slots or {})
        self.failing = failing

    def embed(self, text: str) -> list[float]:
        if self.failing:
            raise EmbeddingError("embedding model unavailable")
        return _one_hot(self.slots.get(text, _UNKNOWN_SLOT))

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(text) for text in texts]

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


def _storage(root: Path) -> VaultStorage:
    return VaultStorage(
        thoughts_dir=root / "thoughts",
        index_db_path=root / ".indexes" / "engram.db",
        embedding_dim=DIM,
    )


@pytest.fixture
def vault(tmp_path: Path):
    storage = _storage(tmp_path)
    yield storage
    storage.close()


def _seed(
    storage: VaultStorage,
    content: str,
    *,
    slot: int = _UNKNOWN_SLOT,
    days_ago: float = 1,
    portability: Portability = "portable",
    links: Sequence[ThoughtLink] | None = None,
) -> Thought:
    return storage.capture(
        content=content,
        portability=portability,
        embedding=_one_hot(slot),
        created_at=_NOW - timedelta(days=days_ago),
        links=links,
    )


def run_capture(
    storage: VaultStorage,
    content: str,
    *,
    vector_slot: int = _UNKNOWN_SLOT,
    open_loop_prefixes: Sequence[str] = ("Action Item", "Parked"),
    config: CaptureConfig | None = None,
    links: list[ThoughtLink] | None = None,
    failing: bool = False,
) -> CaptureOutput:
    embedder = _SlotEmbedder({content: vector_slot}, failing=failing)
    metadata = CaptureInputMetadata(links=links) if links else None
    return asyncio.run(
        capture_thought_handler(
            storage,
            embedder,
            payload=CaptureInput(content=content, metadata=metadata),
            capture_config=config,
            open_loop_prefixes=open_loop_prefixes,
        )
    )


def _ids(out: CaptureOutput) -> list[str]:
    return [str(candidate.id) for candidate in out.resolve_candidates]


def test_a_resolution_lists_open_loops_nothing_resolves_closest_first(vault):
    loop_a = str(_seed(vault, "[Action Item] rotate the signing key", slot=1).id)
    loop_b = str(_seed(vault, "[Parked] try a second index format", slot=2).id)
    loop_c = str(_seed(vault, "[Friction] the reindex takes too long", slot=3).id)
    lesson = str(_seed(vault, "[Lesson] keys rotate yearly", slot=1).id)
    out = run_capture(vault, "[Resolution] fixed it", vector_slot=1)
    ids = _ids(out)
    assert ids[0] == loop_a
    assert set(ids) == {loop_a, loop_b, loop_c}
    assert lesson not in ids
    prefixes = {str(candidate.id): candidate.prefix for candidate in out.resolve_candidates}
    assert prefixes == {loop_a: "Action Item", loop_b: "Parked", loop_c: "Friction"}


def test_a_lowercase_resolution_marker_gets_candidates(vault):
    loop = str(_seed(vault, "[Action Item] rotate the signing key", slot=1).id)
    out = run_capture(vault, "[resolution] rotated it", vector_slot=1)
    assert _ids(out) == [loop]


def test_a_loop_already_resolved_is_not_a_candidate(vault):
    resolved = _seed(vault, "[Action Item] rotate the signing key", slot=1)
    _seed(
        vault,
        "[Resolution] rotated the key last week",
        slot=4,
        links=[ThoughtLink(to=resolved.id, type="resolves")],
    )
    still_open = str(_seed(vault, "[Parked] try a second index format", slot=2).id)
    ids = _ids(run_capture(vault, "[Resolution] fixed it", vector_slot=1))
    assert str(resolved.id) not in ids
    assert still_open in ids


def test_a_resolution_that_names_what_it_resolves_gets_none(vault):
    loop = _seed(vault, "[Action Item] rotate the signing key", slot=1)
    _seed(vault, "[Parked] try a second index format", slot=2)
    out = run_capture(
        vault,
        "[Resolution] rotated it",
        vector_slot=1,
        links=[ThoughtLink(to=loop.id, type="resolves")],
    )
    assert out.resolve_candidates == []


def test_a_lesson_capture_gets_none(vault):
    _seed(vault, "[Action Item] rotate the signing key", slot=1)
    out = run_capture(vault, "[Lesson] rotate keys before they expire", vector_slot=1)
    assert out.resolve_candidates == []


def test_no_open_loop_prefixes_means_none(vault):
    _seed(vault, "[Action Item] rotate the signing key", slot=1)
    _seed(vault, "[Friction] the reindex takes too long", slot=3)
    out = run_capture(vault, "[Resolution] fixed it", vector_slot=1, open_loop_prefixes=())
    assert out.resolve_candidates == []


def test_max_zero_turns_candidates_off(vault):
    _seed(vault, "[Action Item] rotate the signing key", slot=1)
    out = run_capture(
        vault,
        "[Resolution] fixed it",
        vector_slot=1,
        config=CaptureConfig(resolve_candidates_max=0),
    )
    assert out.resolve_candidates == []


def test_max_caps_the_list(vault):
    for slot in range(1, 6):
        _seed(vault, f"[Action Item] open task number {slot}", slot=slot)
    out = run_capture(
        vault,
        "[Resolution] fixed it",
        vector_slot=1,
        config=CaptureConfig(resolve_candidates_max=2),
    )
    assert len(out.resolve_candidates) == 2


def test_without_an_embedding_candidates_are_the_newest_open_loops(vault):
    oldest = str(_seed(vault, "[Action Item] oldest loop", slot=1, days_ago=3).id)
    middle = str(_seed(vault, "[Parked] middle loop", slot=2, days_ago=2).id)
    newest = str(_seed(vault, "[Friction] newest loop", slot=3, days_ago=1).id)
    out = run_capture(vault, "[Resolution] fixed it", failing=True)
    assert _ids(out) == [newest, middle, oldest]


def test_a_duplicate_resolution_gets_none(vault):
    _seed(vault, "[Action Item] rotate the signing key", slot=1)
    first = run_capture(vault, "[Resolution] fixed it", vector_slot=1)
    assert first.resolve_candidates != []
    second = run_capture(vault, "[Resolution] fixed it", vector_slot=1)
    assert second.deduplicated is True
    assert second.resolve_candidates == []


def test_a_block_candidate_is_listed_without_a_preview(vault):
    blocked = str(
        _seed(vault, "[Action Item] rotate the private key", slot=1, portability="block").id
    )
    parked = str(_seed(vault, "[Parked] try a second index format", slot=2).id)
    out = run_capture(vault, "[Resolution] fixed it", vector_slot=1)
    by_id = {str(candidate.id): candidate for candidate in out.resolve_candidates}
    assert blocked in by_id
    assert by_id[blocked].preview is None
    assert parked in by_id
    parked_preview = by_id[parked].preview
    assert isinstance(parked_preview, str)
    assert parked_preview


def test_a_probe_failure_still_captures(vault, monkeypatch, caplog):
    _seed(vault, "[Action Item] rotate the signing key", slot=1)

    def broken(**_kwargs: object) -> Any:
        raise RuntimeError("index unreadable: secret text")

    monkeypatch.setattr(vault, "search", broken)
    out = run_capture(vault, "[Resolution] fixed it", vector_slot=1)
    assert vault.get_by_id(out.id) is not None
    assert out.resolve_candidates == []
    assert "resolve-candidate probe failed" in caplog.text
    assert "secret text" not in caplog.text

    caplog.clear()
    monkeypatch.setattr(vault, "list_thoughts", broken)
    out = run_capture(vault, "[Resolution] fixed it again", failing=True)
    assert vault.get_by_id(out.id) is not None
    assert out.resolve_candidates == []
    assert "RuntimeError" in caplog.text
    assert "secret text" not in caplog.text


def test_resolve_candidate_config_defaults_and_bounds():
    assert CaptureConfig().resolve_candidates_max == 3
    with pytest.raises(ValueError, match="resolve_candidates_max"):
        CaptureConfig(resolve_candidates_max=11)
    with pytest.raises(ValueError, match="resolve_candidates_max"):
        CaptureConfig(resolve_candidates_max=-1)


# === both MCP server builders ===


def _effective_config(root: Path, brief: BriefConfig) -> EffectiveConfig:
    return EffectiveConfig(
        default_user="resolve-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=CaptureConfig(),
        brief=brief,
    )


def _single(storage: VaultStorage, brief: BriefConfig) -> Any:
    return build_server(storage, _SlotEmbedder(), default_user="resolve-tester", brief_config=brief)


def _multi(storage: VaultStorage, brief: BriefConfig, friend: VaultStorage | None = None) -> Any:
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    if friend is not None:
        registry.mount(name="friend", storage=friend, role="read-only")
    deps = HandlerDeps(
        registry=registry,
        embedder=_SlotEmbedder(),
        config=_effective_config(storage.thoughts_dir.parent, brief),
    )
    return build_multivault_server(registry, _SlotEmbedder(), deps, default_user="resolve-tester")


async def _call_capture(server: Any, content: str) -> dict[str, Any]:
    async with Client(server) as client:
        result = await client.call_tool("capture_thought", {"content": content})
    return dict(result.data)


@pytest.mark.parametrize(
    "build", [pytest.param(_single, id="build_server"), pytest.param(_multi, id="multivault")]
)
async def test_both_servers_pass_the_brief_open_prefixes(tmp_path, build):
    storage = _storage(tmp_path)
    try:
        _seed(storage, "[Action Item] rotate the signing key")
        _seed(storage, "[Parked] try a second index format")
        _seed(storage, "[Friction] the reindex takes too long")
        server = build(storage, BriefConfig(open_prefixes=["Parked"]))
        data = await _call_capture(server, "[Resolution] fixed it")
    finally:
        storage.close()
    assert {candidate["prefix"] for candidate in data["resolve_candidates"]} == {
        "Parked",
        "Friction",
    }


async def test_a_loop_in_another_mounted_vault_is_never_a_candidate(tmp_path):
    primary = _storage(tmp_path / "primary")
    friend = _storage(tmp_path / "friend")
    try:
        own_loop = str(_seed(primary, "[Action Item] rotate the signing key").id)
        friend_loop = str(_seed(friend, "[Action Item] rotate the friend key").id)
        server = _multi(primary, BriefConfig(), friend)
        data = await _call_capture(server, "[Resolution] fixed it")
    finally:
        primary.close()
        friend.close()
    ids = [candidate["id"] for candidate in data["resolve_candidates"]]
    assert own_loop in ids
    assert friend_loop not in ids
