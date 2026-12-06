"""``apply_report``: capture accepted proposals and record each outcome in the report.

A fake sink stands in for ``engram serve`` in the unit tests; the integration tests give
``apply_report`` a sink backed by an in-process MCP server, and one test runs
:class:`McpServeSink` against a stand-in serve command that exits at once.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import uuid
from collections.abc import Generator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastmcp import Client, FastMCP

from engram.config.models import (
    AggregatorConfig,
    BriefConfig,
    CaptureConfig,
    EffectiveConfig,
    RoutingRule,
    SyncConfig,
)
from engram.errors import HarvestError
from engram.harvest import (
    HarvestReport,
    Proposal,
    apply_lock,
    load_report,
    proposal_id_for,
    vault_duplicate_lookup,
    write_report,
)
from engram.harvest import apply as apply_module
from engram.harvest.apply import (
    ApplyResult,
    McpClientSink,
    McpServeSink,
    ProposalOutcome,
    apply_report,
    serve_command,
    transcript_ref,
)
from engram.mcp.deps import HandlerDeps
from engram.mcp.server import build_multivault_server, build_server
from engram.models.frontmatter import Portability
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage
from engram.storage.sqlite import open_connection_readonly
from engram.team.members import MemberEntry, MembersList
from engram.team.policy import TeamVaultPolicy
from engram.utils.fingerprint import compute_fingerprint

BASE = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
LESSON = "[Lesson] Widgets need gaskets"
DECISION = "[Decision] Ship the north gate first"
NOTE = "[Note] Paddock fence runs east"
STORED = "018f0000-0000-7000-8000-000000000000"
UNKNOWN = "ffffffffffffffff"
#: Every capture names the vault the report was scanned for, so routing never moves it.
HARVEST_METADATA = {
    "tags": ["harvested"],
    "source": "harvest",
    "vault": "primary",
    "sources": [{"ref": "session.jsonl#session=s-1&message=m-1", "kind": "transcript"}],
}

_DIM = 4
_VECTOR = [1.0, 0.0, 0.0, 0.0]


def _proposal(
    content: str,
    *,
    portability: Portability = "sensitive",
    duplicate_of: str | None = None,
    status: str = "pending",
    applied_id: str | None = None,
) -> Proposal:
    return Proposal.model_validate(
        {
            "proposal_id": proposal_id_for(content),
            "prefix": content[1 : content.index("]")],
            "content": content,
            "portability": portability,
            "kind": "marked",
            "session_id": "s-1",
            "message_id": "m-1",
            "timestamp": BASE,
            "transcript": "session.jsonl",
            "duplicate_of": duplicate_of,
            "status": status,
            "applied_id": applied_id,
        }
    )


def _write(index_dir: Path, proposals: Sequence[Proposal], *, vault: str = "primary") -> Path:
    report = HarvestReport(
        report_id="20260304T050607000000Z-abcd",
        created_at=BASE,
        vault=vault,
        sources=["session.jsonl"],
        proposals=list(proposals),
        skipped_lines=0,
    )
    return write_report(report, index_dir=index_dir)


def _statuses(path: Path) -> dict[str, tuple[str, str | None, str | None]]:
    """Each proposal's (status, applied_id, error) as stored on disk, by content."""
    return {p.content: (p.status, p.applied_id, p.error) for p in load_report(path).proposals}


def _thought_id(content: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, content))


class _Interrupted(BaseException):
    """Stands in for Ctrl-C: not an ``Exception``, so apply does not record it as a failure."""


class FakeSink:
    """Records every capture; fails the contents in ``fail`` and answers the rest."""

    def __init__(
        self,
        *,
        fail: Sequence[str] = (),
        responses: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.fail = set(fail)
        self.responses = responses or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((content, metadata))
        if content in self.fail:
            msg = "index is locked by another writer"
            raise RuntimeError(msg)
        return self.responses.get(content, {"id": _thought_id(content), "deduplicated": False})

    @property
    def contents(self) -> list[str]:
        return [content for content, _metadata in self.calls]


async def _apply(path: Path, sink: Any, **kwargs: Any) -> ApplyResult:
    return await apply_report(path, sink=sink, **kwargs)


@pytest.fixture
def index_dir(tmp_path: Path) -> Path:
    return tmp_path / "vault" / ".indexes"


# === which proposals a run captures ===


async def test_all_applies_pending_non_duplicates_only(index_dir: Path) -> None:
    path = _write(
        index_dir,
        [
            _proposal(LESSON),
            _proposal(DECISION, duplicate_of=STORED),
            _proposal(NOTE, status="rejected"),
        ],
    )
    sink = FakeSink()
    result = await _apply(path, sink, accept_all=True)
    assert sink.contents == [LESSON]
    assert (result.applied, result.failed, result.skipped, result.rejected) == (1, 0, 2, 0)
    assert result.report_path == path
    stored = _statuses(path)
    assert stored[LESSON] == ("applied", _thought_id(LESSON), None)
    assert stored[DECISION] == ("pending", None, None)
    assert stored[NOTE] == ("rejected", None, None)
    (duplicate,) = [o for o in result.outcomes if o.proposal_id == proposal_id_for(DECISION)]
    assert duplicate.outcome == "skipped"
    assert duplicate.detail is not None
    assert STORED in duplicate.detail
    assert "--include-duplicates" in duplicate.detail


async def test_include_duplicates_captures_them_too(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION, duplicate_of=STORED)])
    sink = FakeSink()
    result = await _apply(path, sink, accept_all=True, include_duplicates=True)
    assert sink.contents == [LESSON, DECISION]
    assert result.applied == 2
    assert _statuses(path)[DECISION][0] == "applied"


