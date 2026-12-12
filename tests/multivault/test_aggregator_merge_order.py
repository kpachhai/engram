"""Cross-vault merges keep each search mode's own ranking.

``semantic`` merges by cosine similarity, ``hybrid`` by the fused score (rank-based, so
comparable across vaults, and carrying any recency decay), and ``keyword`` by
``1 / (RRF_K + rank within its vault)``, since BM25 values from different corpora are not
comparable. Ties go to the higher similarity, then the lower id. ``min_per_vault_results=0``
switches the per-vault floor off so the merge order alone decides the result.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from engram.models.mcp import SearchMode
from engram.multivault.aggregator import aggregate_search
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage
from tests.multivault.conftest import DIM, make_vault_storage

_IDENTIFIER = "OPS-4127"
_QUERY = [1.0] + [0.0] * (DIM - 1)


def _at_cosine(cosine: float) -> list[float]:
    """A unit vector at ``cosine`` from the query."""
    return [cosine, math.sqrt(1 - cosine * cosine)] + [0.0] * (DIM - 2)


def _add(
    storage: VaultStorage, content: str, cosine: float, *, created_at: datetime | None = None
) -> str:
    return str(
        storage.capture(content=content, embedding=_at_cosine(cosine), created_at=created_at).id
    )


def _registry(*storages: VaultStorage) -> VaultRegistry:
    registry = VaultRegistry()
    registry.mount(name=storages[0].vault_name, storage=storages[0], role="primary")
    for storage in storages[1:]:
        registry.mount(name=storage.vault_name, storage=storage, role="read-only")
    return registry


def _merged_ids(registry: VaultRegistry, **arguments: object) -> list[str]:
    result = aggregate_search(
        registry=registry,
        query_embedding=_QUERY,
        min_per_vault_results=0,
        **arguments,  # type: ignore[arg-type]
    )
    assert result.degraded_vaults == []
    return [row.id for row in result.rows]


def _distractors(storage: VaultStorage, count: int) -> None:
    for number in range(count):
        _add(storage, f"[Note] general background remark {number}", 1.0)


def test_hybrid_merge_puts_a_keyword_lifted_row_above_higher_cosine_rows(
    tmp_path: Path,
) -> None:
    """``lifted`` ranks 21st by vector in its vault but first after fusion; vault B's rows
    have higher cosines and lower fused scores."""
    vault_a = make_vault_storage(base=tmp_path, name="a")
    vault_b = make_vault_storage(base=tmp_path, name="b")
    _distractors(vault_a, 20)
    lifted = _add(vault_a, f"[Decision] Close {_IDENTIFIER} after the change ships", 0.8)
    b_first = _add(vault_b, "[Note] first remark in b", 0.99)
    b_second = _add(vault_b, "[Note] second remark in b", 0.98)

    merged = _merged_ids(_registry(vault_a, vault_b), k=5, query_text=_IDENTIFIER, mode="hybrid")

    assert merged[0] == lifted
    assert merged.index(lifted) < merged.index(b_first) < merged.index(b_second)


def test_hybrid_merge_puts_a_keyword_only_row_above_a_lower_fused_row(tmp_path: Path) -> None:
    """A row the vector ranking never reached (cosine 0.1, 32nd) shares the top fused score
    in vault A and outranks vault B's second row (cosine 0.99)."""
    vault_a = make_vault_storage(base=tmp_path, name="a")
    vault_b = make_vault_storage(base=tmp_path, name="b")
    _distractors(vault_a, 31)
    keyword_only = _add(vault_a, f"[Decision] Close {_IDENTIFIER} after the change ships", 0.1)
    _add(vault_b, "[Note] first remark in b", 1.0)
    b_second = _add(vault_b, "[Note] second remark in b", 0.99)
    registry = _registry(vault_a, vault_b)

    result = aggregate_search(
        registry=registry,
        query_embedding=_QUERY,
        k=5,
        min_per_vault_results=0,
        query_text=_IDENTIFIER,
        mode="hybrid",
    )
    merged = [row.id for row in result.rows]

    assert keyword_only in merged
    assert b_second in merged
    assert merged.index(keyword_only) < merged.index(b_second)
    row = next(row for row in result.rows if row.id == keyword_only)
    assert row.thought.matched_by == ["keyword"]


def test_recency_changes_the_hybrid_merge_order(tmp_path: Path) -> None:
    vault_a = make_vault_storage(base=tmp_path, name="a")
    vault_b = make_vault_storage(base=tmp_path, name="b")
    old = _add(vault_a, "[Note] alpha", 1.0, created_at=datetime.now(UTC) - timedelta(days=365))
    new = _add(vault_b, "[Note] beta", 0.95)
    registry = _registry(vault_a, vault_b)

    plain = _merged_ids(registry, k=2, query_text="unrelated", mode="hybrid")
    recent = _merged_ids(
        registry, k=2, query_text="unrelated", mode="hybrid", recency_half_life_days=30
    )

    # Both are first in their vaults; without recency the tie goes to the higher cosine.
    assert plain == [old, new]
    assert recent == [new, old]


