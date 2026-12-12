"""``VaultStorage.search`` in its three modes: semantic, keyword and hybrid.

The vault is seeded so vector search alone ranks the thoughts that carry the identifier too
low: forty unrelated thoughts sit close to the query vector. One identifier thought ranks
14th by vector, inside the candidates hybrid search fuses, so the keyword ranking lifts it
into the top 5. Another sits below every distractor, where only the keyword ranking finds it.
"""

from __future__ import annotations

import math
from collections.abc import Generator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from engram.models import ThoughtWithSimilarity
from engram.models.mcp import Filter, SearchMode
from engram.storage.facade import VaultStorage
from engram.storage.fusion import HYBRID_KEYWORD_WEIGHT, HYBRID_TOP_RANK_BONUS, RRF_K
from engram.storage.sqlite import open_connection, open_connection_readonly

_DIM = 8
_K = 5
_DISTRACTORS = 40
_IDENTIFIER = "OPS-4127"
#: The candidates per ranking that hybrid search fuses for k <= 10.
_HYBRID_DEPTH = 30


def _unit(components: dict[int, float]) -> list[float]:
    vector = [0.0] * _DIM
    for dimension, weight in components.items():
        vector[dimension] = weight
    length = math.sqrt(sum(value * value for value in vector))
    return [value / length for value in vector]


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    return sum(a * b for a, b in zip(left, right, strict=True))


_QUERY = _unit({0: 1.0})


def _open_vault(root: Path) -> VaultStorage:
    return VaultStorage(
        thoughts_dir=root / "thoughts",
        index_db_path=root / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="default",
    )


@dataclass
class Seeded:
    storage: VaultStorage
    both: str
    target: str
    far: str
    vectors: dict[str, list[float]] = field(default_factory=dict)


def _seed(storage: VaultStorage) -> Seeded:
    """Forty near-query distractors and three thoughts that name the identifier: ``both``
    nearest the query, ``target`` 14th by vector, ``far`` below every distractor."""
    vectors: dict[str, list[float]] = {}
    for number in range(_DISTRACTORS):
        vector = _unit({0: 1.0, 2: 0.01 * (number + 1)})
        thought = storage.capture(
            content=f"[Note] general background remark {number}", embedding=vector
        )
        vectors[str(thought.id)] = vector
    both_vector = _unit({0: 1.0})
    both = storage.capture(
        content=f"[Lesson] {_IDENTIFIER} retro: a stale worker held the lock",
        embedding=both_vector,
    )
    vectors[str(both.id)] = both_vector
    # Twelve distractors (0.01 to 0.12 off-axis) and ``both`` rank above it.
    target_vector = _unit({0: 1.0, 3: 0.125})
    target = storage.capture(
        content=f"[Decision] Close {_IDENTIFIER} after the timeout change ships",
        embedding=target_vector,
    )
    vectors[str(target.id)] = target_vector
    far_vector = _unit({0: 0.2, 1: 1.0})
    far = storage.capture(
        content=f"[Decision] Archive the {_IDENTIFIER} notes", embedding=far_vector
    )
    vectors[str(far.id)] = far_vector
    return Seeded(
        storage=storage,
        both=str(both.id),
        target=str(target.id),
        far=str(far.id),
        vectors=vectors,
    )


@pytest.fixture
def seeded(tmp_path: Path) -> Generator[Seeded, None, None]:
    storage = _open_vault(tmp_path / "vault")
    try:
        yield _seed(storage)
    finally:
        storage.close()


def _ids(results: Sequence[ThoughtWithSimilarity]) -> list[str]:
    return [str(result.id) for result in results]


# === identifier queries ===


def test_semantic_mode_alone_misses_the_identifier_thoughts(seeded: Seeded) -> None:
    results, _ = seeded.storage.search(query_embedding=_QUERY, k=_K, mode="semantic")
    assert seeded.target not in _ids(results)
    assert seeded.far not in _ids(results)


def test_target_ranks_fourteenth_by_vector(seeded: Seeded) -> None:
    results, _ = seeded.storage.search(query_embedding=_QUERY, k=_HYBRID_DEPTH, mode="semantic")
    assert _ids(results).index(seeded.target) == 13
    assert seeded.far not in _ids(results)