async def test_accept_applies_exactly_the_listed_ids(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION), _proposal(NOTE)])
    sink = FakeSink()
    result = await _apply(path, sink, accept=[proposal_id_for(NOTE), proposal_id_for(LESSON)])
    assert sink.contents == [LESSON, NOTE]
    assert [o.proposal_id for o in result.outcomes] == [
        proposal_id_for(LESSON),
        proposal_id_for(NOTE),
    ]
    assert _statuses(path)[DECISION] == ("pending", None, None)


async def test_an_accepted_duplicate_is_skipped_without_the_flag(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(DECISION, duplicate_of=STORED)])
    sink = FakeSink()
    result = await _apply(path, sink, accept=[proposal_id_for(DECISION)])
    assert sink.calls == []
    assert result.skipped == 1
    assert _statuses(path)[DECISION] == ("pending", None, None)


async def test_metadata_carries_the_proposal_tier_unchanged(index_dir: Path) -> None:
    tiers: dict[str, Portability] = {LESSON: "block", DECISION: "portable", NOTE: "sensitive"}
    path = _write(index_dir, [_proposal(c, portability=t) for c, t in tiers.items()])
    sink = FakeSink()
    await _apply(path, sink, accept_all=True)
    assert len(sink.calls) == 3
    for content, metadata in sink.calls:
        prefix = content[1 : content.index("]")]
        assert metadata == {"prefix": prefix, "portability": tiers[content], **HARVEST_METADATA}


QUOTE = "We fitted gaskets to every widget after the third leak"


def _client(content: str, *, grounded: bool) -> Proposal:
    return _proposal(content).model_copy(
        update={"kind": "client", "quote": QUOTE, "grounded": grounded}
    )


async def test_a_grounded_quote_is_recorded_on_the_transcript_source(index_dir: Path) -> None:
    path = _write(index_dir, [_client(LESSON, grounded=True)])
    sink = FakeSink()
    await _apply(path, sink, accept_all=True)
    [(_content, metadata)] = sink.calls
    assert metadata["sources"] == [
        {"ref": "session.jsonl#session=s-1&message=m-1", "kind": "transcript", "quote": QUOTE}
    ]


async def test_all_skips_an_ungrounded_proposal_and_accept_captures_it(index_dir: Path) -> None:
    path = _write(index_dir, [_client(LESSON, grounded=False), _proposal(DECISION)])
    sink = FakeSink()
    result = await _apply(path, sink, accept_all=True)
    assert sink.contents == [DECISION]
    (skipped,) = [o for o in result.outcomes if o.outcome == "skipped"]
    assert skipped.detail == (
        "quote not found in the transcript; name it with --accept to capture it anyway"
    )
    assert _statuses(path)[LESSON] == ("pending", None, None)

    named = FakeSink()
    await _apply(path, named, accept=[proposal_id_for(LESSON)])
    [(content, metadata)] = named.calls
    assert content == LESSON
    # An ungrounded quote is not recorded as the passage the thought rests on.
    assert metadata["sources"] == HARVEST_METADATA["sources"]


async def test_a_proposal_without_a_quote_keeps_its_plain_source(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON)])
    sink = FakeSink()
    await _apply(path, sink, accept_all=True)
    assert "quote" not in sink.calls[0][1]["sources"][0]


# === duplicates are checked again before the first capture ===


class _Lookup:
    """A duplicate lookup over ``stored`` (content to thought id) that records each call."""

    def __init__(self, stored: dict[str, str] | None = None, *, error: Exception | None = None):
        self._ids = {compute_fingerprint(c): tid for c, tid in (stored or {}).items()}
        self._error = error
        self.calls: list[str] = []

    def __call__(self, fingerprint: str) -> str | None:
        self.calls.append(fingerprint)
        if self._error is not None:
            raise self._error
        return self._ids.get(fingerprint)


async def test_a_duplicate_stored_after_the_scan_is_skipped_and_recorded(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION)])
    sink = FakeSink()
    result = await _apply(path, sink, accept_all=True, find_duplicate=_Lookup({LESSON: STORED}))
    assert sink.contents == [DECISION]
    (skipped,) = [o for o in result.outcomes if o.outcome == "skipped"]
    assert skipped.proposal_id == proposal_id_for(LESSON)
    assert skipped.detail == (
        f"duplicate of stored thought {STORED}; pass --include-duplicates to capture it anyway"
    )
    stored = {p.content: p for p in load_report(path).proposals}
    assert (stored[LESSON].status, stored[LESSON].duplicate_of) == ("pending", STORED)
    assert stored[DECISION].duplicate_of is None


async def test_include_duplicates_captures_a_duplicate_found_at_apply(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON)])
    sink = FakeSink()
    lookup = _Lookup({LESSON: STORED})
    result = await _apply(
        path, sink, accept_all=True, include_duplicates=True, find_duplicate=lookup
    )
    assert (result.applied, sink.contents) == (1, [LESSON])
    (proposal,) = load_report(path).proposals
    assert (proposal.status, proposal.duplicate_of) == ("applied", STORED)


