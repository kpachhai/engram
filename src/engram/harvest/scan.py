"""One harvest scan: transcripts in, at most one review report out.

A scan reads each transcript that changed since the last scan, extracts proposals with the
deterministic extractors, drops those whose ids an earlier scan already wrote, marks the
ones whose content is already stored in the vault, and writes the rest as one report. It
writes nothing to the vault itself. At most ``max_proposals_per_scan`` proposals are
written; a scan that stops there leaves the remaining transcripts unrecorded, so the next
scan carries on where it stopped.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from engram.config.models import HarvestConfig
from engram.harvest.extract import Proposal, propose
from engram.harvest.report import HarvestReport, new_report_id, write_report
from engram.harvest.state import ScanState, scan_lock
from engram.harvest.transcripts import iter_transcript_files, parse_transcript
from engram.storage.sqlite_queries import get_thought_rows_by_fingerprint
from engram.utils.fingerprint import compute_fingerprint

#: Maps a content fingerprint to the id of a stored thought holding it, or None.
DuplicateLookup = Callable[[str], str | None]


@dataclass(frozen=True)
class ScanOutcome:
    """What one scan read and wrote."""

    #: The report written, or None when the scan found nothing new.
    report: HarvestReport | None
    report_path: Path | None
    transcripts_scanned: int
    #: Transcripts skipped because they had not changed since their last scan.
    transcripts_unchanged: int
    skipped_lines: int
    #: Whether proposals were compared with the vault's stored thoughts.
    duplicates_checked: bool
    #: Whether the scan stopped at ``max_proposals_per_scan`` with more to propose.
    over_cap: bool
    #: ``(file name, reason)`` for each transcript that could not be read.
    unreadable: list[tuple[str, str]]
    #: Proposals left unmarked because the duplicate check reached its time limit.
    duplicates_unchecked: int = 0


@dataclass
class _Collected:
    proposals: list[Proposal] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    scanned: int = 0
    unchanged: int = 0
    skipped_lines: int = 0
    over_cap: bool = False
    unreadable: list[tuple[str, str]] = field(default_factory=list)


def vault_duplicate_lookup(conn: sqlite3.Connection) -> DuplicateLookup:
    """A lookup over ``conn`` that names the oldest stored thought with a fingerprint."""

    def find(fingerprint: str) -> str | None:
        rows = get_thought_rows_by_fingerprint(conn, fingerprint)
        return str(rows[0]["id"]) if rows else None

    return find


def stored_duplicate(proposal: Proposal, find_duplicate: DuplicateLookup) -> str | None:
    """The id of a stored thought holding ``proposal``'s exact content, or None."""
    return find_duplicate(compute_fingerprint(proposal.content))


def _collect(paths: Sequence[Path], config: HarvestConfig, state: ScanState) -> _Collected:
    """Read every changed transcript and gather its new proposals, up to the cap."""
    collected = _Collected()
    seen = state.seen_proposal_ids()
    for path in iter_transcript_files(paths):
        try:
            if state.already_scanned(path):
                collected.unchanged += 1
                continue
            # Taken before parsing: a file that grows meanwhile is read again next time.
            stat = path.stat()
            parsed = parse_transcript(path)
        except OSError as exc:
            collected.unreadable.append((path.name, exc.strerror or str(exc)))
            continue
        fresh = [p for p in propose(parsed, config=config) if p.proposal_id not in seen]
        kept = fresh[: config.max_proposals_per_scan - len(collected.proposals)]
        seen.update(proposal.proposal_id for proposal in kept)
        collected.proposals.extend(kept)
        complete = len(kept) == len(fresh)
        if complete or kept:
            # A file the cap stopped at before it gave anything is read again, and
            # counted, by the next scan.
            collected.scanned += 1
            collected.sources.append(path.name)
            collected.skipped_lines += parsed.skipped_lines
        state.record(
            path,
            [proposal.proposal_id for proposal in kept],
            size=stat.st_size if complete else None,
            mtime_ns=stat.st_mtime_ns if complete else None,
        )
        if not complete:
            collected.over_cap = True
            break
    return collected


def mark_duplicates(
    proposals: list[Proposal], find_duplicate: DuplicateLookup | None, seconds: float | None
) -> tuple[list[Proposal], int]:
    """``proposals`` marked, and how many were left unmarked when ``seconds`` ran out.

    The time is checked before each lookup, so a lookup already running finishes.
    """
    if find_duplicate is None:
        return proposals, 0
    deadline = None if seconds is None else time.monotonic() + seconds
    marked: list[Proposal] = []
    for index, proposal in enumerate(proposals):
        if deadline is not None and time.monotonic() >= deadline:
            return [*marked, *proposals[index:]], len(proposals) - index
        duplicate_of = stored_duplicate(proposal, find_duplicate)
        marked.append(proposal.model_copy(update={"duplicate_of": duplicate_of}))
    return marked, 0


def scan_transcripts(
    paths: Sequence[Path],
    *,
    config: HarvestConfig,
    index_dir: Path,
    vault: str,
    find_duplicate: DuplicateLookup | None,
    lock_timeout: float,
    now: datetime | None = None,
    duplicate_seconds: float | None = None,
) -> ScanOutcome:
    """Scan ``paths`` (files, or directories walked for ``*.jsonl``) into one report.

    Holds the vault's scan lock throughout. The scan state is saved after the report is
    written, so a scan that fails before then leaves both as they were.

    Args:
        paths: Transcript files or directories of them.
        config: The harvest settings.
        index_dir: The vault's index directory, which holds the harvest state.
        vault: The vault's name, recorded on the report.
        find_duplicate: Lookup from a content fingerprint to a stored thought's id;
            None skips the duplicate check.
        lock_timeout: Seconds to wait for another scan of the vault to finish.
        now: The report's creation time; defaults to the current time.
        duplicate_seconds: Longest the duplicate check may take in all; None sets no
            limit. Proposals it has not reached when the time is up stay unmarked, and
            the report counts them.

    Raises:
        HarvestError: when the scan state cannot be read, or another scan still holds
            the lock after ``lock_timeout`` seconds.
    """
    with scan_lock(index_dir, timeout=lock_timeout):
        state = ScanState.load(index_dir)
        collected = _collect(paths, config, state)
        proposals, unchecked = mark_duplicates(
            collected.proposals, find_duplicate, duplicate_seconds
        )
        report: HarvestReport | None = None
        report_file: Path | None = None
        if proposals:
            created_at = now if now is not None else datetime.now(UTC)
            report = HarvestReport(
                report_id=new_report_id(created_at),
                created_at=created_at,
                vault=vault,
                sources=collected.sources,
                proposals=proposals,
                skipped_lines=collected.skipped_lines,
                duplicates_unchecked=unchecked,
            )
            report_file = write_report(report, index_dir=index_dir)
        state.save()
    return ScanOutcome(
        report=report,
        report_path=report_file,
        transcripts_scanned=collected.scanned,
        transcripts_unchanged=collected.unchanged,
        skipped_lines=collected.skipped_lines,
        duplicates_checked=find_duplicate is not None,
        over_cap=collected.over_cap,
        unreadable=collected.unreadable,
        duplicates_unchecked=unchecked,
    )


__all__ = [
    "DuplicateLookup",
    "ScanOutcome",
    "mark_duplicates",
    "scan_transcripts",
    "stored_duplicate",
    "vault_duplicate_lookup",
]
