"""Tests for engram.consolidate.passes - report generation over a real tmp vault."""

from __future__ import annotations

from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from engram.consolidate.models import (
    ClusterAction,
    ConsolidationReport,
    ContradictionVerdict,
    PassState,
)
from engram.consolidate.passes import (
    MERGE_NEEDS_A_DRAFT,
    ReportSettings,
    generate_report,
    most_restrictive_portability,
)
from engram.errors import ConsolidateModelMismatch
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


def _report_for(storage: VaultStorage, **kwargs: Any) -> ConsolidationReport:
    defaults: dict[str, Any] = {
        "conn": storage.conn,
        "vault_name": "test-vault",
        "configured_model": "test-model",
        "now": _NOW,
        "settings": ReportSettings(),
    }
    defaults.update(kwargs)
    return generate_report(**defaults)


def test_most_restrictive_portability_ordering():
    assert most_restrictive_portability(["portable", "sensitive"]) == "sensitive"
    assert most_restrictive_portability(["sensitive", "block", "portable"]) == "block"
    assert most_restrictive_portability(["portable"]) == "portable"


def test_most_restrictive_portability_rejects_unknown():
    # Ranking used to treat anything unrecognised as rank 0 ("portable") and
    # hand it back as a plain str; the bad value only surfaced later, as a
    # pydantic ValidationError on the model that consumed it.
    with pytest.raises(ValueError, match="unrecognised portability"):
        most_restrictive_portability(["block", "not-a-portability"])


def test_empty_vault_produces_clean_report(storage: VaultStorage):
    report = _report_for(storage)
    assert report.clusters == []
    assert report.stale_candidates == []
    assert report.pass_near_duplicate.state is PassState.COMPLETE


def test_model_mismatch_refuses(storage: VaultStorage):
    with pytest.raises(ConsolidateModelMismatch, match="reindex"):
        _report_for(storage, configured_model="other-model")


def test_exact_duplicates_keep_newest(storage: VaultStorage):
    old = storage.capture(
        content="[Lesson] identical content",
        embedding=[1.0, 0.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=10),
    )
    new = storage.capture(
        content="[Lesson] identical content",
        embedding=[1.0, 0.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=1),
    )
    report = _report_for(storage)
    keeps = [c for c in report.clusters if c.action is ClusterAction.KEEP_NEWEST]
    assert len(keeps) == 1
    assert keeps[0].keep_thought_id == new.id
    assert keeps[0].similarity_floor == 1.0
    member_ids = {m.thought_id for m in keeps[0].members}
    assert member_ids == {old.id, new.id}


def test_near_duplicates_are_emitted_for_review(storage: VaultStorage):
    """engram writes no merged text, so a near-duplicate cluster is never a merge."""
    first = storage.capture(
        content="[Lesson] near duplicate alpha",
        embedding=[1.0, 0.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=5),
    )
    second = storage.capture(
        content="[Lesson] near duplicate beta",
        portability="sensitive",
        embedding=[1.0, 0.05, 0.0, 0.0],
        created_at=_NOW - timedelta(days=4),
    )
    report = _report_for(storage)
    assert [c.action for c in report.clusters] == [ClusterAction.MANUAL_REVIEW]
    cluster = report.clusters[0]
    assert cluster.review_reason == MERGE_NEEDS_A_DRAFT
    assert cluster.distilled_draft is None
    assert cluster.portability == "sensitive"  # most restrictive member wins
    assert {m.thought_id for m in cluster.members} == {first.id, second.id}
    assert report.pass_merge.state is PassState.COMPLETE


def test_block_member_cluster_carries_the_strictest_portability(storage: VaultStorage):
    storage.capture(
        content="[Lesson] secret near dup",
        portability="block",
        embedding=[1.0, 0.0, 0.0, 0.0],
    )
    storage.capture(
        content="[Lesson] public near dup",
        embedding=[1.0, 0.05, 0.0, 0.0],
    )
    report = _report_for(storage)
    reviews = [c for c in report.clusters if c.action is ClusterAction.MANUAL_REVIEW]
    assert len(reviews) == 1
    assert reviews[0].portability == "block"


