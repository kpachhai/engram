"""Splitting converted markdown into parts, and the headers each part carries."""

from __future__ import annotations

import pytest

from engram.ingest.run import compose_parts
from engram.ingest.split import split_markdown


def test_short_text_stays_whole() -> None:
    text = "# Title\n\nOne paragraph.\n\nTwo paragraphs."
    assert split_markdown(text, max_chars=1000) == [text]


def test_blank_text_has_no_parts() -> None:
    assert split_markdown(" \n\n ", max_chars=10) == []


def test_bad_limit_is_refused() -> None:
    with pytest.raises(ValueError, match="positive"):
        split_markdown("x", max_chars=0)


def test_long_text_splits_in_order_within_the_limit() -> None:
    sections = [f"## Section {n}\n\n" + f"word{n} " * 60 for n in range(10)]
    text = "\n\n".join(sections)
    parts = split_markdown(text, max_chars=800)
    assert len(parts) > 1
    assert all(len(part) <= 800 for part in parts)
    joined = " ".join(parts)
    positions = [joined.index(f"## Section {n}") for n in range(10)]
    assert positions == sorted(positions)
    for n in range(10):
        assert f"word{n}" in joined


def test_compose_single_part_drops_a_repeated_heading() -> None:
    assert compose_parts("Report", ["# Report\n\nBody"]) == ("# Report\n\nBody",)


def test_compose_single_part_keeps_a_different_heading() -> None:
    assert compose_parts("Report", ["# Other\n\nBody"]) == ("# Report\n\n# Other\n\nBody",)


def test_compose_numbers_every_part() -> None:
    parts = compose_parts("Deck", ["a", "b", "c"])
    assert parts == (
        "# Deck (part 1 of 3)\n\na",
        "# Deck (part 2 of 3)\n\nb",
        "# Deck (part 3 of 3)\n\nc",
    )


def test_compose_a_heading_only_body() -> None:
    assert compose_parts("T", ["# T"]) == ("# T",)