async def test_a_stale_mark_is_cleared_once_its_twin_is_gone(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON, duplicate_of=STORED)])
    sink = FakeSink()
    result = await _apply(path, sink, accept_all=True, find_duplicate=_Lookup())
    assert (result.applied, sink.contents) == (1, [LESSON])
    (proposal,) = load_report(path).proposals
    assert (proposal.status, proposal.duplicate_of) == ("applied", None)


async def test_only_proposals_the_run_would_capture_are_checked_again(index_dir: Path) -> None:
    path = _write(
        index_dir,
        [
            _proposal(LESSON),
            _proposal(DECISION, duplicate_of=STORED),
            _proposal(NOTE, status="applied", applied_id=STORED),
        ],
    )
    lookup = _Lookup()
    await _apply(
        path,
        FakeSink(),
        accept=[proposal_id_for(LESSON), proposal_id_for(NOTE)],
        find_duplicate=lookup,
    )
    assert lookup.calls == [compute_fingerprint(LESSON)]
    assert _statuses(path)[DECISION] == ("pending", None, None)
    assert {p.content: p.duplicate_of for p in load_report(path).proposals}[DECISION] == STORED


async def test_a_failed_duplicate_check_captures_nothing(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION)])
    before = path.read_bytes()
    sink = FakeSink()
    lookup = _Lookup(error=sqlite3.OperationalError("database is locked"))
    with pytest.raises(sqlite3.OperationalError):
        await _apply(path, sink, accept_all=True, find_duplicate=lookup)
    assert sink.calls == []
    assert path.read_bytes() == before


# === validation happens before any capture ===


@pytest.mark.parametrize(
    ("kwargs", "named"),
    [
        ({"accept": [proposal_id_for(LESSON), UNKNOWN]}, UNKNOWN),
        ({"accept_all": True, "reject": [UNKNOWN]}, UNKNOWN),
        ({"accept": [proposal_id_for(LESSON)], "reject": [proposal_id_for(LESSON)]}, "both"),
        ({}, "--accept"),
        ({"accept": [proposal_id_for(LESSON)], "accept_all": True}, "not both"),
    ],
)
async def test_a_bad_selection_stops_before_any_capture(
    index_dir: Path, kwargs: dict[str, Any], named: str
) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION)])
    before = path.read_bytes()
    sink = FakeSink()
    with pytest.raises(HarvestError, match=named):
        await _apply(path, sink, **kwargs)
    assert sink.calls == []
    assert path.read_bytes() == before


async def test_reject_marks_proposals_rejected_without_capturing(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION, status="failed")])
    sink = FakeSink()
    result = await _apply(path, sink, reject=[proposal_id_for(LESSON), proposal_id_for(DECISION)])
    assert sink.calls == []
    assert result.rejected == 2
    assert _statuses(path) == {
        LESSON: ("rejected", None, None),
        DECISION: ("rejected", None, None),
    }


async def test_all_with_reject_captures_everything_else(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION)])
    sink = FakeSink()
    result = await _apply(path, sink, accept_all=True, reject=[proposal_id_for(DECISION)])
    assert sink.contents == [LESSON]
    assert (result.applied, result.rejected) == (1, 1)
    assert _statuses(path)[DECISION][0] == "rejected"


async def test_reject_never_unmarks_an_applied_proposal(index_dir: Path) -> None:
    applied = _thought_id(LESSON)
    path = _write(index_dir, [_proposal(LESSON, status="applied", applied_id=applied)])
    result = await _apply(path, FakeSink(), reject=[proposal_id_for(LESSON)])
    assert (result.rejected, result.skipped) == (0, 1)
    assert _statuses(path)[LESSON] == ("applied", applied, None)


async def test_accept_brings_back_a_rejected_proposal_but_all_leaves_it(index_dir: Path) -> None:
    path = _write(
        index_dir, [_proposal(LESSON, status="rejected"), _proposal(DECISION, status="rejected")]
    )
    untouched = FakeSink()
    result = await _apply(path, untouched, accept_all=True)
    assert untouched.calls == []
    assert [o.detail for o in result.outcomes] == ["rejected earlier", "rejected earlier"]
    sink = FakeSink()
    result = await _apply(path, sink, accept=[proposal_id_for(LESSON)])
    assert sink.contents == [LESSON]
    assert result.applied == 1
    assert _statuses(path) == {
        LESSON: ("applied", _thought_id(LESSON), None),
        DECISION: ("rejected", None, None),
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"accept_all": True},
        {"accept": [proposal_id_for(LESSON)]},
        {"accept": [proposal_id_for(LESSON)], "include_duplicates": True},
    ],
    ids=["all", "accept", "accept-with-duplicates"],
)
async def test_an_applied_proposal_is_never_sent_again(
    index_dir: Path, kwargs: dict[str, Any]
) -> None:
    path = _write(index_dir, [_proposal(LESSON, status="applied", applied_id=STORED)])
    before = path.read_bytes()
    sink = FakeSink()
    result = await _apply(path, sink, **kwargs)
    assert sink.calls == []
    (outcome,) = result.outcomes
    assert outcome.outcome == "skipped"
    assert outcome.detail == f"already applied as {STORED}; not sent again"
    assert path.read_bytes() == before