def test_every_near_duplicate_cluster_is_manual_review(storage: VaultStorage):
    storage.capture(content="[Lesson] one of pair", embedding=[1.0, 0.0, 0.0, 0.0])
    storage.capture(content="[Lesson] two of pair", embedding=[1.0, 0.05, 0.0, 0.0])
    report = _report_for(storage)
    assert report.pass_merge.state is PassState.COMPLETE
    assert report.pass_contradiction.state is PassState.COMPLETE
    assert report.clusters
    assert all(c.action is ClusterAction.MANUAL_REVIEW for c in report.clusters)


def test_pending_embeddings_counted_and_excluded(storage: VaultStorage):
    storage.capture(content="[Lesson] pending thought")  # no embedding
    storage.capture(content="[Lesson] embedded thought", embedding=[1.0, 0.0, 0.0, 0.0])
    report = _report_for(storage)
    assert report.exclusions.pending_embeddings == 1
    assert report.clusters == []


def test_stale_and_future_dated(storage: VaultStorage):
    storage.capture(
        content="[Lesson] ancient",
        embedding=[1.0, 0.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=400),
    )
    storage.capture(
        content="[Decision] from the future",
        embedding=[0.0, 1.0, 0.0, 0.0],
        created_at=_NOW + timedelta(days=3),
    )
    report = _report_for(storage)
    assert len(report.stale_candidates) == 1
    assert report.stale_candidates[0].age_days == 400
    assert report.exclusions.future_dated == 1


def test_contradiction_pairs_are_reported_unjudged(storage: VaultStorage):
    storage.capture(content="[Lesson] X is true", embedding=[1.0, 0.0, 0.0, 0.0])
    storage.capture(content="[Lesson] X is false", embedding=[1.0, 0.45, 0.0, 0.0])
    settings = ReportSettings(near_dup_threshold=0.99, contradiction_threshold=0.5)
    report = _report_for(storage, settings=settings)
    assert len(report.contradiction_candidates) == 1
    candidate = report.contradiction_candidates[0]
    assert candidate.verdict is ContradictionVerdict.UNJUDGED
    assert "0.5" in candidate.rationale
    assert report.pass_contradiction.state is PassState.COMPLETE


def test_prefix_filter_scopes_the_run(storage: VaultStorage):
    storage.capture(content="[Lesson] in scope", embedding=[1.0, 0.0, 0.0, 0.0])
    storage.capture(content="[Decision] out of scope", embedding=[1.0, 0.0, 0.0, 0.0])
    report = _report_for(storage, settings=ReportSettings(prefix="Lesson", stale_days=1))
    pinned = {
        str(c.thought_id) for candidate in report.stale_candidates for c in [candidate.thought]
    }
    assert len(pinned) <= 1  # only Lesson-prefix thoughts considered


def test_cross_prefix_thoughts_never_cluster(storage: VaultStorage):
    storage.capture(content="[Lesson] same vector", embedding=[1.0, 0.0, 0.0, 0.0])
    storage.capture(content="[Decision] same vector", embedding=[1.0, 0.0, 0.0, 0.0])
    report = _report_for(storage)
    near_dups = [c for c in report.clusters if c.similarity_floor < 1.0 or len(c.members) > 1]
    # identical embeddings but different prefixes: no near-dup cluster forms
    # (the fingerprints differ too, so no exact-dup cluster either)
    assert near_dups == []


def test_oversized_cluster_downgrades_to_manual_review(storage: VaultStorage):
    """Clusters above max-cluster-size are never auto-merged."""
    for index in range(3):
        storage.capture(
            content=f"[Lesson] crowded topic variant {index}",
            embedding=[1.0, 0.001 * index, 0.0, 0.0],
        )
    report = _report_for(
        storage,
        settings=ReportSettings(max_cluster_size=2),
    )
    reviews = [c for c in report.clusters if c.action is ClusterAction.MANUAL_REVIEW]
    assert len(reviews) == 1
    assert "max-cluster-size" in (reviews[0].review_reason or "")