@pytest.mark.parametrize("mode", ["hybrid", "keyword"])
def test_identifier_query_finds_the_thought_that_contains_it(
    seeded: Seeded, mode: SearchMode
) -> None:
    results, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode=mode
    )
    assert seeded.target in _ids(results)
    assert seeded.both in _ids(results)


def test_hybrid_matched_by_lists_the_legs_that_found_each_row(seeded: Seeded) -> None:
    vector, _ = seeded.storage.search(query_embedding=_QUERY, k=_HYBRID_DEPTH, mode="semantic")
    keyword, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_HYBRID_DEPTH, mode="keyword"
    )
    results, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode="hybrid"
    )
    matched = {str(result.id): result.matched_by for result in results}
    assert matched[seeded.both] == ["keyword", "semantic"]
    assert matched[seeded.target] == ["keyword", "semantic"]
    for thought_id, legs in matched.items():
        expected = []
        if thought_id in _ids(keyword):
            expected.append("keyword")
        if thought_id in _ids(vector):
            expected.append("semantic")
        assert legs == expected
    assert any(legs == ["semantic"] for legs in matched.values())


def test_hybrid_puts_the_row_both_legs_found_first(seeded: Seeded) -> None:
    results, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode="hybrid"
    )
    assert _ids(results)[0] == seeded.both


def test_hybrid_score_is_the_fused_score_best_first(seeded: Seeded) -> None:
    results, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode="hybrid"
    )
    scores = [result.score for result in results if result.score is not None]
    assert len(scores) == len(results)
    assert scores == sorted(scores, reverse=True)
    # Rank 1 in the vector leg plus a rank in the keyword leg.
    assert results[0].score is not None
    assert results[0].score > 1 / (RRF_K + 1)


def test_hybrid_score_weights_the_keyword_ranking(seeded: Seeded) -> None:
    """Each fused score is ``1/(60 + vector rank) + weight/(60 + keyword rank)`` plus the
    top-rank bonus for the better of the two ranks."""
    vector, _ = seeded.storage.search(query_embedding=_QUERY, k=_HYBRID_DEPTH, mode="semantic")
    keyword, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_HYBRID_DEPTH, mode="keyword"
    )
    vector_rank = {thought_id: rank for rank, thought_id in enumerate(_ids(vector), start=1)}
    keyword_rank = {thought_id: rank for rank, thought_id in enumerate(_ids(keyword), start=1)}
    results, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode="hybrid"
    )
    for result in results:
        thought_id = str(result.id)
        expected = 0.0
        if thought_id in vector_rank:
            expected += 1 / (RRF_K + vector_rank[thought_id])
        if thought_id in keyword_rank:
            expected += HYBRID_KEYWORD_WEIGHT / (RRF_K + keyword_rank[thought_id])
        best_rank = min(vector_rank.get(thought_id, 10**6), keyword_rank.get(thought_id, 10**6))
        if best_rank <= len(HYBRID_TOP_RANK_BONUS):
            expected += HYBRID_TOP_RANK_BONUS[best_rank - 1]
        assert result.score == pytest.approx(expected, rel=1e-12)


def test_every_hybrid_row_reports_its_cosine_similarity(seeded: Seeded) -> None:
    results, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode="hybrid"
    )
    for result in results:
        expected = _cosine(_QUERY, seeded.vectors[str(result.id)])
        assert result.similarity == pytest.approx(expected, abs=1e-5)


def test_a_row_only_the_keyword_ranking_found_gets_its_cosine(seeded: Seeded) -> None:
    """``far`` reaches the top 10 although the vector ranking's candidates stop above it;
    its similarity is looked up for it alone."""
    results, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=10, mode="hybrid"
    )
    far = next(result for result in results if str(result.id) == seeded.far)
    assert far.matched_by == ["keyword"]
    assert far.similarity == pytest.approx(_cosine(_QUERY, seeded.vectors[seeded.far]), abs=1e-5)
    assert 0.1 < far.similarity < 0.3


def test_keyword_only_match_outside_the_vector_top_30_reaches_the_top_k(seeded: Seeded) -> None:
    """A thought only the keyword ranking finds, ranked first there and below the vector
    ranking's 30 candidates, still reaches hybrid's top k: an exact token in a large vault
    is never lost to the vector ranking."""
    vector, _ = seeded.storage.search(query_embedding=_QUERY, k=_HYBRID_DEPTH, mode="semantic")
    keyword, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text="Archive", k=_K, mode="keyword"
    )
    assert seeded.far not in _ids(vector)
    assert _ids(keyword) == [seeded.far]

    hybrid, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text="Archive", k=_K, mode="hybrid"
    )
    assert seeded.far in _ids(hybrid)
    far = next(result for result in hybrid if str(result.id) == seeded.far)
    assert far.matched_by == ["keyword"]


