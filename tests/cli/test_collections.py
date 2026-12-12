"""``engram collections`` text formatting, in-process; the binary's wiring is in the smoke."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from engram.cli.collections import _hit_text, _report_line
from engram.collections.index import IndexReport
from engram.models.mcp import CollectionHit


def _hit(
    text: str, heading: str | None = "Setup", contexts: list[str] | None = None
) -> CollectionHit:
    return CollectionHit(
        collection="notes",
        path="work/setup.md",
        heading=heading,
        line_start=3,
        line_end=9,
        text=text,
        contexts=contexts or [],
        portability="sensitive",
        withheld=False,
        score=1.5,
    )


def test_a_hit_prints_its_location_contexts_and_a_preview() -> None:
    lines = _hit_text(_hit("\n".join(f"line {n}" for n in range(1, 10)), contexts=["work"]))

    assert lines[0] == "notes  work/setup.md:3-9  (Setup)"
    assert lines[1] == "  [work]"
    assert lines[2:8] == [f"    line {n}" for n in range(1, 7)]
    assert lines[8] == "    ... 3 more lines"
    assert len(lines) == 9


def test_a_hit_without_a_heading_prints_no_brackets() -> None:
    lines = _hit_text(_hit("one line", heading=None))

    assert lines == ["notes  work/setup.md:3-9", "    one line"]


def test_the_report_line_names_skips_only_when_there_are_some() -> None:
    clean = IndexReport(
        name="notes", index_path=Path("/x"), indexed_at=datetime.now(UTC), files=2, chunks=3
    )
    skipped = IndexReport(
        name="notes",
        index_path=Path("/x"),
        indexed_at=datetime.now(UTC),
        skipped_links=1,
        rebuilt=True,
    )

    assert _report_line(clean) == "notes: 2 files, 3 chunks; 0 added, 0 updated, 0 removed"
    assert _report_line(skipped).endswith(
        "skipped 0 too large, 1 links, 0 unreadable; built from nothing"
    )