# === failures, retries and the report on disk ===


async def test_a_sink_exception_fails_that_proposal_and_the_run_goes_on(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION)])
    sink = FakeSink(fail=[LESSON])
    result = await _apply(path, sink, accept_all=True)
    assert sink.contents == [LESSON, DECISION]
    assert (result.applied, result.failed) == (1, 1)
    status, applied_id, error = _statuses(path)[LESSON]
    assert (status, applied_id) == ("failed", None)
    assert error == "index is locked by another writer"
    assert _statuses(path)[DECISION][0] == "applied"


async def test_an_error_is_one_line_without_the_proposal_text(index_dir: Path) -> None:
    content = "[Lesson] Widgets need gaskets\n\nand the gaskets need grease"

    class LeakySink(FakeSink):
        async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
            msg = f"could not store {content!s}\nTraceback (most recent call last):\n  boom"
            raise ValueError(msg)

    path = _write(index_dir, [_proposal(content)])
    await _apply(path, LeakySink(), accept_all=True)
    _status, _applied_id, error = _statuses(path)[content]
    assert error is not None
    assert "\n" not in error
    assert "gaskets" not in error
    assert error.startswith("could not store")


@pytest.mark.parametrize(
    "response",
    [{"deduplicated": False}, {"id": "not-a-uuid"}, {"id": 7}, {}],
    ids=["no-id", "bad-id", "number-id", "empty"],
)
async def test_a_response_without_a_parseable_id_is_never_applied(
    index_dir: Path, response: dict[str, Any]
) -> None:
    path = _write(index_dir, [_proposal(LESSON)])
    result = await _apply(path, FakeSink(responses={LESSON: response}), accept_all=True)
    assert result.failed == 1
    status, applied_id, error = _statuses(path)[LESSON]
    assert (status, applied_id) == ("failed", None)
    assert error


async def test_a_deduplicated_response_counts_as_applied_with_the_stored_id(
    index_dir: Path,
) -> None:
    path = _write(index_dir, [_proposal(LESSON)])
    sink = FakeSink(responses={LESSON: {"id": STORED, "deduplicated": True, "extra": 1}})
    result = await _apply(path, sink, accept_all=True)
    assert result.applied == 1
    (outcome,) = result.outcomes
    assert (outcome.outcome, outcome.detail, outcome.deduplicated) == ("applied", STORED, True)
    assert _statuses(path)[LESSON] == ("applied", STORED, None)


async def test_a_rerun_skips_applied_proposals_and_retries_failed_ones(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION)])
    await _apply(path, FakeSink(fail=[DECISION]), accept_all=True)
    assert _statuses(path)[DECISION][0] == "failed"
    sink = FakeSink()
    result = await _apply(path, sink, accept_all=True)
    assert sink.contents == [DECISION]
    assert (result.applied, result.skipped) == (1, 1)
    assert _statuses(path)[DECISION] == ("applied", _thought_id(DECISION), None)
    again = FakeSink()
    await _apply(path, again, accept=[proposal_id_for(LESSON)])
    assert again.calls == []


async def test_the_report_is_rewritten_after_every_proposal(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION), _proposal(NOTE)])
    seen: list[dict[str, str]] = []

    class SnapshotSink(FakeSink):
        async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
            seen.append({c: s[0] for c, s in _statuses(path).items()})
            if content == NOTE:
                raise _Interrupted
            return await super().capture(content, metadata)

    with pytest.raises(_Interrupted):
        await _apply(path, SnapshotSink(fail=[DECISION]), accept_all=True)
    assert seen[1][LESSON] == "applied"
    assert seen[2][DECISION] == "failed"
    # An interrupted run leaves on disk exactly what the vault was given.
    assert {c: s[0] for c, s in _statuses(path).items()} == {
        LESSON: "applied",
        DECISION: "failed",
        NOTE: "pending",
    }


async def test_the_report_on_disk_records_every_status(index_dir: Path) -> None:
    extra = "[Pattern] Gaskets come in threes"
    path = _write(
        index_dir,
        [
            _proposal(LESSON),
            _proposal(DECISION),
            _proposal(NOTE),
            _proposal(extra, duplicate_of=STORED),
        ],
    )
    sink = FakeSink(fail=[DECISION])
    result = await _apply(path, sink, accept_all=True, reject=[proposal_id_for(NOTE)])
    assert (result.applied, result.failed, result.skipped, result.rejected) == (1, 1, 1, 1)
    assert {c: s[0] for c, s in _statuses(path).items()} == {
        LESSON: "applied",
        DECISION: "failed",
        NOTE: "rejected",
        extra: "pending",
    }


async def test_a_long_error_is_cut_to_300_characters(index_dir: Path) -> None:
    class VerboseSink(FakeSink):
        async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("x" * 1000)

    path = _write(index_dir, [_proposal(LESSON)])
    await _apply(path, VerboseSink(), accept_all=True)
    error = _statuses(path)[LESSON][2]
    assert error is not None
    assert len(error) == 300
    assert error.endswith("...")


