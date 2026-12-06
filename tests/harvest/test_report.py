"""Harvest report persistence under ``<index_dir>/harvest``."""

from __future__ import annotations

import logging
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from engram.errors import HarvestError
from engram.harvest import (
    HarvestReport,
    Proposal,
    count_pending_proposals,
    harvest_dir,
    list_reports,
    load_report,
    new_report_id,
    report_path,
    write_report,
)

BASE = datetime(2026, 3, 4, 5, 6, 7, 890123, tzinfo=UTC)


def _proposal(content: str = "[Lesson] Widgets need gaskets") -> Proposal:
    return Proposal(
        proposal_id="0123456789abcdef",
        prefix="Lesson",
        content=content,
        portability="sensitive",
        kind="marked",
        session_id="s-1",
        message_id="m-1",
        timestamp=BASE,
        transcript="session.jsonl",
        redactions=["anthropic"],
        duplicate_of="018f0000-0000-7000-8000-000000000000",
    )


def _report(
    created_at: datetime = BASE, *, proposals: list[Proposal] | None = None
) -> HarvestReport:
    return HarvestReport(
        report_id=new_report_id(created_at),
        created_at=created_at,
        vault="primary",
        sources=["session.jsonl"],
        proposals=proposals if proposals is not None else [_proposal()],
        skipped_lines=2,
    )


def test_harvest_dir_sits_in_the_index_dir(tmp_path: Path) -> None:
    index_dir = tmp_path / ".indexes"
    assert harvest_dir(index_dir) == index_dir / "harvest"


def test_write_report_round_trips(tmp_path: Path) -> None:
    index_dir = tmp_path / ".indexes"
    report = _report()
    path = write_report(report, index_dir=index_dir)
    assert path == index_dir / "harvest" / f"report-{report.report_id}.json"
    assert path.read_text(encoding="utf-8").endswith("}\n")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_report(path) == report


def test_list_reports_sorts_newest_first_and_skips_other_files(tmp_path: Path) -> None:
    index_dir = tmp_path / ".indexes"
    assert list_reports(index_dir) == []
    times = [BASE + timedelta(seconds=offset) for offset in (5, 0, 90000)]
    paths = {when: write_report(_report(when), index_dir=index_dir) for when in times}
    (harvest_dir(index_dir) / "scanned.json").write_text("{}", encoding="utf-8")
    (harvest_dir(index_dir) / "notes.txt").write_text("x", encoding="utf-8")
    expected = [paths[when] for when in sorted(times, reverse=True)]
    assert list_reports(index_dir) == expected


def test_report_ids_order_by_time_within_a_second(tmp_path: Path) -> None:
    earlier = new_report_id(BASE)
    later = new_report_id(BASE + timedelta(microseconds=1))
    assert earlier < later
    assert new_report_id(BASE) != new_report_id(BASE)


def test_load_report_names_a_missing_or_invalid_file(tmp_path: Path) -> None:
    missing = tmp_path / "report-nope.json"
    with pytest.raises(HarvestError, match="not found"):
        load_report(missing)
    broken = tmp_path / "report-broken.json"
    broken.write_text("{not json", encoding="utf-8")
    with pytest.raises(HarvestError, match="unreadable or invalid"):
        load_report(broken)


@pytest.mark.parametrize("report_id", ["../escape", "a/b", "", ".hidden", "x y"])
def test_report_ids_that_are_not_plain_names_are_refused(tmp_path: Path, report_id: str) -> None:
    index_dir = tmp_path / ".indexes"
    with pytest.raises(HarvestError, match="report id"):
        report_path(index_dir, report_id)
    unsafe = _report().model_copy(update={"report_id": report_id})
    with pytest.raises(HarvestError, match="report id"):
        write_report(unsafe, index_dir=index_dir)


def test_report_path_resolves_an_id(tmp_path: Path) -> None:
    index_dir = tmp_path / ".indexes"
    report = _report()
    written = write_report(report, index_dir=index_dir)
    assert report_path(index_dir, report.report_id) == written


def test_report_refuses_unknown_fields_and_other_schema_versions() -> None:
    dumped = _report().model_dump()
    with pytest.raises(ValidationError):
        HarvestReport.model_validate({**dumped, "surprise": True})
    with pytest.raises(ValidationError):
        HarvestReport.model_validate({**dumped, "schema_version": 2})
    assert HarvestReport.model_validate(dumped).schema_version == 1


# === pending count ===


def _with(status: str = "pending", duplicate_of: str | None = None, *, tag: str) -> Proposal:
    return _proposal(f"[Lesson] item {tag}").model_copy(
        update={"proposal_id": tag.ljust(16, "0"), "status": status, "duplicate_of": duplicate_of}
    )


def test_count_pending_proposals_is_zero_without_a_harvest_dir(tmp_path: Path) -> None:
    assert count_pending_proposals(tmp_path / ".indexes", vault_name="primary") == 0


def test_count_pending_proposals_counts_only_pending_non_duplicates(tmp_path: Path) -> None:
    index_dir = tmp_path / ".indexes"
    first = [
        _with(tag="a"),
        _with(tag="b"),
        _with(duplicate_of="018f0000-0000-7000-8000-000000000000", tag="c"),
        _with("applied", tag="d"),
        _with("rejected", tag="e"),
        _with("failed", tag="f"),
    ]
    write_report(_report(BASE, proposals=first), index_dir=index_dir)
    write_report(
        _report(BASE + timedelta(seconds=1), proposals=[_with(tag="g")]), index_dir=index_dir
    )
    write_report(_report(BASE + timedelta(seconds=2), proposals=[]), index_dir=index_dir)
    assert count_pending_proposals(index_dir, vault_name="primary") == 3


def test_an_unreadable_report_is_skipped_with_one_warning_naming_no_content(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    index_dir = tmp_path / ".indexes"
    write_report(_report(BASE, proposals=[_with(tag="a")]), index_dir=index_dir)
    broken = harvest_dir(index_dir) / "report-20260304T050608000000Z-beef.json"
    # Valid json that is not a report: a validation error would echo this text back.
    broken.write_text('{"proposals": [{"content": "zqprivatewords"}]}', encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert count_pending_proposals(index_dir, vault_name="primary") == 1
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert broken.name in warnings[0].getMessage()
    assert "zqprivatewords" not in caplog.text


def test_a_report_that_is_not_json_is_skipped(tmp_path: Path) -> None:
    index_dir = tmp_path / ".indexes"
    write_report(_report(BASE, proposals=[_with(tag="a"), _with(tag="b")]), index_dir=index_dir)
    (harvest_dir(index_dir) / "report-20260304T050608000000Z-dead.json").write_bytes(b"\xff{")
    assert count_pending_proposals(index_dir, vault_name="primary") == 2


def test_count_pending_proposals_counts_only_the_named_vaults_reports(tmp_path: Path) -> None:
    index_dir = tmp_path / ".indexes"
    write_report(_report(BASE, proposals=[_with(tag="a")]), index_dir=index_dir)
    renamed = _report(BASE + timedelta(seconds=1), proposals=[_with(tag="b"), _with(tag="c")])
    write_report(renamed.model_copy(update={"vault": "old-name"}), index_dir=index_dir)
    assert count_pending_proposals(index_dir, vault_name="primary") == 1
    assert count_pending_proposals(index_dir, vault_name="old-name") == 2
