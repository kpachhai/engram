"""The names a thought records as what it is about: normalising, merging, lenient reading."""

from __future__ import annotations

import logging

import pytest

from engram.models.entities import (
    MAX_ENTITIES,
    MAX_ENTITY_CHARS,
    entity_key,
    merge_entities,
    normalise_entity,
    parse_entities,
    storable_entities,
    unique_entities,
)


def test_normalising_collapses_whitespace_and_trims() -> None:
    assert normalise_entity("  Ada \t\n Lovelace ") == "Ada Lovelace"


def test_two_spellings_differing_in_case_and_spacing_are_one_entity() -> None:
    assert entity_key("Ada  Lovelace") == entity_key("ada lovelace")
    assert entity_key("Ada Lovelace") != entity_key("Ada Byron")


def test_the_casefold_key_matches_where_lower_would_not() -> None:
    assert entity_key("Straße") == entity_key("STRASSE")


def test_unique_entities_keeps_the_first_spelling_in_first_seen_order() -> None:
    assert unique_entities(["Ada", "Engine", "ADA", "  ", "engine ", "Babbage"]) == [
        "Ada",
        "Engine",
        "Babbage",
    ]


def test_merge_keeps_what_is_held_and_adds_only_new_entities() -> None:
    assert merge_entities(["Ada", "Engine"], ["engine", "Babbage"]) == ["Ada", "Engine", "Babbage"]


def test_storable_drops_overlong_names_and_caps_the_count() -> None:
    too_long = "x" * (MAX_ENTITY_CHARS + 1)
    names = [too_long, *(f"name {i}" for i in range(MAX_ENTITIES + 5))]
    kept = storable_entities(names)
    assert too_long not in kept
    assert len(kept) == MAX_ENTITIES
    assert kept[0] == "name 0"


def test_a_name_exactly_at_the_limit_is_kept() -> None:
    at_limit = "y" * MAX_ENTITY_CHARS
    assert storable_entities([at_limit]) == [at_limit]


def test_parse_reads_a_list_of_names() -> None:
    assert parse_entities(["Ada", "Engine"]) == ["Ada", "Engine"]


def test_parse_reads_a_missing_value_as_none_without_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        assert parse_entities(None) == []
    assert caplog.text == ""


@pytest.mark.parametrize("value", ["Ada", 3, {"name": "Ada"}])
def test_parse_ignores_a_value_that_is_not_a_list(
    value: object, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert parse_entities(value, thought_id="t-1") == []
    assert "t-1" in caplog.text


def test_parse_keeps_the_usable_entries_of_a_mixed_list(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        kept = parse_entities(["Ada", 7, None, "x" * (MAX_ENTITY_CHARS + 1), "ada"], thought_id="t")
    assert kept == ["Ada"]
    assert "cannot use" in caplog.text


def test_parse_of_a_clean_list_with_a_repeat_does_not_warn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        assert parse_entities(["Ada", "Ada"]) == ["Ada"]
    assert caplog.text == ""
