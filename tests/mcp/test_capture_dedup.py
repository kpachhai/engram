"""``capture_thought`` idempotence and near-duplicate hints.

Capturing content the vault already holds returns the stored thought instead of writing a
second file, never loosening its portability tier. A new thought is probed against the
vault before it is written, and the close neighbours come back as ``similar``.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from fastmcp import Client

from engram.config.models import (
    AggregatorConfig,
    CaptureConfig,
    EffectiveConfig,
    SyncConfig,
    VaultMount,
)
from engram.errors import EmbeddingError
from engram.mcp.deps import HandlerDeps
from engram.mcp.server import build_multivault_server, build_server
from engram.mcp.tools import capture_thought_handler
from engram.models.frontmatter import Portability
from engram.models.mcp import CaptureInput, CaptureInputMetadata, CaptureOutput, SimilarThought
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage
from engram.storage.markdown import read_thought
from engram.storage.reindex import ReindexMode, reindex_vault
from tests.mcp.test_capture_routing import (
    _config as _team_server_config,
)
from tests.mcp.test_capture_routing import (
    _FakeEmbedder as _TeamServerEmbedder,
)
from tests.mcp.test_capture_routing import (
    _gpg,
    _team_policy,
)
from tests.mcp.test_capture_routing import (
    _vault_storage as _team_server_storage,
)

DIM = 64

_BASE_TEXT = (
    "[Lesson] retry the sqlite write with a short backoff when the database is locked "
    "by another process and log the attempt count for later review"
)
#: One word of twenty-four changed: close enough to the base text to be a near-duplicate.
_NEAR_COPY = _BASE_TEXT.replace("short", "long")
_UNRELATED = "[Lesson] grandmother's sourdough starter wants flour water and patience"


class _BagOfWordsEmbedder:
    """Deterministic embedder: each word adds to one bucket, then the vector is unit length.

    Two texts that share most of their words land close together, which is what the
    near-duplicate probe looks for; unrelated texts land far apart.
    """

    dimension: int = DIM
    model_name: str = "bag-of-words-test"

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * DIM
        for word in text.lower().split():
            bucket = int(hashlib.sha256(word.encode()).hexdigest(), 16) % DIM
            vector[bucket] += 1.0
        norm = math.sqrt(sum(value * value for value in vector))
        return [value / norm for value in vector] if norm else vector

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


class _FailingEmbedder(_BagOfWordsEmbedder):
    def embed(self, text: str) -> list[float]:
        raise EmbeddingError("embedding model unavailable")


@pytest.fixture
def vault(tmp_path: Path):
    storage = VaultStorage(
        thoughts_dir=tmp_path / "thoughts",
        index_db_path=tmp_path / ".indexes" / "engram.db",
        embedding_dim=DIM,
    )
    yield storage
    storage.close()


def _capture(
    storage: VaultStorage,
    content: str,
    *,
    embedder: _BagOfWordsEmbedder | None = None,
    config: CaptureConfig | None = None,
    portability: Portability | None = None,
    tags: list[str] | None = None,
    target_role: str = "primary",
) -> CaptureOutput:
    metadata = (
        CaptureInputMetadata(portability=portability, tags=tags)
        if portability is not None or tags is not None
        else None
    )
    return asyncio.run(
        capture_thought_handler(
            storage,
            embedder or _BagOfWordsEmbedder(),
            payload=CaptureInput(content=content, metadata=metadata),
            capture_config=config,
            target_role=target_role,
        )
    )


class _StubCoordinator:
    """Stands in for the sync coordinator: records every path queued for commit."""

    def __init__(self) -> None:
        self.paths: list[object] = []

    def enqueue(self, path: object, **_kwargs: object) -> None:
        self.paths.append(path)


def _hand_edit(path: Path, *, portability: str, extra_tag: str, after_tag: str) -> None:
    """Edit a thought's frontmatter the way a person in a text editor would."""
    text = path.read_text(encoding="utf-8")
    text = text.replace("portability: portable", f"portability: {portability}")
    text = text.replace(f"  - {after_tag}\n", f"  - {after_tag}\n  - {extra_tag}\n")
    path.write_text(text, encoding="utf-8")