def test_block_thought_is_never_a_contradiction_candidate(storage: VaultStorage):
    secret = storage.capture(
        content="[Lesson] secret claim", portability="block", embedding=[1.0, 0.0, 0.0, 0.0]
    )
    storage.capture(content="[Lesson] open claim A", embedding=[1.0, 0.45, 0.0, 0.0])
    storage.capture(content="[Lesson] open claim B", embedding=[1.0, 0.55, 0.0, 0.0])
    settings = ReportSettings(near_dup_threshold=0.999, contradiction_threshold=0.5)
    report = _report_for(storage, settings=settings)
    named = {
        pinned.thought_id
        for candidate in report.contradiction_candidates
        for pinned in (candidate.first, candidate.second)
    }
    assert report.contradiction_candidates
    assert secret.id not in named
    assert report.exclusions.block_thoughts == 1


def test_default_settings_match_measured_dup_bands():
    settings = ReportSettings()
    assert settings.near_dup_threshold == 0.93
    assert settings.exclude_prefixes == ("Session Summary",)


def test_excluded_prefix_skips_similarity_passes(storage: VaultStorage):
    storage.capture(
        content="[Session Summary] wrapped the alpha work",
        embedding=[1.0, 0.0, 0.0, 0.0],
    )
    storage.capture(
        content="[Session Summary] wrapped the beta work",
        embedding=[1.0, 0.05, 0.0, 0.0],
    )
    storage.capture(content="[Lesson] near duplicate alpha", embedding=[0.0, 0.0, 1.0, 0.0])
    storage.capture(content="[Lesson] near duplicate beta", embedding=[0.0, 0.05, 1.0, 0.0])
    report = _report_for(storage)
    assert {c.prefix for c in report.clusters} == {"Lesson"}
    assert report.exclusions.prefix_excluded == 2
    assert report.exclude_prefixes == ["Session Summary"]


def test_excluded_prefix_exact_duplicates_still_keep_newest(storage: VaultStorage):
    old = storage.capture(
        content="[Session Summary] identical wrap",
        embedding=[1.0, 0.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=3),
    )
    new = storage.capture(
        content="[Session Summary] identical wrap",
        embedding=[1.0, 0.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=1),
    )
    report = _report_for(storage)
    keeps = [c for c in report.clusters if c.action is ClusterAction.KEEP_NEWEST]
    assert len(keeps) == 1
    assert keeps[0].keep_thought_id == new.id
    assert {m.thought_id for m in keeps[0].members} == {old.id, new.id}
    # Exact duplicates are consumed before the similarity passes, so nothing
    # was left for the exclusion to skip.
    assert report.exclusions.prefix_excluded == 0


def test_excluded_prefix_still_reaches_staleness(storage: VaultStorage):
    storage.capture(
        content="[Session Summary] ancient wrap",
        embedding=[1.0, 0.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=400),
    )
    report = _report_for(storage)
    assert report.clusters == []
    assert len(report.stale_candidates) == 1
    assert report.exclusions.prefix_excluded == 1


def test_explicit_prefix_scope_overrides_exclusion(storage: VaultStorage):
    storage.capture(
        content="[Session Summary] wrapped the alpha work",
        embedding=[1.0, 0.0, 0.0, 0.0],
    )
    storage.capture(
        content="[Session Summary] wrapped the beta work",
        embedding=[1.0, 0.05, 0.0, 0.0],
    )
    report = _report_for(storage, settings=ReportSettings(prefix="Session Summary"))
    assert {c.prefix for c in report.clusters} == {"Session Summary"}
    assert report.exclusions.prefix_excluded == 0
    assert report.exclude_prefixes == []


def test_excluded_prefix_is_never_a_contradiction_candidate(storage: VaultStorage):
    storage.capture(content="[Session Summary] claim A", embedding=[1.0, 0.0, 0.0, 0.0])
    storage.capture(content="[Session Summary] claim B", embedding=[1.0, 0.75, 0.0, 0.0])
    report = _report_for(storage)
    assert report.contradiction_candidates == []