async def test_each_outcome_is_reported_once_its_proposal_is_recorded(index_dir: Path) -> None:
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION), _proposal(NOTE)])
    delivered: list[ProposalOutcome] = []
    seen_before_capture: list[int] = []

    def on_outcome(outcome: ProposalOutcome) -> None:
        stored = {p.proposal_id: p.status for p in load_report(path).proposals}
        assert stored[outcome.proposal_id] == outcome.outcome
        delivered.append(outcome)

    class CountingSink(FakeSink):
        async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
            seen_before_capture.append(len(delivered))
            return await super().capture(content, metadata)

    result = await _apply(
        path, CountingSink(fail=[DECISION]), accept_all=True, on_outcome=on_outcome
    )
    assert seen_before_capture == [0, 1, 2]
    assert tuple(delivered) == result.outcomes
    assert [o.outcome for o in delivered] == ["applied", "failed", "applied"]


# === one apply per report at a time ===


async def test_a_held_report_lock_stops_apply_and_leaves_the_report_alone(
    index_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(index_dir, [_proposal(LESSON)])
    before = path.read_bytes()
    monkeypatch.setattr(apply_module, "APPLY_LOCK_TIMEOUT_SECONDS", 0.3)
    sink = FakeSink()
    with (
        apply_lock(path, timeout=0.0),
        pytest.raises(HarvestError, match="another harvest apply is running on this report"),
    ):
        await _apply(path, sink, accept_all=True)
    assert sink.calls == []
    assert path.read_bytes() == before


async def test_the_lock_is_per_report_and_owner_only(index_dir: Path) -> None:
    held = _write(index_dir, [_proposal(LESSON)])
    other_report = load_report(held).model_copy(update={"report_id": "20260304T050607000000Z-ef01"})
    other = write_report(other_report, index_dir=index_dir)
    with apply_lock(held, timeout=0.0):
        lock = index_dir / "harvest" / f"{held.name}.lock"
        assert lock.is_file()
        assert lock.stat().st_mode & 0o777 == 0o600
        result = await _apply(other, FakeSink(), accept_all=True)
    assert result.applied == 1
    assert _statuses(held)[LESSON][0] == "pending"


async def test_the_report_lock_is_released_when_apply_stops_with_an_error(
    index_dir: Path,
) -> None:
    path = _write(index_dir, [_proposal(LESSON)])
    with pytest.raises(HarvestError, match=UNKNOWN):
        await _apply(path, FakeSink(), accept=[UNKNOWN])
    with apply_lock(path, timeout=0.0):
        pass


def test_the_lock_follows_the_real_report_file_through_a_symlinked_directory(
    index_dir: Path, tmp_path: Path
) -> None:
    path = _write(index_dir, [_proposal(LESSON)])
    linked = tmp_path / "linked-harvest"
    linked.symlink_to(path.parent, target_is_directory=True)
    with (
        apply_lock(linked / path.name, timeout=0.0),
        pytest.raises(HarvestError, match="another harvest apply"),
        apply_lock(path, timeout=0.0),
    ):
        pass


def test_the_lock_follows_a_symlinked_report_file_to_the_real_one(
    index_dir: Path, tmp_path: Path
) -> None:
    path = _write(index_dir, [_proposal(LESSON)])
    linked = tmp_path / "review-this.json"
    linked.symlink_to(path)
    with (
        apply_lock(linked, timeout=0.0),
        pytest.raises(HarvestError, match="another harvest apply"),
        apply_lock(path, timeout=0.0),
    ):
        pass
    assert not (tmp_path / "review-this.json.lock").exists()


# === McpServeSink: engram serve over stdio ===

_STUB_SERVE = """
import json, os, sys, uuid
from typing import Any
from fastmcp import FastMCP

record = sys.argv[1]
mcp = FastMCP("stub-serve")


@mcp.tool
def capture_thought(content: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    with open(record, "a", encoding="utf-8") as fh:
        probe = os.environ.get("ENGRAM_APPLY_PROBE")
        fh.write(json.dumps({"content": content, "metadata": metadata, "probe": probe}) + "\\n")
    return {"id": str(uuid.uuid5(uuid.NAMESPACE_URL, content)), "deduplicated": False}


mcp.run(transport="stdio", show_banner=False)
"""


async def test_serve_sink_captures_over_stdio_with_the_callers_environment(
    index_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "stub_serve.py"
    script.write_text(_STUB_SERVE, encoding="utf-8")
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("ENGRAM_APPLY_PROBE", "inherited")
    path = _write(index_dir, [_proposal(LESSON, portability="block"), _proposal(DECISION)])
    async with McpServeSink([sys.executable, str(script), str(record)]) as sink:
        result = await apply_report(path, accept_all=True, sink=sink)
    assert result.applied == 2
    sent = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert sent == [
        {
            "content": LESSON,
            "metadata": {"prefix": "Lesson", "portability": "block", **HARVEST_METADATA},
            "probe": "inherited",
        },
        {
            "content": DECISION,
            "metadata": {"prefix": "Decision", "portability": "sensitive", **HARVEST_METADATA},
            "probe": "inherited",
        },
    ]
    assert _statuses(path)[LESSON] == ("applied", _thought_id(LESSON), None)


async def test_serve_that_cannot_start_fails_every_proposal_it_tried(
    index_dir: Path, tmp_path: Path
) -> None:
    starts = tmp_path / "starts"
    script = (
        "import sys; open(sys.argv[1], 'a').write('x'); "
        "print('engram serve: no daemon running; run `engram daemon start`', file=sys.stderr); "
        "sys.exit(2)"
    )
    path = _write(
        index_dir,
        [_proposal(LESSON), _proposal(DECISION), _proposal(NOTE, duplicate_of=STORED)],
    )
    async with McpServeSink([sys.executable, "-c", script, str(starts)]) as sink:
        result = await apply_report(path, accept_all=True, sink=sink)
    assert (result.applied, result.failed, result.skipped) == (0, 2, 1)
    # serve is started once; a start that failed is not retried for every proposal
    assert starts.read_text(encoding="utf-8") == "x"
    for content in (LESSON, DECISION):
        status, applied_id, error = _statuses(path)[content]
        assert (status, applied_id) == ("failed", None)
        assert error is not None
        assert "engram daemon start" in error
    assert _statuses(path)[NOTE][0] == "pending"


_STAND_IN = """
import asyncio, os, sys, time
from typing import Any

mode, pid_file = sys.argv[1], sys.argv[2]
with open(pid_file, "w", encoding="utf-8") as fh:
    fh.write(str(os.getpid()))
if mode == "mute":
    time.sleep(60)
if mode == "slow-start":
    time.sleep(2)
os.environ["FASTMCP_LOG_LEVEL"] = "ERROR"
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

mcp = FastMCP("stand-in")


@mcp.tool
async def capture_thought(content: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    if mode == "slow-start":
        return {"id": "018f0000-0000-7000-8000-0000000000aa", "deduplicated": False}
    if mode == "refuse-first":
        with open(pid_file + ".calls", "a+", encoding="utf-8") as fh:
            fh.write(content + "\\n")
            fh.seek(0)
            calls = len(fh.read().splitlines())
        if calls == 1:
            raise ToolError("vault is read-only")
        return {"id": "018f0000-0000-7000-8000-0000000000aa", "deduplicated": False}
    if mode == "hang":
        await asyncio.sleep(60)
    if mode == "die-loud":
        print("stand-in lost its vault", file=sys.stderr, flush=True)
    os._exit(0)


mcp.run(transport="stdio", show_banner=False)
"""


REFUSING_STAND_IN_ID = "018f0000-0000-7000-8000-0000000000aa"
#: A start bound no interpreter needs, so only the 1 s call timeout is under test. Under
#: PYTHONTRACEMALLOC=25, which the stand-ins inherit, importing fastmcp alone took 28 s.
STAND_IN_START_SECONDS = 60.0


def _stand_in(tmp_path: Path, mode: str) -> tuple[list[str], Path]:
    script = tmp_path / "stand_in.py"
    script.write_text(_STAND_IN, encoding="utf-8")
    pid_file = tmp_path / f"{mode}.pid"
    return [sys.executable, str(script), mode, str(pid_file)], pid_file


def _assert_reaped(pid_file: Path) -> None:
    """The stand-in has exited and been waited for: its pid no longer exists."""
    pid = int(pid_file.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"stand-in serve {pid} is still running or was never reaped")


@pytest.mark.parametrize(
    ("mode", "cause"),
    [
        ("hang", "no answer within 1 s"),
        ("die", "connection closed"),
        ("die-loud", "stand-in lost its vault"),
    ],
)
async def test_a_serve_that_stops_answering_fails_the_rest_at_once(
    index_dir: Path, tmp_path: Path, mode: str, cause: str
) -> None:
    command, pid_file = _stand_in(tmp_path, mode)
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION), _proposal(NOTE)])
    finished: list[float] = []
    started = time.monotonic()
    async with McpServeSink(command, timeout=1.0, init_timeout=STAND_IN_START_SECONDS) as sink:
        result = await apply_report(
            path,
            accept_all=True,
            sink=sink,
            on_outcome=lambda _o: finished.append(time.monotonic()),
        )
    assert finished[-1] - started < STAND_IN_START_SECONDS + 2.0
    # Only the first capture waits on serve; the rest fail without another call.
    assert finished[-1] - finished[0] < 0.5
    assert result.failed == 3
    expected = f"engram serve stopped answering: {cause}"
    assert _statuses(path) == {c: ("failed", None, expected) for c in (LESSON, DECISION, NOTE)}
    _assert_reaped(pid_file)