def _markdown_files(storage: VaultStorage) -> list[Path]:
    return sorted(storage.thoughts_dir.rglob("*.md"))


def _stored(storage: VaultStorage, thought_id: UUID):
    thought = storage.get_by_id(thought_id)
    assert thought is not None
    return thought


# === exact duplicates ===


def test_identical_content_returns_the_stored_thought(vault):
    first = _capture(vault, _BASE_TEXT)
    second = _capture(vault, _BASE_TEXT)
    assert first.deduplicated is False
    assert second.deduplicated is True
    assert second.id == first.id
    assert second.file_path == first.file_path
    assert second.fingerprint == first.fingerprint
    assert len(_markdown_files(vault)) == 1


def test_duplicate_that_differs_only_in_whitespace_is_still_a_duplicate(vault):
    first = _capture(vault, _BASE_TEXT)
    second = _capture(vault, _BASE_TEXT + "   \r\n\r\n")
    assert second.deduplicated is True
    assert second.id == first.id
    assert len(_markdown_files(vault)) == 1


def test_duplicate_response_reports_the_stored_classification(vault):
    first = _capture(vault, _BASE_TEXT, portability="sensitive")
    second = _capture(vault, _BASE_TEXT, portability="sensitive")
    assert second.portability == "sensitive"
    assert second.source == first.source
    assert second.index_state == "ok"
    assert second.portability_tightened is False
    assert second.similar == []


def test_duplicate_is_found_without_computing_an_embedding(vault):
    _capture(vault, _BASE_TEXT)
    second = _capture(vault, _BASE_TEXT, embedder=_FailingEmbedder())
    assert second.deduplicated is True


def test_dedup_exact_off_writes_every_capture(vault):
    config = CaptureConfig(dedup_exact=False)
    first = _capture(vault, _BASE_TEXT, config=config)
    second = _capture(vault, _BASE_TEXT, config=config)
    assert second.deduplicated is False
    assert second.id != first.id
    assert len(_markdown_files(vault)) == 2


def test_team_write_captures_are_never_deduplicated(vault):
    """Team captures keep per-member attribution: one text from two members is two thoughts."""
    first = _capture(vault, _BASE_TEXT, target_role="team-write")
    second = _capture(vault, _BASE_TEXT, target_role="team-write")
    assert second.deduplicated is False
    assert second.id != first.id
    assert len(_markdown_files(vault)) == 2


# === portability never loosens ===


def test_stricter_portability_on_a_duplicate_tightens_the_stored_thought(vault):
    first = _capture(vault, _BASE_TEXT, portability="portable")
    before = _stored(vault, first.id)
    second = _capture(vault, _BASE_TEXT, portability="block")
    assert second.deduplicated is True
    assert second.portability_tightened is True
    assert second.portability == "block"
    after = _stored(vault, first.id)
    assert after.portability == "block"
    assert after.updated_at > before.updated_at
    assert "portability: block" in after.file_path.read_text(encoding="utf-8")
    assert len(_markdown_files(vault)) == 1


def test_default_portability_of_the_prefix_can_tighten_a_duplicate(vault):
    """No explicit tier: the captured text's own default (a Domain thought is sensitive) applies."""
    content = "[Domain] the settlement window closes at the end of the business day"
    first = _capture(vault, content, portability="portable")
    second = _capture(vault, content)
    assert second.deduplicated is True
    assert second.portability_tightened is True
    assert _stored(vault, first.id).portability == "sensitive"


def test_looser_portability_on_a_duplicate_keeps_the_stored_tier(vault):
    first = _capture(vault, _BASE_TEXT, portability="block")
    second = _capture(vault, _BASE_TEXT, portability="portable")
    assert second.deduplicated is True
    assert second.portability == "block"
    assert second.portability_tightened is False
    assert _stored(vault, first.id).portability == "block"


def test_sensitive_is_tightened_to_block_and_not_loosened_to_portable(vault):
    first = _capture(vault, _BASE_TEXT, portability="sensitive")
    assert _capture(vault, _BASE_TEXT, portability="portable").portability == "sensitive"
    assert _capture(vault, _BASE_TEXT, portability="block").portability == "block"
    assert _stored(vault, first.id).portability == "block"


# === tags on a duplicate ===


