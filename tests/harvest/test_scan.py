"""Scanning transcripts into reports: scan state, the seen filter, duplicates and the cap."""

from __future__ import annotations

import json
import stat
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from engram.config.models import HarvestConfig
from engram.errors import HarvestError
from engram.harvest import (
    ScanOutcome,
    ScanState,
    harvest_dir,
    list_reports,
    load_report,
    scan_lock,
    scan_transcripts,
    vault_duplicate_lookup,
)
from engram.storage.facade import VaultStorage
from engram.storage.sqlite import open_connection_readonly
from engram.utils.fingerprint import compute_fingerprint

LESSON = "[Lesson] Widgets need gaskets before the pressure test"
DECISION = "[Decision] Ship the gasket change with the next release"
PATTERN = "[Pattern] Every pump failure so far started at a dry gasket"


def _line(uuid: str, text: str, session: str = "sess-1") -> str:
    record: dict[str, Any] = {
        "type": "assistant",
        "uuid": uuid,
        "sessionId": session,
        "timestamp": "2026-01-02T03:04:05.000Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }
    return json.dumps(record) + "\n"


def _transcript(path: Path, *texts: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(_line(f"a-{i}", text) for i, text in enumerate(texts)), "utf-8")
    return path


def _append(path: Path, uuid: str, text: str) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(_line(uuid, text))


def _scan(
    index_dir: Path,
    *paths: Path,
    config: HarvestConfig | None = None,
    find_duplicate: Any = None,
    lock_timeout: float = 5.0,
) -> ScanOutcome:
    return scan_transcripts(
        list(paths),
        config=config or HarvestConfig(),
        index_dir=index_dir,
        vault="primary",
        find_duplicate=find_duplicate,
        lock_timeout=lock_timeout,
    )


def _contents(outcome: ScanOutcome) -> list[str]:
    assert outcome.report is not None
    return [proposal.content for proposal in outcome.report.proposals]


@pytest.fixture
def index_dir(tmp_path: Path) -> Path:
    return tmp_path / "vault" / ".indexes"


def test_a_scan_writes_one_report_under_the_index_dir(tmp_path: Path, index_dir: Path) -> None:
    transcript = _transcript(tmp_path / "t" / "one.jsonl", LESSON, DECISION)
    outcome = _scan(index_dir, transcript)
    assert outcome.report_path is not None
    assert outcome.report_path.parent == index_dir / "harvest"
    assert list_reports(index_dir) == [outcome.report_path]
    report = load_report(outcome.report_path)
    assert report == outcome.report
    assert [proposal.content for proposal in report.proposals] == [LESSON, DECISION]
    assert report.vault == "primary"
    assert report.sources == ["one.jsonl"]
    assert {proposal.transcript for proposal in report.proposals} == {"one.jsonl"}
    assert (outcome.transcripts_scanned, outcome.transcripts_unchanged) == (1, 0)


def test_scanning_an_unchanged_transcript_again_proposes_nothing(
    tmp_path: Path, index_dir: Path
) -> None:
    transcript = _transcript(tmp_path / "one.jsonl", LESSON)
    _scan(index_dir, transcript)
    again = _scan(index_dir, transcript)
    assert again.report is None
    assert again.report_path is None
    assert (again.transcripts_scanned, again.transcripts_unchanged) == (0, 1)
    assert len(list_reports(index_dir)) == 1


def test_a_grown_transcript_proposes_only_what_is_new(tmp_path: Path, index_dir: Path) -> None:
    transcript = _transcript(tmp_path / "one.jsonl", LESSON)
    _scan(index_dir, transcript)
    _append(transcript, "a-9", f"{LESSON}\n\n{DECISION}")
    grown = _scan(index_dir, transcript)
    assert _contents(grown) == [DECISION]
    assert grown.transcripts_scanned == 1


def test_the_same_content_in_two_transcripts_is_proposed_once(
    tmp_path: Path, index_dir: Path
) -> None:
    first = _transcript(tmp_path / "a.jsonl", LESSON)
    second = _transcript(tmp_path / "b.jsonl", LESSON, DECISION)
    outcome = _scan(index_dir, first, second)
    assert _contents(outcome) == [LESSON, DECISION]
    assert outcome.report is not None
    assert outcome.report.sources == ["a.jsonl", "b.jsonl"]


def test_a_transcript_with_no_proposals_is_remembered(tmp_path: Path, index_dir: Path) -> None:
    transcript = _transcript(tmp_path / "quiet.jsonl", "nothing marked here at all")
    first = _scan(index_dir, transcript)
    assert first.report is None
    assert list_reports(index_dir) == []
    assert _scan(index_dir, transcript).transcripts_unchanged == 1


def test_scan_state_keeps_absolute_paths_sizes_and_ids(
    tmp_path: Path, index_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _transcript(tmp_path / "rel.jsonl", LESSON)
    monkeypatch.chdir(tmp_path)
    outcome = _scan(index_dir, Path("rel.jsonl"))
    assert outcome.report is not None
    state_file = harvest_dir(index_dir) / "scanned.json"
    stored = json.loads(state_file.read_text(encoding="utf-8"))
    absolute = str((tmp_path / "rel.jsonl").resolve())
    entry = stored["files"][absolute]
    file_stat = (tmp_path / "rel.jsonl").stat()
    assert entry == {
        "size": file_stat.st_size,
        "mtime_ns": file_stat.st_mtime_ns,
        "proposal_ids": [outcome.report.proposals[0].proposal_id],
        "llm_pass": False,
    }
    state = ScanState.load(index_dir)
    assert state.already_scanned(tmp_path / "rel.jsonl")
    assert state.seen_proposal_ids() == {outcome.report.proposals[0].proposal_id}


def test_an_unreadable_scan_state_is_an_error_not_a_fresh_start(
    tmp_path: Path, index_dir: Path
) -> None:
    transcript = _transcript(tmp_path / "one.jsonl", LESSON)
    harvest_dir(index_dir).mkdir(parents=True)
    (harvest_dir(index_dir) / "scanned.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(HarvestError, match=r"scanned\.json"):
        _scan(index_dir, transcript)
    assert list_reports(index_dir) == []


# === duplicates of stored thoughts ===


def test_duplicates_are_marked_by_the_content_fingerprint(tmp_path: Path, index_dir: Path) -> None:
    transcript = _transcript(tmp_path / "one.jsonl", LESSON, DECISION)
    asked: list[str] = []

    def find(fingerprint: str) -> str | None:
        asked.append(fingerprint)
        return "stored-lesson" if fingerprint == compute_fingerprint(LESSON) else None

    outcome = _scan(index_dir, transcript, find_duplicate=find)
    assert outcome.duplicates_checked is True
    assert outcome.report is not None
    marks = {proposal.content: proposal.duplicate_of for proposal in outcome.report.proposals}
    assert marks == {LESSON: "stored-lesson", DECISION: None}
    assert asked == [compute_fingerprint(LESSON), compute_fingerprint(DECISION)]


def test_duplicate_marking_stops_at_its_deadline_and_the_report_counts_the_rest(
    tmp_path: Path, index_dir: Path
) -> None:
    transcript = _transcript(tmp_path / "one.jsonl", LESSON, DECISION, PATTERN)
    asked: list[str] = []

    def slow(fingerprint: str) -> str | None:
        asked.append(fingerprint)
        time.sleep(0.2)
        return "stored-lesson" if fingerprint == compute_fingerprint(LESSON) else None

    outcome = scan_transcripts(
        [transcript],
        config=HarvestConfig(),
        index_dir=index_dir,
        vault="primary",
        find_duplicate=slow,
        lock_timeout=5.0,
        duplicate_seconds=0.1,
    )
    assert asked == [compute_fingerprint(LESSON)]
    assert outcome.report is not None
    marks = {proposal.content: proposal.duplicate_of for proposal in outcome.report.proposals}
    assert marks == {LESSON: "stored-lesson", DECISION: None, PATTERN: None}
    assert outcome.duplicates_unchecked == 2
    assert outcome.report_path is not None
    assert load_report(outcome.report_path).duplicates_unchecked == 2


def test_without_a_lookup_duplicates_are_not_checked(tmp_path: Path, index_dir: Path) -> None:
    outcome = _scan(index_dir, _transcript(tmp_path / "one.jsonl", LESSON))
    assert outcome.duplicates_checked is False
    assert outcome.report is not None
    assert outcome.report.proposals[0].duplicate_of is None


def test_vault_lookup_returns_the_oldest_thought_with_the_fingerprint(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    db = vault / ".indexes" / "engram.db"
    storage = VaultStorage(
        thoughts_dir=vault / "thoughts", index_db_path=db, embedding_dim=384, vault_name="primary"
    )
    now = datetime.now(UTC)
    try:
        newer = storage.capture(content=LESSON, created_at=now)
        older = storage.capture(content=LESSON, created_at=now - timedelta(days=1))
    finally:
        storage.close()
    assert newer.id != older.id
    conn = open_connection_readonly(db)
    try:
        find = vault_duplicate_lookup(conn)
        assert find(compute_fingerprint(LESSON)) == str(older.id)
        assert find(compute_fingerprint(DECISION)) is None
    finally:
        conn.close()


# === the per-scan cap ===


def test_the_cap_holds_back_the_rest_for_the_next_scan(tmp_path: Path, index_dir: Path) -> None:
    transcript = _transcript(tmp_path / "one.jsonl", LESSON, DECISION, PATTERN)
    config = HarvestConfig(max_proposals_per_scan=2)
    first = _scan(index_dir, transcript, config=config)
    assert _contents(first) == [LESSON, DECISION]
    assert first.over_cap is True
    second = _scan(index_dir, transcript, config=config)
    assert _contents(second) == [PATTERN]
    assert second.over_cap is False
    third = _scan(index_dir, transcript, config=config)
    assert third.report is None
    assert third.transcripts_unchanged == 1


def test_the_cap_stops_before_later_transcripts(tmp_path: Path, index_dir: Path) -> None:
    first = _transcript(tmp_path / "a.jsonl", LESSON, DECISION)
    second = _transcript(tmp_path / "b.jsonl", PATTERN)
    config = HarvestConfig(max_proposals_per_scan=2)
    capped = _scan(index_dir, first, second, config=config)
    assert _contents(capped) == [LESSON, DECISION]
    assert capped.over_cap is True
    rest = _scan(index_dir, first, second, config=config)
    assert _contents(rest) == [PATTERN]
    assert (rest.transcripts_scanned, rest.transcripts_unchanged) == (1, 1)


def test_a_file_the_cap_stopped_at_with_nothing_kept_is_not_counted(
    tmp_path: Path, index_dir: Path
) -> None:
    first = _transcript(tmp_path / "a.jsonl", LESSON, DECISION)
    second = _transcript(tmp_path / "b.jsonl", PATTERN)
    with second.open("a", encoding="utf-8") as handle:
        handle.write("not json\n")
    config = HarvestConfig(max_proposals_per_scan=2)
    capped = _scan(index_dir, first, second, config=config)
    assert capped.over_cap is True
    assert capped.report is not None
    assert capped.report.sources == ["a.jsonl"]
    assert capped.transcripts_scanned == 1
    assert capped.skipped_lines == 0
    rest = _scan(index_dir, first, second, config=config)
    assert _contents(rest) == [PATTERN]
    assert rest.report is not None
    assert rest.report.sources == ["b.jsonl"]
    assert (rest.transcripts_scanned, rest.skipped_lines) == (1, 1)


# === files that cannot be read, and concurrent scans ===


def test_a_transcript_that_cannot_be_read_is_reported_and_skipped(
    tmp_path: Path, index_dir: Path
) -> None:
    good = _transcript(tmp_path / "good.jsonl", LESSON)
    missing = tmp_path / "gone.jsonl"
    outcome = _scan(index_dir, missing, good)
    assert [name for name, _reason in outcome.unreadable] == ["gone.jsonl"]
    assert _contents(outcome) == [LESSON]
    assert _scan(index_dir, missing, good).transcripts_unchanged == 1


def test_skipped_lines_are_summed_into_the_report(tmp_path: Path, index_dir: Path) -> None:
    transcript = _transcript(tmp_path / "one.jsonl", LESSON)
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write("not json\n{also not json\n")
    outcome = _scan(index_dir, transcript)
    assert outcome.skipped_lines == 2
    assert outcome.report is not None
    assert outcome.report.skipped_lines == 2


def test_a_held_lock_times_out_with_a_message(index_dir: Path) -> None:
    with scan_lock(index_dir, timeout=1.0):
        started = time.monotonic()
        with (
            pytest.raises(HarvestError, match="another harvest scan is running for this vault"),
            scan_lock(index_dir, timeout=0.3),
        ):
            pytest.fail("the lock was taken while another scan held it")
        waited = time.monotonic() - started
    assert 0.3 <= waited < 2.0


def test_a_free_lock_is_taken_without_waiting(index_dir: Path) -> None:
    with scan_lock(index_dir, timeout=0.0):
        pass
    with scan_lock(index_dir, timeout=0.0):
        pass


def test_a_lock_freed_within_the_timeout_is_taken_and_the_scan_runs(
    tmp_path: Path, index_dir: Path
) -> None:
    transcript = _transcript(tmp_path / "one.jsonl", LESSON)
    held = threading.Event()

    def hold_briefly() -> None:
        with scan_lock(index_dir, timeout=1.0):
            held.set()
            time.sleep(0.6)

    holder = threading.Thread(target=hold_briefly)
    holder.start()
    assert held.wait(timeout=5)
    started = time.monotonic()
    outcome = _scan(index_dir, transcript, lock_timeout=5.0)
    waited = time.monotonic() - started
    holder.join(timeout=5)
    assert _contents(outcome) == [LESSON]
    assert waited >= 0.1, "the scan did not wait for the holder"


def test_the_lock_file_is_private(index_dir: Path) -> None:
    with scan_lock(index_dir, timeout=0.0):
        pass
    assert stat.S_IMODE((harvest_dir(index_dir) / "scan.lock").stat().st_mode) == 0o600
