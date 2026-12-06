"""Tests for engram.models.mcp - MCP tool I/O models."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError
from pydantic.fields import FieldInfo

from engram.models.mcp import (
    MIN_MAX_CHARS,
    MIN_MAX_CHARS_PER_RESULT,
    CaptureInput,
    CaptureInputMetadata,
    CaptureOutput,
    FetchInput,
    FetchOutput,
    Filter,
    ListInput,
    ListOutput,
    PortabilityCounts,
    SearchInput,
    SearchOutput,
    StatsOutput,
)
from engram.models.thought import Thought, ThoughtWithSimilarity

_NOW = datetime.now(UTC)
_FP = "a" * 64
_THOUGHT_DICT = {
    "id": uuid4(),
    "prefix": "Lesson",
    "portability": "portable",
    "source": "testuser",
    "created_at": _NOW,
    "updated_at": _NOW,
    "fingerprint": _FP,
    "content": "body",
    "file_path": "lesson/x.md",
}


# === CaptureInput / Metadata / Output ===


def test_capture_input_minimal():
    inp = CaptureInput.model_validate({"content": "hello"})
    assert inp.content == "hello"
    assert inp.metadata is None


def test_capture_input_with_full_metadata():
    inp = CaptureInput.model_validate(
        {
            "content": "[Lesson] body",
            "metadata": {
                "prefix": "Lesson",
                "portability": "portable",
                "source": "user",
                "tags": ["a"],
            },
        }
    )
    assert inp.metadata is not None
    assert inp.metadata.prefix == "Lesson"
    assert inp.metadata.tags == ["a"]


def test_capture_input_unknown_field_rejected():
    """extra='forbid' on inputs surfaces typos and bad client requests."""
    with pytest.raises(ValidationError):
        CaptureInput.model_validate({"content": "x", "unknown_field": "y"})


def test_capture_input_metadata_unknown_field_rejected():
    with pytest.raises(ValidationError):
        CaptureInputMetadata.model_validate({"prefix": "Lesson", "unknown": "z"})


def test_capture_output_shape():
    out = CaptureOutput.model_validate(
        {
            "id": "0193abcd-7890-7000-abcd-ef0123456789",
            "file_path": "lesson/x.md",
            "fingerprint": _FP,
        }
    )
    assert str(out.id) == "0193abcd-7890-7000-abcd-ef0123456789"
    assert out.file_path == "lesson/x.md"


# === SearchInput / Output ===


def test_search_input_defaults_k_to_10():
    inp = SearchInput.model_validate({"query": "hello"})
    assert inp.k == 10
    assert inp.filter is None


def test_search_input_k_lower_bound_rejected():
    with pytest.raises(ValidationError):
        SearchInput.model_validate({"query": "x", "k": 0})


def test_search_input_k_upper_bound_rejected():
    with pytest.raises(ValidationError):
        SearchInput.model_validate({"query": "x", "k": 101})


def test_search_input_k_at_max_accepted():
    inp = SearchInput.model_validate({"query": "x", "k": 100})
    assert inp.k == 100


def test_search_input_empty_query_rejected():
    with pytest.raises(ValidationError):
        SearchInput.model_validate({"query": ""})


def test_search_input_defaults_to_auto_without_recency():
    inp = SearchInput.model_validate({"query": "x"})
    assert inp.mode == "auto"
    assert inp.recency_half_life_days is None


@pytest.mark.parametrize("mode", ["auto", "hybrid", "semantic", "keyword"])
def test_search_input_accepts_each_mode(mode):
    assert SearchInput.model_validate({"query": "x", "mode": mode}).mode == mode


def test_search_input_rejects_an_unknown_mode():
    with pytest.raises(ValidationError, match="mode"):
        SearchInput.model_validate({"query": "x", "mode": "fuzzy"})


@pytest.mark.parametrize("half_life", [0, -2.5])
def test_search_input_rejects_a_non_positive_half_life(half_life):
    with pytest.raises(ValidationError, match="recency_half_life_days"):
        SearchInput.model_validate({"query": "x", "recency_half_life_days": half_life})


@pytest.mark.parametrize("mode", ["auto", "hybrid"])
def test_search_input_accepts_recency_with_auto_and_hybrid(mode):
    inp = SearchInput.model_validate({"query": "x", "mode": mode, "recency_half_life_days": 30})
    assert inp.recency_half_life_days == 30


@pytest.mark.parametrize("mode", ["semantic", "keyword"])
def test_search_input_rejects_recency_outside_hybrid(mode):
    with pytest.raises(ValidationError, match="recency_half_life_days"):
        SearchInput.model_validate({"query": "x", "mode": mode, "recency_half_life_days": 30})


@pytest.mark.parametrize("query", [chr(0xD800), chr(0xDFFF), f"before {chr(0xDBFF)} after"])
def test_search_input_rejects_lone_surrogates_naming_the_field(query):
    """A lone surrogate cannot be encoded as UTF-8, so it never reaches storage."""
    with pytest.raises(ValidationError) as caught:
        SearchInput.model_validate({"query": query})
    assert [error["loc"] for error in caught.value.errors()] == [("query",)]


def test_search_input_keeps_characters_outside_the_basic_plane():
    assert SearchInput.model_validate({"query": "rocket 🚀"}).query == "rocket 🚀"


def test_search_output_search_mode_is_optional():
    assert SearchOutput.model_validate({"results": [], "total_found": 0}).search_mode is None
    out = SearchOutput.model_validate({"results": [], "total_found": 0, "search_mode": "keyword"})
    assert out.search_mode == "keyword"
    assert "mode_used" not in out.model_dump()


def test_thought_with_similarity_score_and_legs_default_to_none():
    tws = ThoughtWithSimilarity.model_validate({**_THOUGHT_DICT, "similarity": 0.5})
    assert tws.score is None
    assert tws.matched_by is None
    fused = ThoughtWithSimilarity.model_validate(
        {**_THOUGHT_DICT, "similarity": 0.5, "score": 0.03, "matched_by": ["keyword"]}
    )
    assert fused.score == 0.03
    assert fused.matched_by == ["keyword"]


def test_search_input_filter_full_shape():
    inp = SearchInput.model_validate(
        {
            "query": "x",
            "filter": {
                "prefix": ["Lesson", "Pattern"],
                "portability": "portable",
                "source": "testuser",
                "tags": ["debugging"],
                "vault": "personal",
                "created_after": "2026-01-01T00:00:00+00:00",
                "created_before": "2026-12-31T23:59:59+00:00",
            },
        }
    )
    assert inp.filter is not None
    assert inp.filter.prefix == ["Lesson", "Pattern"]


def test_search_output_with_results():
    tws = ThoughtWithSimilarity.model_validate({**_THOUGHT_DICT, "similarity": 0.9})
    out = SearchOutput.model_validate({"results": [tws.model_dump()], "total_found": 1})
    assert len(out.results) == 1
    assert out.results[0].similarity == pytest.approx(0.9)


@pytest.mark.parametrize("model", [SearchInput, ListInput])
def test_budget_inputs_default_to_no_cap(model):
    inp = model.model_validate({"query": "x"} if model is SearchInput else {})
    assert inp.max_chars is None
    assert inp.max_chars_per_result is None


def test_budget_floors_are_named_once_and_drive_the_fields_and_descriptions():
    assert (MIN_MAX_CHARS, MIN_MAX_CHARS_PER_RESULT) == (200, 50)
    for model in (SearchInput, ListInput):
        max_chars = model.model_fields["max_chars"]
        per_result = model.model_fields["max_chars_per_result"]
        assert _floor(max_chars) == MIN_MAX_CHARS
        assert _floor(per_result) == MIN_MAX_CHARS_PER_RESULT
        assert f"Minimum {MIN_MAX_CHARS};" in (max_chars.description or "")
        assert f"Minimum {MIN_MAX_CHARS_PER_RESULT};" in (per_result.description or "")


def _floor(field: FieldInfo) -> int:
    return int(next(item.ge for item in field.metadata if hasattr(item, "ge")))


@pytest.mark.parametrize("model", [SearchInput, ListInput])
def test_budget_inputs_accept_their_floors(model):
    base = {"query": "x"} if model is SearchInput else {}
    inp = model.model_validate({**base, "max_chars": 200, "max_chars_per_result": 50})
    assert (inp.max_chars, inp.max_chars_per_result) == (200, 50)


@pytest.mark.parametrize("model", [SearchInput, ListInput])
@pytest.mark.parametrize(("field", "too_small"), [("max_chars", 199), ("max_chars_per_result", 49)])
def test_budget_inputs_reject_values_below_their_floor(model, field, too_small):
    base = {"query": "x"} if model is SearchInput else {}
    with pytest.raises(ValidationError, match=field):
        model.model_validate({**base, field: too_small})


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (SearchOutput, {"results": [], "total_found": 0}),
        (ListOutput, {"results": [], "total_count": 0}),
    ],
)
def test_budget_outputs_default_to_nothing_cut(model, payload):
    """A server from before budgets omits both fields; a client reads them as empty."""
    out = model.model_validate(payload)
    assert out.truncated_ids == []
    assert out.omitted_for_budget == 0
    filled = model.model_validate({**payload, "truncated_ids": ["a"], "omitted_for_budget": 2})
    assert (filled.truncated_ids, filled.omitted_for_budget) == (["a"], 2)


# === ListInput / Output ===


def test_list_input_defaults():
    inp = ListInput.model_validate({})
    assert inp.limit == 50
    assert inp.offset == 0
    assert inp.sort == "created_at_desc"


def test_list_input_invalid_sort_rejected():
    with pytest.raises(ValidationError):
        ListInput.model_validate({"sort": "random"})


def test_list_input_offset_negative_rejected():
    with pytest.raises(ValidationError):
        ListInput.model_validate({"offset": -1})


def test_list_input_limit_over_500_rejected():
    with pytest.raises(ValidationError):
        ListInput.model_validate({"limit": 501})


def test_list_input_limit_zero_allowed():
    """B4 / Q2: limit=0 is allowed (returns empty results, correct total_count)."""
    inp = ListInput.model_validate({"limit": 0})
    assert inp.limit == 0


def test_list_output_with_results():
    t = Thought.model_validate(_THOUGHT_DICT)
    out = ListOutput.model_validate({"results": [t.model_dump()], "total_count": 1})
    assert out.total_count == 1


# === StatsOutput / PortabilityCounts ===


def test_stats_output_empty_vault():
    """B7 / Q3: oldest/newest are nullable on an empty vault."""
    out = StatsOutput.model_validate(
        {
            "total_count": 0,
            "by_prefix": {},
            "by_portability": {"portable": 0, "sensitive": 0, "block": 0},
            "by_source": {},
            "by_vault": {},
            "oldest": None,
            "newest": None,
            "index_size_bytes": 0,
            "vault_paths": [],
        }
    )
    assert out.total_count == 0
    assert out.oldest is None
    assert out.newest is None


def test_stats_output_populated():
    out = StatsOutput.model_validate(
        {
            "total_count": 5,
            "by_prefix": {"Lesson": 3, "Pattern": 2},
            "by_portability": {"portable": 4, "sensitive": 1, "block": 0},
            "by_source": {"testuser": 5},
            "by_vault": {"personal": 5},
            "oldest": _NOW,
            "newest": _NOW,
            "index_size_bytes": 12345,
            "vault_paths": ["/srv/vaults/personal"],
        }
    )
    assert out.total_count == 5
    assert out.by_prefix["Lesson"] == 3
    assert out.by_portability.portable == 4


def test_portability_counts_unknown_key_rejected():
    """PortabilityCounts has a strict shape (only the three known keys)."""
    with pytest.raises(ValidationError):
        PortabilityCounts.model_validate({"portable": 1, "weird": 2})


# === FetchInput / Output ===


def test_fetch_input_validates_uuid():
    inp = FetchInput.model_validate({"id": "0193abcd-7890-7000-abcd-ef0123456789"})
    assert str(inp.id) == "0193abcd-7890-7000-abcd-ef0123456789"


def test_fetch_input_invalid_uuid_rejected():
    with pytest.raises(ValidationError):
        FetchInput.model_validate({"id": "not-a-uuid"})


def test_fetch_output_thought_present():
    t = Thought.model_validate(_THOUGHT_DICT)
    out = FetchOutput.model_validate({"thought": t.model_dump()})
    assert out.thought is not None


def test_fetch_output_thought_null():
    """B6: fetch returns null thought (not error) when id is unknown."""
    out = FetchOutput.model_validate({"thought": None})
    assert out.thought is None


def test_fetch_output_default_thought_none():
    out = FetchOutput.model_validate({})
    assert out.thought is None


# === Filter ===


def test_filter_all_fields_optional():
    f = Filter.model_validate({})
    assert f.prefix is None
    assert f.tags is None
    assert f.vault is None


def test_filter_unknown_key_rejected():
    with pytest.raises(ValidationError):
        Filter.model_validate({"unknown_dimension": "x"})


def test_filter_invalid_portability_rejected():
    with pytest.raises(ValidationError):
        Filter.model_validate({"portability": "confidential"})


@pytest.mark.parametrize("blank", [" ", "   ", "\t\n "])
def test_filter_refuses_an_entity_that_is_only_whitespace(blank):
    # A blank name normalises to no entity at all, so it would match nothing in silence.
    with pytest.raises(ValidationError, match="not whitespace"):
        Filter(entity=blank)


def test_filter_keeps_an_entity_with_surrounding_whitespace():
    assert Filter(entity="  Ada  Lovelace ").entity == "  Ada  Lovelace "