def test_duplicate_adds_the_requested_tags_to_the_stored_thought(vault):
    first = _capture(vault, _BASE_TEXT, tags=["gamma", "alpha"])
    second = _capture(vault, _BASE_TEXT, tags=["beta", "alpha"])
    assert second.deduplicated is True
    stored = _stored(vault, first.id)
    assert stored.tags == ["alpha", "beta", "gamma"]
    text = stored.file_path.read_text(encoding="utf-8")
    assert "beta" in text
    assert len(_markdown_files(vault)) == 1


def test_duplicate_with_tags_adds_them_and_tightens_in_one_write(vault, monkeypatch):
    first = _capture(vault, _BASE_TEXT, portability="portable")
    calls: list[dict[str, Any]] = []
    real_update = vault.update_metadata

    def spy(thought_id, **fields):
        calls.append(fields)
        return real_update(thought_id, **fields)

    monkeypatch.setattr(vault, "update_metadata", spy)
    second = _capture(vault, _BASE_TEXT, portability="block", tags=["fresh"])
    assert len(calls) == 1
    assert calls[0]["portability"] == "block"
    assert calls[0]["tags"] == ["fresh"]
    stored = _stored(vault, first.id)
    assert (stored.portability, stored.tags) == ("block", ["fresh"])
    assert second.portability_tightened is True


def test_duplicate_that_changes_nothing_does_not_touch_the_stored_thought(vault, monkeypatch):
    first = _capture(vault, _BASE_TEXT, portability="sensitive", tags=["alpha", "beta"])
    before = _stored(vault, first.id)
    before_text = before.file_path.read_text(encoding="utf-8")

    def refuse_write(*_args: object, **_kwargs: object) -> bool:
        raise AssertionError("a duplicate that changes nothing must not rewrite metadata")

    monkeypatch.setattr(vault, "update_metadata", refuse_write)
    for tags in (None, [], ["beta"], ["beta", "alpha"]):
        second = _capture(vault, _BASE_TEXT, portability="portable", tags=tags)
        assert second.deduplicated is True
        assert second.portability_tightened is False

    after = _stored(vault, first.id)
    assert after.updated_at == before.updated_at
    assert after.file_path.read_text(encoding="utf-8") == before_text


# === sync, and files edited outside engram ===


def test_duplicate_that_changes_the_thought_is_queued_for_sync(vault):
    first = _capture(vault, _BASE_TEXT, portability="portable")
    coordinator = _StubCoordinator()
    vault.set_sync_coordinator(coordinator)
    _capture(vault, _BASE_TEXT, portability="block")
    assert coordinator.paths == [_stored(vault, first.id).file_path]


def test_duplicate_that_adds_tags_is_queued_for_sync(vault):
    first = _capture(vault, _BASE_TEXT)
    coordinator = _StubCoordinator()
    vault.set_sync_coordinator(coordinator)
    _capture(vault, _BASE_TEXT, tags=["fresh"])
    assert coordinator.paths == [_stored(vault, first.id).file_path]


def test_duplicate_that_changes_nothing_is_not_queued_for_sync(vault):
    _capture(vault, _BASE_TEXT, portability="sensitive", tags=["alpha"])
    coordinator = _StubCoordinator()
    vault.set_sync_coordinator(coordinator)
    _capture(vault, _BASE_TEXT, portability="portable", tags=["alpha"])
    assert coordinator.paths == []


def test_duplicate_keeps_a_stricter_tier_and_tags_edited_into_the_file(vault):
    """The index has not seen the hand edit yet; folding the duplicate in must not undo it."""
    first = _capture(vault, _BASE_TEXT, portability="portable", tags=["original"])
    path = _stored(vault, first.id).file_path
    _hand_edit(path, portability="block", extra_tag="hand-added", after_tag="original")

    second = _capture(vault, _BASE_TEXT, portability="portable", tags=["new"])

    assert second.deduplicated is True
    assert second.portability == "block"
    assert second.portability_tightened is True
    on_disk = read_thought(path)
    assert on_disk is not None
    file_thought, _drifts = on_disk
    assert file_thought is not None
    assert file_thought.portability == "block"
    assert file_thought.tags == ["hand-added", "new", "original"]
    indexed = _stored(vault, first.id)
    assert indexed.portability == "block"
    assert indexed.tags == ["hand-added", "new", "original"]


