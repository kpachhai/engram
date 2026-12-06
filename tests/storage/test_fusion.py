"""Pure ranking helpers: Reciprocal Rank Fusion, the recency decay and auto-mode routing."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import get_args

import pytest

from engram.models.mcp import ResolvedSearchMode, SearchMode
from engram.storage.fusion import (
    HYBRID_KEYWORD_WEIGHT,
    HYBRID_TOP_RANK_BONUS,
    RRF_K,
    apply_recency,
    identifier_shaped,
    resolve_search_mode,
    resolve_search_request,
    rrf_fuse,
)

_NOW = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)


def test_rrf_rewards_agreement() -> None:
    fused = rrf_fuse({"semantic": ["a", "b", "c"], "keyword": ["b", "d"]})
    assert fused[0][0] == "b"
    assert fused[0][2] == ["keyword", "semantic"]


def test_rrf_score_formula() -> None:
    fused = dict((i, s) for i, s, _ in rrf_fuse({"semantic": ["a"], "keyword": ["a"]}))
    assert fused["a"] == 2 / 61


def test_rrf_single_leg_keeps_order() -> None:
    assert [i for i, _, _ in rrf_fuse({"semantic": ["x", "y"]})] == ["x", "y"]


def test_rrf_constant_is_sixty() -> None:
    assert RRF_K == 60


def test_rrf_custom_constant_changes_the_score() -> None:
    fused = rrf_fuse({"semantic": ["a"]}, k_rrf=10)
    assert fused == [("a", 1 / 11, ["semantic"])]


def test_rrf_ties_break_by_id() -> None:
    fused = rrf_fuse({"semantic": ["b"], "keyword": ["a"]})
    assert [(i, s) for i, s, _ in fused] == [("a", 1 / 61), ("b", 1 / 61)]


def test_rrf_lists_each_leg_that_returned_an_id() -> None:
    fused = {i: legs for i, _, legs in rrf_fuse({"semantic": ["a", "b"], "keyword": ["c"]})}
    assert fused == {"a": ["semantic"], "b": ["semantic"], "c": ["keyword"]}


def test_rrf_of_no_legs_or_empty_legs_is_empty() -> None:
    assert rrf_fuse({}) == []
    assert rrf_fuse({"semantic": [], "keyword": []}) == []


def test_recency_lets_the_newer_of_two_equal_scores_win() -> None:
    fused = [("old", 0.5, ["semantic"]), ("new", 0.5, ["keyword"])]
    decayed = apply_recency(
        fused,
        updated_at={"old": _NOW - timedelta(days=10), "new": _NOW - timedelta(days=1)},
        now=_NOW,
        half_life_days=30,
    )
    assert [i for i, _, _ in decayed] == ["new", "old"]


def test_recency_halves_a_score_one_half_life_old() -> None:
    decayed = apply_recency(
        [("a", 0.8, ["semantic"])],
        updated_at={"a": _NOW - timedelta(days=30)},
        now=_NOW,
        half_life_days=30,
    )
    [(thought_id, score, legs)] = decayed
    assert (thought_id, legs) == ("a", ["semantic"])
    assert score == pytest.approx(0.4)


def test_recency_reorders_by_the_decayed_score() -> None:
    fused = [("stale", 0.9, ["semantic"]), ("fresh", 0.5, ["keyword"])]
    decayed = apply_recency(
        fused,
        updated_at={"stale": _NOW - timedelta(days=60), "fresh": _NOW},
        now=_NOW,
        half_life_days=30,
    )
    assert [(i, round(s, 6)) for i, s, _ in decayed] == [("fresh", 0.5), ("stale", 0.225)]


def test_recency_does_not_boost_a_timestamp_after_now() -> None:
    decayed = apply_recency(
        [("a", 0.5, ["semantic"])],
        updated_at={"a": _NOW + timedelta(days=5)},
        now=_NOW,
        half_life_days=30,
    )
    assert decayed == [("a", 0.5, ["semantic"])]


def test_recency_keeps_ties_ordered_by_id() -> None:
    same_time = _NOW - timedelta(days=3)
    decayed = apply_recency(
        [("b", 0.5, ["semantic"]), ("a", 0.5, ["semantic"])],
        updated_at={"a": same_time, "b": same_time},
        now=_NOW,
        half_life_days=30,
    )
    assert [i for i, _, _ in decayed] == ["a", "b"]


@pytest.mark.parametrize("half_life", [0.0, -1.0])
def test_recency_rejects_a_non_positive_half_life(half_life: float) -> None:
    with pytest.raises(ValueError, match="half_life_days"):
        apply_recency(
            [("a", 0.5, ["semantic"])], updated_at={"a": _NOW}, now=_NOW, half_life_days=half_life
        )


# === per-leg weights ===


def test_rrf_weight_scales_that_legs_contribution_exactly() -> None:
    fused = rrf_fuse({"semantic": ["a"], "keyword": ["b"]}, weights={"keyword": 0.5})
    assert dict((i, s) for i, s, _ in fused) == {"a": 1 / 61, "b": 0.5 / 61}


def test_rrf_weight_applies_per_rank() -> None:
    fused = rrf_fuse({"semantic": ["a", "b"], "keyword": ["b", "a"]}, weights={"keyword": 0.5})
    assert dict((i, s) for i, s, _ in fused) == {"a": 1 / 61 + 0.5 / 62, "b": 1 / 62 + 0.5 / 61}


def test_rrf_leg_missing_from_the_weights_counts_fully() -> None:
    weighted = rrf_fuse({"semantic": ["a"], "keyword": ["a"]}, weights={"keyword": 1.0})
    assert weighted == rrf_fuse({"semantic": ["a"], "keyword": ["a"]})
    assert weighted == [("a", 2 / 61, ["keyword", "semantic"])]


def test_rrf_weight_does_not_change_which_legs_found_a_row() -> None:
    fused = rrf_fuse({"semantic": ["a"], "keyword": ["a"]}, weights={"keyword": 0.25})
    assert fused == [("a", 1 / 61 + 0.25 / 61, ["keyword", "semantic"])]


@pytest.mark.parametrize("weight", [0.0, -0.5])
def test_rrf_rejects_a_non_positive_weight(weight: float) -> None:
    with pytest.raises(ValueError, match="weight"):
        rrf_fuse({"semantic": ["a"]}, weights={"semantic": weight})


def test_hybrid_keyword_weight_is_positive_and_at_most_one() -> None:
    assert 0 < HYBRID_KEYWORD_WEIGHT <= 1


# === auto mode: routing by token shape ===


@pytest.mark.parametrize(
    "token",
    [
        "SQLITE_BUSY",
        "engram.lock",
        "src/engram",
        "v2",
        "0.7.0",
        "FastEmbed",
        "ADR",
        "a:b",
        "--no-verify",
        "--force-with-lease",
        "-k",
        "`--no-verify`?",
    ],
)
def test_identifier_shaped_tokens(token: str) -> None:
    assert identifier_shaped(token) is True


@pytest.mark.parametrize(
    "token", ["Hello", "the", "I", "read-only", "what?", '""', "--", "-", "---", "well-known"]
)
def test_prose_tokens_are_not_identifier_shaped(token: str) -> None:
    assert identifier_shaped(token) is False


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        ('"OPS-4127"', True),  # surrounding quotes are stripped, the digits remain
        ("(SQLITE_BUSY),", True),
        ("end.", False),  # a trailing dot has no alphanumeric after it
        ("e.g", True),
        ("'a'", False),  # one character once the quotes are stripped
        ("OK?", True),  # an uppercase letter after the first
    ],
)
def test_identifier_shaped_strips_surrounding_punctuation(token: str, expected: bool) -> None:
    assert identifier_shaped(token) is expected


def test_auto_routes_an_all_prose_query_to_semantic() -> None:
    assert resolve_search_mode("auto", "why does the lock stay held overnight?") == "semantic"


@pytest.mark.parametrize(
    "query",
    ["what does SQLITE_BUSY mean", "lock held in engram.lock again", "upgrade to 0.7.0"],
)
def test_auto_routes_a_query_with_one_identifier_to_hybrid(query: str) -> None:
    assert resolve_search_mode("auto", query) == "hybrid"


@pytest.mark.parametrize(
    "query", ["Is it ever acceptable to use --no-verify?", "run the tests with -k only"]
)
def test_auto_routes_a_query_with_a_command_line_flag_to_hybrid(query: str) -> None:
    assert resolve_search_mode("auto", query) == "hybrid"


def test_auto_keeps_routing_capitalised_acronyms_to_hybrid() -> None:
    """A known routing limit: an acronym in a prose question routes it to hybrid."""
    assert resolve_search_mode("auto", "Why is one deadline a poor choice for HTTP?") == "hybrid"


@pytest.mark.parametrize("query", ["", "   ", None])
def test_auto_routes_an_empty_query_to_semantic(query: str | None) -> None:
    assert resolve_search_mode("auto", query) == "semantic"


@pytest.mark.parametrize("mode", ["hybrid", "semantic", "keyword"])
def test_explicit_modes_pass_through_unchanged(mode: SearchMode) -> None:
    assert resolve_search_mode(mode, "plain prose") == mode
    assert resolve_search_mode(mode, "SQLITE_BUSY") == mode


def test_resolved_modes_are_the_search_modes_without_auto() -> None:
    assert set(get_args(ResolvedSearchMode)) == set(get_args(SearchMode)) - {"auto"}


# === resolve_search_request: the mode that runs and the recency it keeps ===


@pytest.mark.parametrize(
    ("mode", "query_text", "recency", "expected"),
    [
        ("auto", "what does SQLITE_BUSY mean", 30.0, ("hybrid", 30.0)),
        ("auto", "why does the lock stay held", 30.0, ("semantic", None)),
        ("auto", None, None, ("semantic", None)),
        ("hybrid", "plain words", 30.0, ("hybrid", 30.0)),
        ("hybrid", "plain words", None, ("hybrid", None)),
        ("semantic", "SQLITE_BUSY", None, ("semantic", None)),
        ("keyword", "plain words", None, ("keyword", None)),
    ],
)
def test_resolve_search_request(
    mode: SearchMode,
    query_text: str | None,
    recency: float | None,
    expected: tuple[ResolvedSearchMode, float | None],
) -> None:
    assert resolve_search_request(mode, query_text, recency) == expected


@pytest.mark.parametrize("mode", ["semantic", "keyword"])
def test_resolve_search_request_refuses_recency_with_an_explicit_non_hybrid_mode(
    mode: SearchMode,
) -> None:
    with pytest.raises(ValueError, match="recency_half_life_days"):
        resolve_search_request(mode, "SQLITE_BUSY", 30.0)


def test_top_rank_bonus_defaults_to_plain_rrf() -> None:
    legs = {"semantic": ["a", "b"], "keyword": ["b", "c"]}
    assert rrf_fuse(legs, top_rank_bonus=()) == rrf_fuse(legs)


def test_top_rank_bonus_lifts_a_clear_first_place_over_a_double_middling_one() -> None:
    # "b" is 5th in both legs; "a" is 1st in one leg only. Plain RRF ranks "b" first.
    legs = {"semantic": ["a", "x1", "x2", "x3", "b"], "keyword": ["y1", "y2", "y3", "y4", "b"]}
    assert rrf_fuse(legs)[0][0] == "b"
    bonused = [i for i, _, _ in rrf_fuse(legs, top_rank_bonus=HYBRID_TOP_RANK_BONUS)]
    assert bonused[0] == "a"


def test_top_rank_bonus_takes_the_largest_bonus_across_legs_not_the_sum() -> None:
    fused = {
        i: s
        for i, s, _ in rrf_fuse(
            {"semantic": ["a"], "keyword": ["b", "a"]}, top_rank_bonus=(0.5, 0.1)
        )
    }
    plain = {i: s for i, s, _ in rrf_fuse({"semantic": ["a"], "keyword": ["b", "a"]})}
    assert fused["a"] == pytest.approx(plain["a"] + 0.5)
    assert fused["b"] == pytest.approx(plain["b"] + 0.5)


def test_top_rank_bonus_ends_after_its_last_rank() -> None:
    fused = {i: s for i, s, _ in rrf_fuse({"semantic": ["a", "b", "c"]}, top_rank_bonus=(0.3,))}
    assert fused["b"] == pytest.approx(1 / (RRF_K + 2))
    assert fused["c"] == pytest.approx(1 / (RRF_K + 3))


@pytest.mark.parametrize("bad", [(-0.1,), (float("nan"),)])
def test_top_rank_bonus_refuses_a_negative_or_nan_entry(bad: tuple[float, ...]) -> None:
    with pytest.raises(ValueError, match="top_rank_bonus"):
        rrf_fuse({"semantic": ["a"]}, top_rank_bonus=bad)


def test_hybrid_bonus_is_small_beside_the_rrf_gap_it_corrects() -> None:
    # The bonus must not let rank 1 of one leg beat a thought both legs put first.
    legs = {"semantic": ["a", "b"], "keyword": ["b", "c"]}
    order = [i for i, _, _ in rrf_fuse(legs, top_rank_bonus=HYBRID_TOP_RANK_BONUS)]
    assert order[0] == "b"
