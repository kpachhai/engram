"""The consolidation report reads provenance: checked_at, recheck dates, Decision status."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from engram.cli.consolidate import vault_provenance
from engram.consolidate.models import (
    ConsolidationReport,
    RecheckReason,
    StaleAnchor,
)
from engram.consolidate.passes import ReportSettings, generate_report
from engram.consolidate.staleness import effective_age
from engram.models.provenance import RecordedSource
from engram.storage.facade import VaultStorage

_DIM = 4
_NOW = datetime(2026, 6, 9, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def storage(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    vault = tmp_path / "vault"
    store = VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        embedding_model_name="test-model",
        vault_name="test-vault",
    )
    yield store
    store.close()


def _report(storage: VaultStorage, **settings: Any) -> ConsolidationReport:
    return generate_report(
        conn=storage.conn,
        vault_name="test-vault",
        configured_model="test-model",
        now=_NOW,
        settings=ReportSettings(**settings),
        provenance=vault_provenance(storage.conn, storage.thoughts_dir),
    )


def _source(checked: datetime) -> RecordedSource:
    return RecordedSource(ref="https://example.org/spec", kind="url", checked_at=checked)


def test_a_later_checked_at_moves_the_staleness_anchor():
    age, anchor = effective_age(
        created_at=_NOW - timedelta(days=400),
        updated_at=_NOW - timedelta(days=400),
        now=_NOW,
        last_checked=_NOW - timedelta(days=3),
    )
    assert (age, anchor) == (3, StaleAnchor.CHECKED)


def test_an_earlier_checked_at_does_not_age_a_thought():
    age, anchor = effective_age(
        created_at=_NOW - timedelta(days=10),
        updated_at=_NOW - timedelta(days=10),
        now=_NOW,
        last_checked=_NOW - timedelta(days=90),
    )
    assert (age, anchor) == (10, StaleAnchor.CREATED)


def test_naive_checked_at_is_refused():
    with pytest.raises(ValueError, match="last_checked"):
        effective_age(
            created_at=_NOW,
            updated_at=_NOW,
            now=_NOW,
            last_checked=datetime(2026, 6, 1),
        )


def test_verified_old_thought_is_not_stale(storage: VaultStorage):
    checked = storage.capture(
        content="[Lesson] old but checked",
        embedding=[1.0, 0.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=400),
    )
    unchecked = storage.capture(
        content="[Lesson] old and unchecked",
        embedding=[0.0, 1.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=400),
    )
    storage.record_provenance(checked.id, sources=[_source(_NOW - timedelta(days=5))])
    report = _report(storage)
    assert [c.thought.thought_id for c in report.stale_candidates] == [unchecked.id]


def test_recheck_due_lists_arrived_dates_and_revisit_decisions(storage: VaultStorage):
    due = storage.capture(content="[Lesson] due now", embedding=[1.0, 0.0, 0.0, 0.0])
    later = storage.capture(content="[Lesson] due later", embedding=[0.0, 1.0, 0.0, 0.0])
    older = storage.capture(content="[Lesson] long overdue", embedding=[0.0, 0.0, 1.0, 0.0])
    revisit = storage.capture(content="[Decision] use plan B", embedding=[0.0, 0.0, 0.0, 1.0])
    storage.record_provenance(due.id, recheck_after=date(2026, 6, 9), recheck_when="on release")
    storage.record_provenance(later.id, recheck_after=date(2026, 7, 1))
    storage.record_provenance(older.id, recheck_after=date(2026, 1, 1))
    storage.record_provenance(revisit.id, status="revisit")
    report = _report(storage)
    listed = [(c.thought.thought_id, c.reason) for c in report.recheck_candidates]
    assert listed == [
        (older.id, RecheckReason.DATE),
        (due.id, RecheckReason.DATE),
        (revisit.id, RecheckReason.REVISIT),
    ]
    assert report.recheck_candidates[1].recheck_when == "on release"


def test_two_active_decisions_are_marked_and_sorted_first(storage: VaultStorage):
    plain_a = storage.capture(content="[Decision] cache in redis", embedding=[0, 1.0, 0, 0])
    plain_b = storage.capture(content="[Decision] cache in memcached", embedding=[0, 1.0, 0.3, 0])
    live_a = storage.capture(content="[Decision] deploy on fridays", embedding=[1.0, 0, 0, 0])
    live_b = storage.capture(content="[Decision] never deploy fridays", embedding=[1.0, 0, 0, 0.6])
    storage.record_provenance(live_a.id, status="active")
    storage.record_provenance(live_b.id, status="active")
    storage.record_provenance(plain_a.id, status="active")
    storage.record_provenance(plain_b.id, status="superseded")
    report = _report(storage, near_dup_threshold=0.99, contradiction_threshold=0.5)
    pairs = report.contradiction_candidates
    assert len(pairs) == 2
    assert pairs[0].both_active_decisions is True
    assert {pairs[0].first.thought_id, pairs[0].second.thought_id} == {live_a.id, live_b.id}
    assert "active Decisions" in pairs[0].rationale
    assert pairs[1].both_active_decisions is False
    # The marked pair ranks first even though the other pair is more similar.
    assert pairs[0].similarity < pairs[1].similarity


def test_active_pair_survives_the_pair_cap(storage: VaultStorage):
    storage.capture(content="[Decision] cache in redis", embedding=[0, 1.0, 0, 0])
    storage.capture(content="[Decision] cache in memcached", embedding=[0, 1.0, 0.3, 0])
    live_a = storage.capture(content="[Decision] deploy on fridays", embedding=[1.0, 0, 0, 0])
    live_b = storage.capture(content="[Decision] never deploy fridays", embedding=[1.0, 0, 0, 0.6])
    storage.record_provenance(live_a.id, status="active")
    storage.record_provenance(live_b.id, status="active")
    report = _report(
        storage, near_dup_threshold=0.99, contradiction_threshold=0.5, contradiction_pair_cap=1
    )
    assert [c.both_active_decisions for c in report.contradiction_candidates] == [True]


def test_without_provenance_the_report_is_unchanged(storage: VaultStorage):
    thought = storage.capture(
        content="[Lesson] old",
        embedding=[1.0, 0.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=400),
    )
    storage.record_provenance(thought.id, sources=[_source(_NOW)], recheck_after=date(2026, 1, 1))
    report = generate_report(
        conn=storage.conn,
        vault_name="test-vault",
        configured_model="test-model",
        now=_NOW,
        settings=ReportSettings(),
    )
    assert [c.anchor for c in report.stale_candidates] == [StaleAnchor.CREATED]
    assert report.recheck_candidates == []


def test_vault_provenance_skips_thoughts_that_record_none(storage: VaultStorage):
    bare = storage.capture(content="[Lesson] nothing recorded")
    sourced = storage.capture(content="[Lesson] has a source")
    storage.record_provenance(sourced.id, sources=[_source(_NOW)])
    found = vault_provenance(storage.conn, storage.thoughts_dir)
    assert set(found) == {str(sourced.id)}
    assert str(bare.id) not in found


def test_vault_provenance_tolerates_a_missing_file(storage: VaultStorage):
    thought = storage.capture(content="[Lesson] will vanish")
    storage.record_provenance(thought.id, sources=[_source(_NOW)])
    assert thought.file_path is not None
    thought.file_path.unlink()
    assert vault_provenance(storage.conn, storage.thoughts_dir) == {}


def test_old_report_without_new_fields_still_loads():
    written_before = {
        "vault_name": "v",
        "generated_at": _NOW.isoformat(),
        "snapshot_at": _NOW.isoformat(),
        "embedding_model": "m",
        "near_dup_threshold": 0.9,
        "contradiction_threshold": 0.7,
        "stale_days": 180,
        "max_cluster_size": 12,
        "pass_near_duplicate": {"state": "complete"},
        "pass_stale": {"state": "complete"},
        "pass_contradiction": {"state": "complete"},
        "pass_merge": {"state": "complete"},
        "exclusions": {},
        "clusters": [],
        "stale_candidates": [],
        "contradiction_candidates": [],
    }
    report = ConsolidationReport.model_validate(written_before)
    assert report.recheck_candidates == []