def test_duplicate_brings_the_index_up_to_a_stricter_tier_in_the_file(vault):
    first = _capture(vault, _BASE_TEXT, portability="portable", tags=["original"])
    path = _stored(vault, first.id).file_path
    _hand_edit(path, portability="sensitive", extra_tag="hand-added", after_tag="original")

    second = _capture(vault, _BASE_TEXT, portability="portable", tags=["original"])

    assert second.portability == "sensitive"
    assert second.portability_tightened is True
    indexed = _stored(vault, first.id)
    assert indexed.portability == "sensitive"
    assert indexed.tags == ["hand-added", "original"]


def _file_thought(path: Path):
    on_disk = read_thought(path)
    assert on_disk is not None
    file_thought, _drifts = on_disk
    assert file_thought is not None
    return file_thought


def test_duplicate_tightens_a_file_looser_than_the_index(vault):
    """A pulled or hand loosening not reindexed yet must not survive a stricter repeat capture.

    The index alone already says ``block``; the file is what reindex reads, so if the file
    stayed ``portable`` the next reindex would loosen the index to match it.
    """
    first = _capture(vault, _BASE_TEXT, portability="block")
    path = _stored(vault, first.id).file_path
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("portability: block", "portability: portable"), encoding="utf-8")

    second = _capture(vault, _BASE_TEXT, portability="block")

    assert second.deduplicated is True
    assert second.portability == "block"
    assert second.portability_tightened is True
    assert _file_thought(path).portability == "block"
    reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_BagOfWordsEmbedder().embed)
    assert _stored(vault, first.id).portability == "block"


def test_duplicate_restores_a_tag_the_index_holds_but_the_file_lost(vault):
    first = _capture(vault, _BASE_TEXT, tags=["keep", "other"])
    path = _stored(vault, first.id).file_path
    text = path.read_text(encoding="utf-8")
    path.write_text(text.replace("  - keep\n", ""), encoding="utf-8")
    assert _file_thought(path).tags == ["other"]

    second = _capture(vault, _BASE_TEXT, tags=["keep"])

    assert second.deduplicated is True
    assert _file_thought(path).tags == ["keep", "other"]
    reindex_vault(vault, mode=ReindexMode.INCREMENTAL, embed_fn=_BagOfWordsEmbedder().embed)
    assert _stored(vault, first.id).tags == ["keep", "other"]


def test_duplicate_whose_stored_thought_vanished_is_captured_afresh(vault, monkeypatch):
    """``update_metadata`` returns False when the row is gone before the update lands.

    That happens when the stored thought is deleted between the lookup and the update. There
    is nothing left to fold the request into, so the content is stored as a new thought
    rather than reporting a hit on a thought that no longer exists.
    """
    first = _capture(vault, _BASE_TEXT, portability="portable")
    monkeypatch.setattr(vault, "update_metadata", lambda *_args, **_kwargs: False)
    second = _capture(vault, _BASE_TEXT, portability="block")
    assert second.deduplicated is False
    assert second.id != first.id
    assert second.portability == "block"
    assert len(_markdown_files(vault)) == 2


# === near-duplicate hints ===


def test_near_copy_lists_the_thought_it_resembles(vault):
    first = _capture(vault, _BASE_TEXT)
    second = _capture(vault, _NEAR_COPY)
    assert second.deduplicated is False
    assert second.id != first.id
    assert [hint.id for hint in second.similar] == [first.id]
    hint = second.similar[0]
    assert hint.similarity >= CaptureConfig().similar_threshold
    assert hint.prefix == "Lesson"
    assert hint.preview == _stored(vault, first.id).content[:120]
    assert len(_markdown_files(vault)) == 2


def test_new_thought_is_never_its_own_neighbour(vault):
    _capture(vault, _BASE_TEXT)
    second = _capture(vault, _NEAR_COPY)
    assert second.id not in {hint.id for hint in second.similar}
    third = _capture(vault, _NEAR_COPY.replace("log", "record"))
    assert third.id not in {hint.id for hint in third.similar}
    assert {hint.id for hint in third.similar} >= {second.id}


def test_unrelated_content_has_no_neighbours(vault):
    _capture(vault, _BASE_TEXT)
    assert _capture(vault, _UNRELATED).similar == []