def test_hybrid_returns_at_most_k_rows(seeded: Seeded) -> None:
    results, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode="hybrid"
    )
    assert len(results) == _K


# === keyword mode ===


def test_keyword_mode_reports_cosine_similarity_when_given_the_embedding(seeded: Seeded) -> None:
    results, total_found = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode="keyword"
    )
    assert set(_ids(results)) == {seeded.both, seeded.target, seeded.far}
    assert total_found == 3
    for result in results:
        expected = _cosine(_QUERY, seeded.vectors[str(result.id)])
        assert result.similarity == pytest.approx(expected, abs=1e-5)
        assert result.matched_by == ["keyword"]
        assert result.score is not None
        assert result.score > 0


@pytest.mark.parametrize("no_embedding", [None, []])
def test_keyword_mode_without_an_embedding_reports_zero_similarity(
    seeded: Seeded, no_embedding: list[float] | None
) -> None:
    results, total_found = seeded.storage.search(
        query_embedding=no_embedding, query_text=_IDENTIFIER, k=_K, mode="keyword"
    )
    assert set(_ids(results)) == {seeded.both, seeded.target, seeded.far}
    assert total_found == 3
    assert all(result.similarity == 0.0 for result in results)


# === semantic mode and the default ===


def test_default_mode_is_semantic(seeded: Seeded) -> None:
    default, default_total = seeded.storage.search(query_embedding=_QUERY, k=_K)
    semantic, semantic_total = seeded.storage.search(query_embedding=_QUERY, k=_K, mode="semantic")
    assert _ids(default) == _ids(semantic)
    assert default_total == semantic_total


def test_semantic_mode_score_is_its_similarity(seeded: Seeded) -> None:
    results, _ = seeded.storage.search(query_embedding=_QUERY, k=_K, mode="semantic")
    for result in results:
        assert result.score == result.similarity
        assert result.matched_by == ["semantic"]


# === total_found ===


def test_total_found_is_the_vector_pool_for_semantic_and_hybrid(seeded: Seeded) -> None:
    pool = _DISTRACTORS + 3
    _, semantic_total = seeded.storage.search(query_embedding=_QUERY, k=_K, mode="semantic")
    _, hybrid_total = seeded.storage.search(
        query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode="hybrid"
    )
    assert semantic_total == pool
    assert hybrid_total == pool


def _keyword_count_statements(statements: list[str]) -> list[str]:
    return [s for s in statements if "COUNT(" in s.upper() and "thought_fts" in s]


def _search_recording_statements(seeded: Seeded, mode: SearchMode) -> tuple[list[str], int]:
    statements: list[str] = []
    seeded.storage.conn.set_trace_callback(statements.append)
    try:
        _, total_found = seeded.storage.search(
            query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode=mode
        )
    finally:
        seeded.storage.conn.set_trace_callback(None)
    return statements, total_found


def test_hybrid_does_not_count_the_keyword_matches_it_discards(seeded: Seeded) -> None:
    statements, _ = _search_recording_statements(seeded, "hybrid")

    assert any("thought_fts MATCH" in s for s in statements)  # the keyword leg did run
    assert _keyword_count_statements(statements) == []


def test_keyword_mode_still_counts_its_matches(seeded: Seeded) -> None:
    statements, total_found = _search_recording_statements(seeded, "keyword")

    assert len(_keyword_count_statements(statements)) == 1
    assert total_found == 3  # the three thoughts that name the identifier


# === queries with no searchable term ===


@pytest.mark.parametrize("query_text", ["?!", "...", "😀", '"*"'])
def test_punctuation_only_hybrid_query_returns_the_semantic_results(
    seeded: Seeded, query_text: str
) -> None:
    semantic, semantic_total = seeded.storage.search(query_embedding=_QUERY, k=_K, mode="semantic")
    hybrid, hybrid_total = seeded.storage.search(
        query_embedding=_QUERY, query_text=query_text, k=_K, mode="hybrid"
    )
    assert _ids(hybrid) == _ids(semantic)
    assert [row.similarity for row in hybrid] == [row.similarity for row in semantic]
    assert all(row.matched_by == ["semantic"] for row in hybrid)
    assert hybrid_total == semantic_total