def test_recency_changes_the_auto_merge_order_for_an_identifier_query(tmp_path: Path) -> None:
    """``auto`` routes "gamma OPS-0001" to hybrid; neither word matches either thought, so
    only recency can reorder them."""
    vault_a = make_vault_storage(base=tmp_path, name="a")
    vault_b = make_vault_storage(base=tmp_path, name="b")
    old = _add(vault_a, "[Note] alpha", 1.0, created_at=datetime.now(UTC) - timedelta(days=365))
    new = _add(vault_b, "[Note] beta", 0.95)
    registry = _registry(vault_a, vault_b)

    plain = _merged_ids(registry, k=2, query_text="gamma OPS-0001", mode="auto")
    recent = _merged_ids(
        registry, k=2, query_text="gamma OPS-0001", mode="auto", recency_half_life_days=30
    )

    assert plain == [old, new]
    assert recent == [new, old]


def test_keyword_merge_orders_by_rank_within_each_vault(tmp_path: Path) -> None:
    vault_a = make_vault_storage(base=tmp_path, name="a")
    vault_b = make_vault_storage(base=tmp_path, name="b")
    a_first = _add(vault_a, f"[Note] {_IDENTIFIER} {_IDENTIFIER}", 0.3)
    a_second = _add(
        vault_a, f"[Note] a passing mention of {_IDENTIFIER} among many other words here", 1.0
    )
    b_first = _add(vault_b, f"[Note] {_IDENTIFIER} noted", 0.2)
    a_order, _ = vault_a.search(query_embedding=_QUERY, query_text=_IDENTIFIER, k=5, mode="keyword")
    assert [str(thought.id) for thought in a_order] == [a_first, a_second]

    merged = _merged_ids(_registry(vault_a, vault_b), k=5, query_text=_IDENTIFIER, mode="keyword")

    # Rank 1 in each vault first (the tie broken by cosine), then vault A's rank 2, although
    # that row has the highest cosine of the three.
    assert merged == [a_first, b_first, a_second]


def test_semantic_merge_orders_by_similarity(tmp_path: Path) -> None:
    vault_a = make_vault_storage(base=tmp_path, name="a")
    vault_b = make_vault_storage(base=tmp_path, name="b")
    a_high = _add(vault_a, "[Note] a high", 0.9)
    a_low = _add(vault_a, "[Note] a low", 0.5)
    b_mid = _add(vault_b, "[Note] b mid", 0.7)

    merged = _merged_ids(_registry(vault_a, vault_b), k=5)

    assert merged == [a_high, b_mid, a_low]


def _two_vaults_with_a_lifted_row(tmp_path: Path) -> tuple[VaultRegistry, str]:
    vault_a = make_vault_storage(base=tmp_path, name="a")
    vault_b = make_vault_storage(base=tmp_path, name="b")
    _distractors(vault_a, 20)
    lifted = _add(vault_a, f"[Decision] Close {_IDENTIFIER} after the change ships", 0.8)
    _add(vault_b, "[Note] first remark in b", 0.99)
    _add(vault_b, "[Note] second remark in b", 0.98)
    return _registry(vault_a, vault_b), lifted


def test_auto_resolves_once_to_hybrid_for_an_identifier(tmp_path: Path) -> None:
    registry, lifted = _two_vaults_with_a_lifted_row(tmp_path)
    auto = aggregate_search(
        registry=registry,
        query_embedding=_QUERY,
        k=5,
        min_per_vault_results=0,
        query_text=_IDENTIFIER,
        mode="auto",
    )
    hybrid = _merged_ids(registry, k=5, query_text=_IDENTIFIER, mode="hybrid")
    assert auto.search_mode == "hybrid"
    assert [row.id for row in auto.rows] == hybrid
    assert auto.rows[0].id == lifted


def test_auto_resolves_once_to_semantic_for_prose(tmp_path: Path) -> None:
    registry, lifted = _two_vaults_with_a_lifted_row(tmp_path)
    auto = aggregate_search(
        registry=registry,
        query_embedding=_QUERY,
        k=5,
        min_per_vault_results=0,
        query_text="close the change",
        mode="auto",
        recency_half_life_days=30,
    )
    semantic = _merged_ids(registry, k=5)
    assert auto.search_mode == "semantic"
    assert [row.id for row in auto.rows] == semantic
    assert lifted not in semantic


def test_explicit_mode_is_reported_as_run(tmp_path: Path) -> None:
    registry, _ = _two_vaults_with_a_lifted_row(tmp_path)
    modes: tuple[SearchMode, ...] = ("semantic", "keyword", "hybrid")
    for mode in modes:
        result = aggregate_search(
            registry=registry,
            query_embedding=_QUERY,
            k=5,
            query_text=_IDENTIFIER,
            mode=mode,
        )
        assert result.search_mode == mode


# === inputs checked once, before any vault is searched ===


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"mode": "keyword"}, "query_text"),
        ({"mode": "hybrid"}, "query_text"),
        ({"mode": "semantic", "query_embedding": []}, "query_embedding"),
        ({"mode": "hybrid", "query_text": "x", "query_embedding": []}, "query_embedding"),
        ({"mode": "semantic", "query_text": "x", "recency_half_life_days": 30.0}, "recency"),
    ],
)
def test_bad_search_inputs_raise_before_any_vault_is_searched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], message: str
) -> None:
    vault_a = make_vault_storage(base=tmp_path, name="a")
    searched: list[str] = []

    def refuse(**_: Any) -> Any:
        searched.append(vault_a.vault_name)
        raise AssertionError("a vault was searched")

    monkeypatch.setattr(vault_a, "search", refuse)
    call: dict[str, Any] = {"query_embedding": _QUERY, **arguments}
    with pytest.raises(ValueError, match=message):
        aggregate_search(registry=_registry(vault_a), k=5, **call)
    assert searched == []