def test_block_neighbour_is_listed_without_its_text(vault):
    first = _capture(vault, _BASE_TEXT, portability="block")
    second = _capture(vault, _NEAR_COPY)
    assert [hint.id for hint in second.similar] == [first.id]
    assert second.similar[0].preview is None


def test_similar_is_capped_at_similar_max_best_match_first(vault):
    config = CaptureConfig(similar_max=2)
    _capture(vault, _BASE_TEXT, config=config)
    _capture(vault, _NEAR_COPY, config=config)
    _capture(vault, _NEAR_COPY.replace("log", "record"), config=config)
    fourth = _capture(vault, _NEAR_COPY.replace("log", "write"), config=config)
    assert len(fourth.similar) == 2
    similarities = [hint.similarity for hint in fourth.similar]
    assert similarities == sorted(similarities, reverse=True)


def test_similar_max_zero_turns_the_hints_off(vault):
    config = CaptureConfig(similar_max=0)
    _capture(vault, _BASE_TEXT, config=config)
    assert _capture(vault, _NEAR_COPY, config=config).similar == []


def test_similar_threshold_decides_what_counts_as_close(vault):
    _capture(vault, _BASE_TEXT)
    strict = CaptureConfig(similar_threshold=1.0)
    assert _capture(vault, _NEAR_COPY, config=strict).similar == []


def test_dedup_off_lists_the_identical_thought_as_a_neighbour(vault):
    config = CaptureConfig(dedup_exact=False)
    first = _capture(vault, _BASE_TEXT, config=config)
    second = _capture(vault, _BASE_TEXT, config=config)
    assert [hint.id for hint in second.similar] == [first.id]
    assert second.similar[0].similarity == pytest.approx(1.0, abs=1e-6)


def test_failing_embedder_still_captures_with_no_hints(vault):
    _capture(vault, _BASE_TEXT)
    result = _capture(vault, _NEAR_COPY, embedder=_FailingEmbedder())
    assert result.id is not None
    assert result.similar == []
    assert result.deduplicated is False
    assert len(_markdown_files(vault)) == 2


def test_thought_waiting_for_its_embedding_is_not_a_neighbour(vault):
    _capture(vault, _BASE_TEXT, embedder=_FailingEmbedder())
    assert _capture(vault, _NEAR_COPY).similar == []


def test_exact_duplicate_response_carries_no_hints(vault):
    _capture(vault, _BASE_TEXT)
    _capture(vault, _NEAR_COPY)
    assert _capture(vault, _BASE_TEXT).similar == []


# === find_by_fingerprint ===


def test_find_by_fingerprint_returns_the_stored_thought(vault):
    first = _capture(vault, _BASE_TEXT)
    found = vault.find_by_fingerprint(first.fingerprint)
    assert found is not None
    assert found.id == first.id
    assert vault.find_by_fingerprint("0" * 64) is None


def test_find_by_fingerprint_prefers_the_oldest_copy(vault):
    config = CaptureConfig(dedup_exact=False)
    first = _capture(vault, _BASE_TEXT, config=config)
    _capture(vault, _BASE_TEXT, config=config)
    found = vault.find_by_fingerprint(first.fingerprint)
    assert found is not None
    assert found.id == first.id


def test_stale_oldest_copy_does_not_hide_a_valid_newer_one(vault):
    config = CaptureConfig(dedup_exact=False)
    oldest = _capture(vault, _BASE_TEXT, config=config)
    newer = _capture(vault, _BASE_TEXT, config=config)
    _stored(vault, oldest.id).file_path.unlink()
    found = vault.find_by_fingerprint(oldest.fingerprint)
    assert found is not None
    assert found.id == newer.id
    again = _capture(vault, _BASE_TEXT)
    assert again.deduplicated is True
    assert again.id == newer.id
    assert len(_markdown_files(vault)) == 1


def test_index_row_without_its_markdown_is_not_a_stored_copy(vault):
    first = _capture(vault, _BASE_TEXT)
    _stored(vault, first.id).file_path.unlink()
    assert vault.find_by_fingerprint(first.fingerprint) is None
    second = _capture(vault, _BASE_TEXT)
    assert second.deduplicated is False
    assert second.id != first.id
    assert _stored(vault, second.id).content.startswith("[Lesson] retry")