# === stopwords: dropped by hybrid's keyword leg, kept by keyword mode ===


def test_keyword_mode_keeps_stopwords(seeded: Seeded) -> None:
    results, total_found = seeded.storage.search(
        query_embedding=_QUERY, query_text="the", k=_K, mode="keyword"
    )
    assert set(_ids(results)) == {seeded.both, seeded.target, seeded.far}
    assert total_found == 3


def test_hybrid_keyword_leg_ignores_stopwords(seeded: Seeded) -> None:
    semantic, _ = seeded.storage.search(query_embedding=_QUERY, k=_K, mode="semantic")
    hybrid, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text="Is the", k=_K, mode="hybrid"
    )
    assert _ids(hybrid) == _ids(semantic)
    assert all(row.matched_by == ["semantic"] for row in hybrid)


def test_hybrid_still_matches_the_content_words_beside_stopwords(seeded: Seeded) -> None:
    results, _ = seeded.storage.search(
        query_embedding=_QUERY, query_text=f"what is the {_IDENTIFIER}?", k=_K, mode="hybrid"
    )
    matched = {str(result.id): result.matched_by for result in results}
    assert matched[seeded.target] == ["keyword", "semantic"]


# === filters and pending rows ===


def test_hybrid_applies_the_filter_to_both_legs(seeded: Seeded) -> None:
    results, total_found = seeded.storage.search(
        query_embedding=_QUERY,
        query_text=_IDENTIFIER,
        k=_K,
        mode="hybrid",
        filter_=Filter(prefix="Decision"),
    )
    assert set(_ids(results)) == {seeded.target, seeded.far}
    assert all(result.matched_by == ["keyword", "semantic"] for result in results)
    assert total_found == 2


def test_hybrid_excludes_pending_embedding_rows(seeded: Seeded) -> None:
    pending = seeded.storage.capture(
        content=f"[Lesson] {_IDENTIFIER} follow-up still waiting for its vector"
    )
    modes: tuple[SearchMode, ...] = ("hybrid", "keyword")
    for mode in modes:
        results, _ = seeded.storage.search(
            query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode=mode
        )
        assert str(pending.id) not in _ids(results)


# === recency ===


def test_recency_lifts_a_newer_thought_above_an_older_closer_one(tmp_path: Path) -> None:
    storage = _open_vault(tmp_path / "vault")
    try:
        old = storage.capture(
            content="[Note] alpha",
            embedding=_unit({0: 1.0}),
            created_at=datetime.now(UTC) - timedelta(days=365),
        )
        new = storage.capture(content="[Note] beta", embedding=_unit({0: 1.0, 1: 0.3}))
        plain, _ = storage.search(
            query_embedding=_QUERY, query_text="unrelated", k=_K, mode="hybrid"
        )
        recent, _ = storage.search(
            query_embedding=_QUERY,
            query_text="unrelated",
            k=_K,
            mode="hybrid",
            recency_half_life_days=30,
        )
    finally:
        storage.close()
    assert _ids(plain) == [str(old.id), str(new.id)]
    assert _ids(recent) == [str(new.id), str(old.id)]
    assert recent[0].score is not None
    assert recent[1].score is not None
    assert recent[1].score < recent[0].score
    # Recency reorders; it never changes the reported similarity.
    assert recent[1].similarity == pytest.approx(1.0, abs=1e-5)


# === read-only index from before the keyword table ===


def test_hybrid_on_a_read_only_index_without_keyword_rows_returns_semantic_results(
    tmp_path: Path,
) -> None:
    storage = _open_vault(tmp_path / "vault")
    seeded = _seed(storage)
    expected, expected_total = storage.search(query_embedding=_QUERY, k=_K, mode="semantic")
    db_path = storage.index_db_path
    storage.conn.close()

    writable = open_connection(db_path, embedding_dim=_DIM)
    try:
        writable.execute("DELETE FROM thought_fts")
    finally:
        writable.close()

    storage.conn = open_connection_readonly(db_path)
    try:
        results, total_found = storage.search(
            query_embedding=_QUERY, query_text=_IDENTIFIER, k=_K, mode="hybrid"
        )
    finally:
        storage.close()
    assert _ids(results) == _ids(expected)
    assert seeded.target not in _ids(results)
    assert all(row.matched_by == ["semantic"] for row in results)
    assert total_found == expected_total