async def test_a_server_error_from_serve_fails_only_that_proposal(
    index_dir: Path, tmp_path: Path
) -> None:
    command, pid_file = _stand_in(tmp_path, "refuse-first")
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION)])
    # No timeout is under test here; a slow interpreter's first call can take over 1 s.
    bound = STAND_IN_START_SECONDS
    async with McpServeSink(command, timeout=bound, init_timeout=bound) as sink:
        result = await apply_report(path, accept_all=True, sink=sink)
    assert (result.applied, result.failed) == (1, 1)
    status, applied_id, error = _statuses(path)[LESSON]
    assert (status, applied_id) == ("failed", None)
    assert error is not None
    assert "\n" not in error
    assert "vault is read-only" in error
    assert _statuses(path)[DECISION] == ("applied", REFUSING_STAND_IN_ID, None)
    # The error answer did not mark serve unusable: the second capture reached it.
    calls = Path(f"{pid_file}.calls").read_text(encoding="utf-8").splitlines()
    assert calls == [LESSON, DECISION]
    _assert_reaped(pid_file)


async def test_a_serve_that_never_answers_names_the_timeout(
    index_dir: Path, tmp_path: Path
) -> None:
    command, pid_file = _stand_in(tmp_path, "mute")
    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION)])
    started = time.monotonic()
    # The start timeout is what this case checks, so it is the short one; calls get longer.
    async with McpServeSink(command, timeout=STAND_IN_START_SECONDS, init_timeout=1.0) as sink:
        result = await apply_report(path, accept_all=True, sink=sink)
    assert time.monotonic() - started < 10.0, "the start waited on the call timeout"
    assert result.failed == 2
    expected = "engram serve did not answer within 1 s"
    assert _statuses(path) == {c: ("failed", None, expected) for c in (LESSON, DECISION)}
    _assert_reaped(pid_file)