def test_index_row_whose_markdown_was_edited_is_not_a_stored_copy(vault):
    first = _capture(vault, _BASE_TEXT)
    path = _stored(vault, first.id).file_path
    path.write_text(
        path.read_text(encoding="utf-8").replace("sqlite", "postgres"), encoding="utf-8"
    )
    assert vault.find_by_fingerprint(first.fingerprint) is None


def test_failed_similarity_probe_does_not_fail_the_capture(vault, monkeypatch, caplog):
    import sqlite3

    def broken_search(**_kwargs: object):
        raise sqlite3.OperationalError("vector table unavailable")

    _capture(vault, _BASE_TEXT)
    monkeypatch.setattr(vault, "search", broken_search)
    with caplog.at_level("WARNING", logger="engram.mcp.tools"):
        result = _capture(vault, _NEAR_COPY)
    assert result.similar == []
    assert len(_markdown_files(vault)) == 2
    assert "similar-thought probe failed" in caplog.text


def test_any_error_loading_a_neighbour_leaves_the_capture_alone(vault, monkeypatch, caplog):
    _capture(vault, _BASE_TEXT)

    def unreadable(*_args: object, **_kwargs: object):
        raise ValueError(f"cannot load {_BASE_TEXT}")

    monkeypatch.setattr(vault, "_search_result", unreadable)
    with caplog.at_level("WARNING", logger="engram.mcp.tools"):
        result = _capture(vault, _NEAR_COPY)
    assert result.similar == []
    assert len(_markdown_files(vault)) == 2
    assert "ValueError" in caplog.text
    assert "retry the sqlite write" not in caplog.text


# === models and config ===


def test_capture_config_defaults_and_bounds():
    config = CaptureConfig()
    assert (config.dedup_exact, config.similar_threshold, config.similar_max) == (True, 0.90, 3)
    for field, bad_value in (
        ("similar_threshold", 0.49),
        ("similar_threshold", 1.01),
        ("similar_max", -1),
        ("similar_max", 11),
    ):
        with pytest.raises(ValueError, match=field):
            CaptureConfig.model_validate({field: bad_value})
    with pytest.raises(ValueError, match="extra"):
        CaptureConfig.model_validate({"unknown": 1})


def test_capture_output_defaults_and_unknown_fields_are_tolerated():
    out = CaptureOutput.model_validate(
        {"id": str(UUID(int=1)), "file_path": "a.md", "fingerprint": "f" * 64, "later": 1}
    )
    assert (out.deduplicated, out.portability_tightened, out.similar) == (False, False, [])
    assert out.prefix is None


def test_similar_thought_ignores_unknown_fields():
    hint = SimilarThought.model_validate(
        {"id": str(UUID(int=2)), "similarity": 0.95, "prefix": "Note", "preview": None, "x": 1}
    )
    assert hint.preview is None


# === both MCP server builders ===


def _effective_config(tmp_path: Path, capture: CaptureConfig | None = None) -> EffectiveConfig:
    return EffectiveConfig(
        default_user="dedup-tester",
        vault_path=tmp_path,
        thoughts_dir=tmp_path / "thoughts",
        index_dir=tmp_path / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=capture or CaptureConfig(),
    )


def _single_vault_server(storage: VaultStorage, capture: CaptureConfig | None = None):
    return build_server(
        storage, _BagOfWordsEmbedder(), default_user="dedup-tester", capture_config=capture
    )


def _multivault_server(storage: VaultStorage, capture: CaptureConfig | None = None):
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    config = _effective_config(storage.thoughts_dir.parent, capture)
    deps = HandlerDeps(
        registry=registry,
        embedder=_BagOfWordsEmbedder(),
        config=config,
    )
    return build_multivault_server(
        registry, _BagOfWordsEmbedder(), deps, default_user="dedup-tester"
    )


_BUILDERS = [_single_vault_server, _multivault_server]


async def _call_capture(server: Any, content: str, **metadata: Any) -> dict[str, Any]:
    arguments: dict[str, Any] = {"content": content}
    if metadata:
        arguments["metadata"] = metadata
    async with Client(server) as client:
        result = await client.call_tool("capture_thought", arguments)
    return dict(result.data)