# === argument checks ===


def test_semantic_mode_needs_an_embedding(seeded: Seeded) -> None:
    with pytest.raises(ValueError, match="query_embedding"):
        seeded.storage.search(query_embedding=None, k=_K, mode="semantic")


def test_hybrid_mode_needs_an_embedding(seeded: Seeded) -> None:
    with pytest.raises(ValueError, match="query_embedding"):
        seeded.storage.search(query_embedding=None, query_text=_IDENTIFIER, k=_K, mode="hybrid")


@pytest.mark.parametrize("mode", ["hybrid", "keyword"])
def test_text_modes_need_query_text(seeded: Seeded, mode: SearchMode) -> None:
    with pytest.raises(ValueError, match="query_text"):
        seeded.storage.search(query_embedding=_QUERY, k=_K, mode=mode)


@pytest.mark.parametrize("mode", ["semantic", "keyword"])
def test_recency_is_refused_outside_hybrid(seeded: Seeded, mode: SearchMode) -> None:
    with pytest.raises(ValueError, match="recency_half_life_days"):
        seeded.storage.search(
            query_embedding=_QUERY,
            query_text=_IDENTIFIER,
            k=_K,
            mode=mode,
            recency_half_life_days=30,
        )


def test_unknown_mode_is_refused(seeded: Seeded) -> None:
    with pytest.raises(ValueError, match="mode"):
        seeded.storage.search(
            query_embedding=_QUERY,
            query_text=_IDENTIFIER,
            k=_K,
            mode="fuzzy",  # type: ignore[arg-type]
        )


# === auto mode ===


def _search_ids(seeded: Seeded, **arguments: object) -> list[str]:
    results, _ = seeded.storage.search(query_embedding=_QUERY, k=_K, **arguments)  # type: ignore[arg-type]
    return _ids(results)


def test_auto_runs_hybrid_for_a_query_with_an_identifier(seeded: Seeded) -> None:
    auto = _search_ids(seeded, query_text=f"what is {_IDENTIFIER}?", mode="auto")
    hybrid = _search_ids(seeded, query_text=f"what is {_IDENTIFIER}?", mode="hybrid")
    assert auto == hybrid
    assert seeded.target in auto


def test_auto_runs_semantic_for_a_prose_query(seeded: Seeded) -> None:
    auto = _search_ids(seeded, query_text="why was the worker stale", mode="auto")
    semantic = _search_ids(seeded, mode="semantic")
    assert auto == semantic


def test_auto_without_query_text_runs_semantic(seeded: Seeded) -> None:
    assert _search_ids(seeded, mode="auto") == _search_ids(seeded, mode="semantic")


def test_auto_applies_recency_only_when_it_routes_to_hybrid(tmp_path: Path) -> None:
    """Neither query word matches either thought, so only recency can reorder them."""
    storage = _open_vault(tmp_path / "vault")
    try:
        old = storage.capture(
            content="[Note] alpha",
            embedding=_unit({0: 1.0}),
            created_at=datetime.now(UTC) - timedelta(days=365),
        )
        new = storage.capture(content="[Note] beta", embedding=_unit({0: 1.0, 1: 0.3}))

        def auto_search(query_text: str, recency: float | None) -> list[ThoughtWithSimilarity]:
            results, _ = storage.search(
                query_embedding=_QUERY,
                query_text=query_text,
                k=_K,
                mode="auto",
                recency_half_life_days=recency,
            )
            return results

        prose_with_recency = auto_search("plain words", 30)
        routed_without_recency = _ids(auto_search("gamma OPS-0001", None))
        routed_with_recency = _ids(auto_search("gamma OPS-0001", 30))
    finally:
        storage.close()
    # Prose routes to semantic, which has no recency: the closer, older thought stays first.
    assert _ids(prose_with_recency) == [str(old.id), str(new.id)]
    assert all(result.matched_by == ["semantic"] for result in prose_with_recency)
    # An identifier-shaped token routes to hybrid; without recency the closer thought leads,
    # with it the year-old thought falls behind.
    assert routed_without_recency == [str(old.id), str(new.id)]
    assert routed_with_recency == [str(new.id), str(old.id)]
