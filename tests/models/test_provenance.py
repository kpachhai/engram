"""Unit tests for engram.models.provenance: lenient parsing, merging, freshness."""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from engram.models.provenance import (
    MAX_SOURCES,
    RecordedSource,
    SourceInput,
    check_status_prefix,
    freshness,
    merge_sources,
    parse_provenance,
    parse_sources,
    provenance_frontmatter,
)

_TODAY = date(2026, 12, 1)
_EARLY = datetime(2026, 1, 1, tzinfo=UTC)
_LATE = datetime(2026, 6, 1, tzinfo=UTC)


def _src(ref: str, kind: str = "url", **extra: object) -> RecordedSource:
    return RecordedSource.model_validate({"ref": ref, "kind": kind, **extra})


class TestParsing:
    def test_absent_fields_are_empty(self) -> None:
        assert parse_provenance({}).is_empty

    def test_malformed_entries_are_left_out_with_one_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger="engram.models.provenance"):
            sources = parse_sources([{"ref": "a", "kind": "url"}, {"kind": "url"}, "junk"])
        assert [s.ref for s in sources] == ["a"]
        assert len(caplog.records) == 1

    def test_a_single_mapping_reads_as_a_list_of_one(self) -> None:
        assert [s.ref for s in parse_sources({"ref": "a", "kind": "file"})] == ["a"]

    def test_bad_scalars_are_dropped_not_raised(self) -> None:
        provenance = parse_provenance(
            {"recheck_after": "next week", "recheck_when": 3, "status": ""}
        )
        assert provenance.is_empty

    def test_dates_and_datetimes_both_read_as_dates(self) -> None:
        assert parse_provenance({"recheck_after": "2027-01-02"}).recheck_after == date(2027, 1, 2)
        assert parse_provenance(
            {"recheck_after": "2027-01-02T10:00:00+00:00"}
        ).recheck_after == date(2027, 1, 2)

    def test_a_naive_checked_at_is_taken_as_utc(self) -> None:
        (source,) = parse_sources([{"ref": "a", "kind": "url", "checked_at": "2026-01-01T00:00"}])
        assert source.checked_at == _EARLY


class TestFreshness:
    def test_due_from_the_recheck_date_on(self) -> None:
        assert freshness([], _TODAY, _TODAY) == "recheck_due"
        assert freshness([_src("a")], date(2027, 1, 1), _TODAY) == "sourced"

    def test_unsourced_without_sources(self) -> None:
        assert freshness(None, None, _TODAY) == "unsourced"

    def test_last_checked_is_the_latest(self) -> None:
        provenance = parse_provenance(
            {
                "sources": [
                    {"ref": "a", "kind": "url", "checked_at": _EARLY.isoformat()},
                    {"ref": "b", "kind": "url", "checked_at": _LATE.isoformat()},
                    {"ref": "c", "kind": "url"},
                ]
            }
        )
        assert provenance.last_checked() == _LATE


class TestMerge:
    def test_a_known_source_keeps_its_place_and_the_newer_check(self) -> None:
        merged = merge_sources(
            [_src("a", checked_at=_EARLY), _src("b")],
            [_src("a", checked_at=_LATE, quote="new"), _src("c")],
        )
        assert [s.ref for s in merged] == ["a", "b", "c"]
        assert merged[0].checked_at == _LATE
        assert merged[0].quote == "new"

    def test_a_recorded_quote_is_not_replaced(self) -> None:
        (merged,) = merge_sources([_src("a", quote="old")], [_src("a", quote="new")])
        assert merged.quote == "old"

    def test_same_ref_other_kind_is_another_source(self) -> None:
        assert len(merge_sources([_src("a", "url")], [_src("a", "file")])) == 2

    def test_capped(self) -> None:
        many = [_src(f"r{i}") for i in range(MAX_SOURCES + 5)]
        assert len(merge_sources([], many)) == MAX_SOURCES


class TestInputAndOutput:
    def test_input_refuses_an_unknown_kind_and_extra_keys(self) -> None:
        with pytest.raises(ValidationError):
            SourceInput.model_validate({"ref": "a", "kind": "rumour"})
        with pytest.raises(ValidationError):
            SourceInput.model_validate({"ref": "a", "kind": "url", "weight": 1})

    def test_recorded_defaults_checked_at_to_now(self) -> None:
        recorded = SourceInput(ref="a", kind="url").recorded(_LATE)
        assert recorded.checked_at == _LATE

    def test_frontmatter_leaves_out_what_is_unset(self) -> None:
        assert provenance_frontmatter() == {}
        assert provenance_frontmatter(
            sources=[_src("a", checked_at=_EARLY)], recheck_after=date(2027, 1, 1)
        ) == {
            "sources": [{"ref": "a", "kind": "url", "checked_at": "2026-01-01T00:00:00Z"}],
            "recheck_after": "2027-01-01",
        }

    def test_status_belongs_to_decisions(self) -> None:
        check_status_prefix("active", "Decision")
        check_status_prefix(None, "Note")
        with pytest.raises(ValueError, match="Decision thoughts only"):
            check_status_prefix("active", "Note")