async def test_a_slow_start_is_bounded_by_init_timeout_not_the_call_timeout(
    index_dir: Path, tmp_path: Path
) -> None:
    command, pid_file = _stand_in(tmp_path, "slow-start")
    path = _write(index_dir, [_proposal(LESSON)])
    async with McpServeSink(command, timeout=1.0, init_timeout=STAND_IN_START_SECONDS) as sink:
        result = await apply_report(path, accept_all=True, sink=sink)
    assert _statuses(path)[LESSON] == ("applied", REFUSING_STAND_IN_ID, None)
    assert result.applied == 1
    _assert_reaped(pid_file)


async def test_serve_sink_starts_nothing_for_a_reject_only_run(
    index_dir: Path, tmp_path: Path
) -> None:
    starts = tmp_path / "starts"
    script = "import sys; open(sys.argv[1], 'a').write('x'); sys.exit(2)"
    path = _write(index_dir, [_proposal(LESSON)])
    async with McpServeSink([sys.executable, "-c", script, str(starts)]) as sink:
        result = await apply_report(path, reject=[proposal_id_for(LESSON)], sink=sink)
    assert result.rejected == 1
    assert not starts.exists()


# === through an in-process engram MCP server ===


class _Embedder:
    dimension: int = _DIM
    model_name: str = "stub-model"

    def embed(self, text: str) -> list[float]:
        del text
        return list(_VECTOR)

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