@pytest.mark.parametrize("build", _BUILDERS)
async def test_server_deduplicates_and_reports_it(vault, build):
    server = build(vault)
    first = await _call_capture(server, _BASE_TEXT)
    second = await _call_capture(server, _BASE_TEXT, portability="block")
    assert first["deduplicated"] is False
    assert second["deduplicated"] is True
    assert second["id"] == first["id"]
    assert second["portability"] == "block"
    assert second["portability_tightened"] is True
    assert len(_markdown_files(vault)) == 1


@pytest.mark.parametrize("build", _BUILDERS)
async def test_server_returns_similar_hints_as_plain_json(vault, build):
    server = build(vault)
    first = await _call_capture(server, _BASE_TEXT)
    second = await _call_capture(server, _NEAR_COPY)
    assert [hint["id"] for hint in second["similar"]] == [first["id"]]
    assert set(second["similar"][0]) == {"id", "similarity", "prefix", "preview"}


@pytest.mark.parametrize("build", _BUILDERS)
async def test_server_honours_the_capture_config(vault, build):
    server = build(vault, CaptureConfig(dedup_exact=False, similar_max=0))
    first = await _call_capture(server, _BASE_TEXT)
    second = await _call_capture(server, _BASE_TEXT)
    assert second["deduplicated"] is False
    assert second["id"] != first["id"]
    assert second["similar"] == []
    assert len(_markdown_files(vault)) == 2


@pytest.mark.parametrize("build", _BUILDERS)
async def test_capture_description_explains_dedup_and_hints(vault, build):
    tool = await build(vault).get_tool("capture_thought")
    description = " ".join((tool.to_mcp_tool().description or "").split())
    for phrase in ("deduplicated", "similar", "not a uniqueness guarantee"):
        assert phrase in description, f"capture_thought description omits {phrase!r}"


async def test_multivault_capture_passes_its_role_and_config_to_the_handler(vault, monkeypatch):
    seen: list[dict[str, Any]] = []

    async def recording_handler(*args: Any, **kwargs: Any) -> CaptureOutput:
        seen.append(kwargs)
        return await capture_thought_handler(*args, **kwargs)

    monkeypatch.setattr("engram.mcp.server.capture_thought_handler", recording_handler)
    capture = CaptureConfig(similar_max=1)
    await _call_capture(_multivault_server(vault, capture), _BASE_TEXT)
    assert seen[0]["target_role"] == "primary"
    assert seen[0]["capture_config"] == capture


async def test_multivault_server_stores_team_write_captures_separately(tmp_path):
    """Two members can capture the same text into a team vault; each keeps its own thought."""
    primary = _team_server_storage(tmp_path, "primary")
    team = _team_server_storage(tmp_path, "team-x")
    registry = VaultRegistry()
    registry.mount(name="primary", storage=primary, role="primary")
    registry.mount(name="team-x", storage=team, role="team-write")
    config = _team_server_config(
        tmp_path,
        vaults=[
            VaultMount(name="primary", path=tmp_path / "primary", role="primary"),
            VaultMount(
                name="team-x",
                path=tmp_path / "team-x",
                role="team-write",
                remote_url="git@example:team-x.git",
            ),
        ],
    )
    members = MagicMock()
    members.is_enrolled.return_value = True
    deps = HandlerDeps(
        registry=registry,
        embedder=_TeamServerEmbedder(),
        config=config,
        team_policies={"team-x": _team_policy()},
        team_members={"team-x": members},
        gpg_identity=_gpg(),
    )
    server = build_multivault_server(registry, _TeamServerEmbedder(), deps, default_user="me")

    first = await _call_capture(server, _BASE_TEXT, vault="team-x")
    second = await _call_capture(server, _BASE_TEXT, vault="team-x")
    assert first["vault_name"] == second["vault_name"] == "team-x"
    assert second["deduplicated"] is False
    assert second["id"] != first["id"]
    assert len(_markdown_files(team)) == 2

    # The same text sent to the primary vault is still stored once.
    await _call_capture(server, _BASE_TEXT)
    again = await _call_capture(server, _BASE_TEXT)
    assert again["deduplicated"] is True
    assert len(_markdown_files(primary)) == 1
