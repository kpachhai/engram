"""Provenance through the MCP surface: capture records it, search returns it, verify bumps it.

Driven through ``fastmcp.Client`` against both server builders, as a real client would.
"""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client

from engram.config.models import AggregatorConfig, CaptureConfig, EffectiveConfig, SyncConfig
from engram.mcp.deps import HandlerDeps
from engram.mcp.server import build_multivault_server, build_server
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage
from engram.storage.markdown import read_thought_file

_DIM = 8
_TODAY = datetime.now(UTC).date()


class _StubEmbedder:
    dimension: int = _DIM
    model_name: str = "stub-model"

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * _DIM
        vector[sum(text.encode()) % _DIM] = 1.0
        return vector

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


def _single(storage: VaultStorage) -> Any:
    return build_server(storage, _StubEmbedder(), default_user="provenance-tester")


def _multi(storage: VaultStorage) -> Any:
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    root = storage.thoughts_dir.parent
    config = EffectiveConfig(
        default_user="provenance-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=CaptureConfig(),
    )
    embedder = _StubEmbedder()
    deps = HandlerDeps(registry=registry, embedder=embedder, config=config)
    return build_multivault_server(registry, embedder, deps, default_user="provenance-tester")


_BUILDERS = [_single, _multi]


async def _call(server: Any, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    return dict(result.structured_content or {})


def _file_of(storage: VaultStorage, thought_id: str) -> Any:
    thought = storage.get_by_id(thought_id)
    assert thought is not None
    assert thought.file_path is not None
    read = read_thought_file(thought.file_path)
    assert read is not None
    assert read.thought is not None
    return read.thought


@pytest.mark.parametrize("build", _BUILDERS)
async def test_capture_records_provenance_and_search_returns_it(vault, build):
    server = build(vault)
    captured = await _call(
        server,
        "capture_thought",
        {
            "content": "[Decision] keep the index regenerable",
            "metadata": {
                "sources": [{"ref": "docs/adr/001.md", "kind": "file", "quote": "regenerable"}],
                "recheck_when": "when the schema changes",
                "status": "active",
            },
        },
    )
    thought_id = captured["id"]

    stored = _file_of(vault, thought_id)
    (source,) = stored.sources
    assert (source.ref, source.kind, source.quote) == ("docs/adr/001.md", "file", "regenerable")
    assert source.checked_at is not None
    assert stored.status == "active"
    assert stored.recheck_when == "when the schema changes"

    found = await _call(
        server, "search_thoughts", {"query": "keep the index regenerable", "mode": "keyword"}
    )
    (hit,) = [r for r in found["results"] if r["id"] == thought_id]
    assert hit["freshness"] == "sourced"
    assert hit["sources"][0]["ref"] == "docs/adr/001.md"


@pytest.mark.parametrize("build", _BUILDERS)
async def test_capture_refuses_status_on_a_note(vault, build):
    async with Client(build(vault)) as client:
        result = await client.call_tool(
            "capture_thought",
            {"content": "[Note] just a note", "metadata": {"status": "active"}},
            raise_on_error=False,
        )
    assert result.is_error or result.structured_content.get("captured") is False
    assert list(vault.thoughts_dir.rglob("*.md")) == []


@pytest.mark.parametrize("build", _BUILDERS)
async def test_verify_bumps_checked_at_and_clears_a_due_recheck(vault, build):
    long_ago = datetime(2025, 1, 1, tzinfo=UTC)
    thought = vault.capture(
        content="[Decision] pin the embedder",
        embedding=_StubEmbedder().embed("pin"),
        extra_frontmatter={
            "sources": [
                {"ref": "https://example.org/a", "kind": "url", "checked_at": long_ago.isoformat()}
            ],
            "recheck_after": (_TODAY - timedelta(days=1)).isoformat(),
        },
    )
    assert _file_of(vault, str(thought.id)).freshness == "recheck_due"

    out = await _call(build(vault), "verify_thought", {"id": str(thought.id)})

    assert out["verified"] is True
    assert out["checked"] == ["https://example.org/a"]
    assert out["freshness"] == "sourced"
    assert out["recheck_after"] is None
    after = _file_of(vault, str(thought.id))
    assert after.recheck_after is None
    assert after.sources[0].checked_at > long_ago
    assert after.updated_at == thought.updated_at


@pytest.mark.parametrize("build", _BUILDERS)
async def test_verify_refuses_without_writing(vault, build):
    thought = vault.capture(
        content="[Note] nothing recorded", embedding=_StubEmbedder().embed("nothing")
    )
    before = thought.file_path.read_bytes()
    server = build(vault)

    nothing = await _call(server, "verify_thought", {"id": str(thought.id)})
    unknown_ref = await _call(
        server, "verify_thought", {"id": str(thought.id), "refs": ["https://nowhere"]}
    )
    status = await _call(server, "verify_thought", {"id": str(thought.id), "status": "revisit"})

    for out in (nothing, unknown_ref, status):
        assert out["verified"] is False
        assert out["message"]
    assert thought.file_path.read_bytes() == before


@pytest.mark.parametrize("build", _BUILDERS)
async def test_verify_adds_a_source_and_sets_a_later_recheck(vault, build):
    thought = vault.capture(content="[Note] add evidence", embedding=_StubEmbedder().embed("add"))
    later = _TODAY + timedelta(days=90)

    out = await _call(
        build(vault),
        "verify_thought",
        {
            "id": str(thought.id),
            "sources": [{"ref": "session-42", "kind": "transcript"}],
            "recheck_after": later.isoformat(),
        },
    )

    assert out["verified"] is True
    assert out["freshness"] == "sourced"
    assert date.fromisoformat(out["recheck_after"]) == later
    assert [s["ref"] for s in out["sources"]] == ["session-42"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_duplicate_capture_adds_its_sources_to_the_existing_thought(vault, build):
    server = build(vault)
    content = "[Decision] the sync remote is the vault's own"
    first = await _call(
        server,
        "capture_thought",
        {"content": content, "metadata": {"sources": [{"ref": "a.md", "kind": "file"}]}},
    )
    second = await _call(
        server,
        "capture_thought",
        {"content": content, "metadata": {"sources": [{"ref": "b.md", "kind": "file"}]}},
    )

    assert second["id"] == first["id"]
    assert [s.ref for s in _file_of(vault, first["id"]).sources] == ["a.md", "b.md"]