@pytest.fixture
def storage(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    vault = VaultStorage(
        thoughts_dir=tmp_path / "vault" / "thoughts",
        index_db_path=tmp_path / "vault" / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="primary",
    )
    yield vault
    vault.close()


def _single(storage: VaultStorage) -> FastMCP[Any]:
    return build_server(storage, _Embedder(), default_user="harvest-tester")


def _multi(storage: VaultStorage) -> FastMCP[Any]:
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    root = storage.thoughts_dir.parent
    config = EffectiveConfig(
        default_user="harvest-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=CaptureConfig(),
        brief=BriefConfig(),
    )
    embedder = _Embedder()
    deps = HandlerDeps(
        registry=registry,
        embedder=embedder,
        config=config,
    )
    return build_multivault_server(registry, embedder, deps, default_user="harvest-tester")


@pytest.mark.parametrize("builder", [_single, _multi], ids=["build_server", "multivault"])
async def test_apply_through_an_engram_server_tags_and_attributes_each_capture(
    storage: VaultStorage, index_dir: Path, builder: Any
) -> None:
    stored = storage.capture(content=DECISION, embedding=list(_VECTOR), portability="sensitive")
    path = _write(
        index_dir,
        [
            _proposal(LESSON, portability="block"),
            _proposal(DECISION),
            _proposal(NOTE, duplicate_of=str(stored.id)),
        ],
    )
    async with Client(builder(storage)) as client:
        result = await apply_report(path, accept_all=True, sink=McpClientSink(client))
        listed = await client.call_tool("list_thoughts", {"filter": {"tags": ["harvested"]}})
    assert (result.applied, result.failed, result.skipped) == (2, 0, 1)
    data = listed.structured_content
    assert isinstance(data, dict)
    rows = {row["id"]: row for row in data["results"]}
    statuses = _statuses(path)
    new_id = statuses[LESSON][1]
    assert statuses[LESSON][0] == "applied"
    assert statuses[DECISION] == ("applied", str(stored.id), None)
    assert set(rows) == {new_id, str(stored.id)}
    assert rows[new_id]["source"] == "harvest"
    assert rows[new_id]["portability"] == "block"
    assert rows[new_id]["prefix"] == "Lesson"
    for row in rows.values():
        assert "harvested" in row["tags"]
    deduplicated = [o.deduplicated for o in result.outcomes if o.outcome == "applied"]
    assert deduplicated == [False, True]
    assert new_id is not None
    captured = storage.get_by_id(new_id)
    assert captured is not None
    assert captured.sources is not None
    [source] = captured.sources
    assert (source.ref, source.kind) == ("session.jsonl#session=s-1&message=m-1", "transcript")
    assert source.checked_at is not None


async def test_a_server_error_fails_the_proposal_and_marks_nothing_applied(
    index_dir: Path,
) -> None:
    stub: FastMCP[Any] = FastMCP("broken")

    @stub.tool
    def capture_thought(content: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        del content, metadata
        msg = "vault is read-only"
        raise ValueError(msg)

    path = _write(index_dir, [_proposal(LESSON), _proposal(DECISION)])
    async with Client(stub) as client:
        result = await apply_report(path, accept_all=True, sink=McpClientSink(client))
    assert (result.applied, result.failed) == (0, 2)
    for content in (LESSON, DECISION):
        status, applied_id, error = _statuses(path)[content]
        assert (status, applied_id) == ("failed", None)
        assert error is not None
        assert "read-only" in error


@pytest.mark.parametrize(
    ("config", "vault", "passed"),
    [
        (None, None, []),
        (Path("vault/engram.config.yaml"), None, ["--config", "vault/engram.config.yaml"]),
        (None, "work", ["--vault", "work"]),
        (Path("c.yaml"), "work", ["--config", "c.yaml", "--vault", "work"]),
    ],
)
def test_serve_command_runs_this_engram_and_passes_the_vault_through(
    config: Path | None, vault: str | None, passed: list[str]
) -> None:
    assert serve_command(config_path=config, vault_name=vault) == [
        sys.executable,
        "-m",
        "engram",
        "serve",
        *passed,
    ]


@pytest.mark.parametrize("builder", [_single, _multi], ids=["build_server", "multivault"])
async def test_a_thought_stored_after_the_scan_keeps_its_tier_and_tags(
    storage: VaultStorage, index_dir: Path, builder: Any
) -> None:
    path = _write(index_dir, [_proposal(DECISION, portability="sensitive")])
    stored = storage.capture(content=DECISION, embedding=list(_VECTOR), portability="portable")
    conn = open_connection_readonly(index_dir / "engram.db")
    try:
        async with Client(builder(storage)) as client:
            result = await apply_report(
                path,
                accept_all=True,
                sink=McpClientSink(client),
                find_duplicate=vault_duplicate_lookup(conn),
            )
    finally:
        conn.close()
    assert (result.applied, result.skipped) == (0, 1)
    assert _statuses(path)[DECISION] == ("pending", None, None)
    again = storage.get_by_id(stored.id)
    assert again is not None
    assert (again.portability, again.tags) == ("portable", [])


FINGERPRINT = "1234567890ABCDEF1234567890ABCDEF12345678"  # pii-allow: synthetic key fixture


def _routing_to(storage: VaultStorage, team: VaultStorage) -> FastMCP[Any]:
    """A server whose auto_route sends every Lesson to the team-write vault ``team``."""
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    registry.mount(name="team", storage=team, role="team-write")
    root = storage.thoughts_dir.parent
    config = EffectiveConfig(
        default_user="harvest-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=CaptureConfig(),
        brief=BriefConfig(),
        auto_route=True,
        routing_rules=[RoutingRule(prefix="Lesson", target_vault="team")],
    )
    identity = MagicMock()
    identity.primary_fingerprint.return_value = FINGERPRINT
    policy = TeamVaultPolicy(
        allowed_prefixes=None,
        accept_sensitive=True,
        required_embedding_model="stub-model",
        required_embedding_dim=_DIM,
    )
    embedder = _Embedder()
    deps = HandlerDeps(
        registry=registry,
        embedder=embedder,
        config=config,
        team_policies={"team": policy},
        team_members={"team": MembersList(members=[MemberEntry(fingerprint=FINGERPRINT)])},
        gpg_identity=identity,
    )
    return build_multivault_server(registry, embedder, deps, default_user="harvest-tester")


async def test_auto_route_does_not_move_a_harvested_proposal(
    storage: VaultStorage, index_dir: Path, tmp_path: Path
) -> None:
    team = VaultStorage(
        thoughts_dir=tmp_path / "team" / "thoughts",
        index_db_path=tmp_path / "team" / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="team",
    )
    try:
        path = _write(index_dir, [_proposal(LESSON)])
        async with Client(_routing_to(storage, team)) as client:
            # The same content captured without a vault is routed to the team vault.
            routed = await client.call_tool(
                "capture_thought",
                {"content": "[Lesson] Gaskets wear out", "metadata": {"portability": "sensitive"}},
            )
            result = await apply_report(path, accept_all=True, sink=McpClientSink(client))
        assert isinstance(routed.structured_content, dict)
        assert team.get_by_id(routed.structured_content["id"]) is not None
        assert result.applied == 1
        applied_id = _statuses(path)[LESSON][1]
        assert applied_id is not None
        assert storage.get_by_id(applied_id) is not None
        assert team.get_by_id(applied_id) is None
    finally:
        team.close()


# === the transcript a harvested thought came from is recorded as its source ===


def test_transcript_ref_names_the_session_and_message() -> None:
    assert transcript_ref(_proposal(LESSON)) == "session.jsonl#session=s-1&message=m-1"


def test_transcript_ref_leaves_out_what_the_proposal_does_not_know() -> None:
    proposal = _proposal(LESSON)
    no_message = proposal.model_copy(update={"message_id": None})
    assert transcript_ref(no_message) == "session.jsonl#session=s-1"
    bare = proposal.model_copy(update={"session_id": None, "message_id": None})
    assert transcript_ref(bare) == "session.jsonl"
