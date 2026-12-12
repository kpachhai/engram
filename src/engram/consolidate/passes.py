"""Detection passes: orchestrate clustering, staleness, and contradiction scans.

The passes read ids, fingerprints, timestamps and embeddings from the
index; none of them reads a thought's body.

engram calls no model. The passes find candidates and write them down; a
person, or the client assistant reading the report, judges them. Near-dup
clusters that are not byte-identical are therefore always manual-review, and
contradiction-band pairs are reported unjudged.

Provenance (sources, ``recheck_after``, Decision ``status``) lives in frontmatter, not
the index. The caller reads it and hands it in as a mapping; without one the passes
behave as they did before provenance existed.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from engram.consolidate.clustering import (
    Cluster,
    cosine_matrix,
    degenerate_cluster_indexes,
    ensure_clusterable_size,
    greedy_partition,
)
from engram.consolidate.models import (
    ClusterAction,
    ClusterProposal,
    ConsolidationReport,
    ContradictionCandidate,
    ContradictionVerdict,
    ExclusionCounts,
    PassState,
    PassStatus,
    PinnedThought,
    RecheckCandidate,
    RecheckReason,
    StaleCandidate,
)
from engram.consolidate.pairs import contradiction_band_pairs
from engram.consolidate.staleness import effective_age, is_future_dated
from engram.models.frontmatter import PORTABILITY_STRICTNESS, Portability, strictest_portability
from engram.models.provenance import STATUS_PREFIX, Provenance
from engram.storage.sqlite import SETTING_EMBEDDING_MODEL_NAME, get_setting
from engram.storage.sqlite_queries import fetch_all_embeddings, list_all_thought_rows

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Mapping
    from datetime import datetime


@dataclass(frozen=True)
class ReportSettings:
    """Tunable thresholds for one consolidation run."""

    near_dup_threshold: float = 0.93
    contradiction_threshold: float = 0.75
    stale_days: int = 180
    max_cluster_size: int = 12
    contradiction_pair_cap: int = 64
    prefix: str | None = None
    #: Prefixes the similarity passes skip (near-dup clustering and
    #: contradiction candidates); exact-duplicate and staleness passes still
    #: cover them. Log-like prefixes cluster on shared structure, not shared
    #: meaning, so merging them destroys history. Ignored when ``prefix``
    #: scopes the run explicitly.
    exclude_prefixes: tuple[str, ...] = ("Session Summary",)


def _parse_portability(value: object) -> Portability:
    """Narrow an untrusted sqlite value to the ``Portability`` literal.

    The column is free-form text at the storage boundary. Pydantic already
    rejects a bad value, but only later, when the model is constructed, and
    ranking treated anything unrecognised as rank 0 (``portable``). Validating
    on read names the offending value and the permitted set at the point the
    row enters, and lets the call sites drop ``type: ignore[arg-type]``.
    """
    text = str(value)
    if text not in PORTABILITY_STRICTNESS:
        raise ValueError(
            f"unrecognised portability {text!r}; expected one of {sorted(PORTABILITY_STRICTNESS)}"
        )
    return text


def most_restrictive_portability(values: list[str]) -> Portability:
    """Block > sensitive > portable; a merged thought inherits the strictest."""
    return strictest_portability(_parse_portability(v) for v in values)


def cluster_id_for(fingerprints: list[str]) -> str:
    """Deterministic cluster id from member fingerprints (stable across runs)."""
    digest = hashlib.sha256("|".join(sorted(fingerprints)).encode("utf-8")).hexdigest()
    return f"c-{digest[:12]}"


def _row_dt(row: dict[str, Any], key: str) -> datetime:
    from datetime import datetime as _dt

    value = row[key]
    if isinstance(value, _dt):
        return value
    return _dt.fromisoformat(str(value))


def _row_dt_optional(row: dict[str, Any], key: str) -> datetime | None:
    if row.get(key) is None:
        return None
    return _row_dt(row, key)


def _pin(row: dict[str, Any]) -> PinnedThought:
    return PinnedThought(
        thought_id=UUID(str(row["id"])),
        fingerprint=str(row["fingerprint"]),
        portability=_parse_portability(row["portability"]),
    )


def generate_report(
    *,
    conn: sqlite3.Connection,
    vault_name: str,
    configured_model: str | None,
    now: datetime,
    settings: ReportSettings,
    provenance: Mapping[str, Provenance] | None = None,
) -> ConsolidationReport:
    """Run all four detection passes and assemble the report.

    ``provenance`` maps thought id to what its frontmatter records. It moves the
    staleness anchor to a later ``checked_at``, fills the recheck-due list, and marks
    contradiction pairs that are two active Decisions.

    Raises:
        ConsolidateModelMismatch: index was embedded under a different model.
        ConsolidateVaultTooLarge: beyond the supported clustering size.
    """
    recorded_model = get_setting(conn, SETTING_EMBEDDING_MODEL_NAME)
    if (
        recorded_model is not None
        and configured_model is not None
        and (recorded_model != configured_model)
    ):
        from engram.errors import ConsolidateModelMismatch

        msg = (
            f"index embedded under {recorded_model!r} but configured model is "
            f"{configured_model!r}; run `engram reindex --full` first"
        )
        raise ConsolidateModelMismatch(msg)

    rows = list_all_thought_rows(conn, prefix=settings.prefix)
    provenance = provenance or {}
    by_id: dict[str, dict[str, Any]] = {str(row["id"]): row for row in rows}

    exclusions = ExclusionCounts(
        pending_embeddings=sum(1 for r in rows if r["embedding_status"] == "pending"),
        failed_embeddings=sum(1 for r in rows if r["embedding_status"] == "failed"),
    )

    # Pass 1a: exact duplicates by fingerprint (no embeddings needed).
    clusters: list[ClusterProposal] = []
    consumed: set[str] = set()
    by_fingerprint: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_fingerprint.setdefault(str(row["fingerprint"]), []).append(row)
    for fingerprint, group in sorted(by_fingerprint.items()):
        if len(group) < 2:
            continue
        newest = max(group, key=lambda r: (_row_dt(r, "created_at"), str(r["id"])))
        clusters.append(
            ClusterProposal(
                cluster_id=cluster_id_for([fingerprint] * len(group)),
                action=ClusterAction.KEEP_NEWEST,
                prefix=str(group[0]["prefix"]),
                members=[_pin(r) for r in group],
                similarity_floor=1.0,
                portability=most_restrictive_portability([str(r["portability"]) for r in group]),
                keep_thought_id=UUID(str(newest["id"])),
            )
        )
        consumed.update(str(r["id"]) for r in group)

    # Pass 1b: near-duplicate clustering over ok-embedding, unconsumed rows.
    embeddings = fetch_all_embeddings(conn)
    eligible = [
        row for row in rows if str(row["id"]) in embeddings and str(row["id"]) not in consumed
    ]
    ensure_clusterable_size(len(eligible))
    excluded_prefixes = set(settings.exclude_prefixes) if settings.prefix is None else set()
    prefix_excluded = 0
    raw_clusters: list[tuple[Cluster, bool]] = []  # (cluster, degenerate)
    by_prefix: dict[str, list[dict[str, Any]]] = {}
    for row in eligible:
        row_prefix = str(row["prefix"])
        if row_prefix in excluded_prefixes:
            prefix_excluded += 1
            continue
        by_prefix.setdefault(row_prefix, []).append(row)
    matrices: dict[str, Any] = {}
    prefix_ids: dict[str, list[str]] = {}
    for prefix, group in sorted(by_prefix.items()):
        if len(group) < 2:
            continue
        ids = [str(r["id"]) for r in group]
        matrix = cosine_matrix([embeddings[i] for i in ids])
        matrices[prefix] = matrix
        prefix_ids[prefix] = ids
        found = greedy_partition(ids, matrix, threshold=settings.near_dup_threshold)
        degenerate = set(degenerate_cluster_indexes(found, vault_size=len(rows)))
        raw_clusters.extend((cluster, idx in degenerate) for idx, cluster in enumerate(found))

    # Pass 4: proposals for the near-dup clusters (always manual-review).
    merge_status, cluster_proposals = _build_merge_proposals(
        raw_clusters,
        by_id=by_id,
        settings=settings,
    )
    clusters.extend(cluster_proposals)

    # Pass 2: age-only staleness (report-only).
    stale_candidates: list[StaleCandidate] = []
    future_dated = 0
    for row in rows:
        created = _row_dt(row, "created_at")
        if is_future_dated(created, now=now):
            future_dated += 1
            continue
        age, anchor = effective_age(
            created_at=created,
            updated_at=_row_dt(row, "updated_at"),
            now=now,
            last_checked=_last_checked(provenance.get(str(row["id"]))),
        )
        if age >= settings.stale_days:
            stale_candidates.append(StaleCandidate(thought=_pin(row), age_days=age, anchor=anchor))
    exclusions = exclusions.model_copy(
        update={"future_dated": future_dated, "prefix_excluded": prefix_excluded}
    )

    # Pass 2b: rechecks the thoughts' own provenance asks for (report-only).
    recheck_candidates = _recheck_candidates(rows, provenance=provenance, now=now)

    # Pass 3: contradiction candidates (unjudged, report-only).
    contradiction_status, contradiction_candidates, blocked_count = _contradiction_candidates(
        by_prefix=by_prefix,
        matrices=matrices,
        prefix_ids=prefix_ids,
        by_id=by_id,
        settings=settings,
        active_decisions=_active_decisions(rows, provenance),
    )
    exclusions = exclusions.model_copy(update={"block_thoughts": blocked_count})

    return ConsolidationReport(
        vault_name=vault_name,
        generated_at=now,
        snapshot_at=now,
        embedding_model=recorded_model or configured_model or "unknown",
        near_dup_threshold=settings.near_dup_threshold,
        contradiction_threshold=settings.contradiction_threshold,
        stale_days=settings.stale_days,
        max_cluster_size=settings.max_cluster_size,
        exclude_prefixes=sorted(excluded_prefixes),
        pass_near_duplicate=PassStatus(
            state=PassState.COMPLETE, done=len(clusters), total=len(clusters)
        ),
        pass_stale=PassStatus(
            state=PassState.COMPLETE, done=len(stale_candidates), total=len(stale_candidates)
        ),
        pass_contradiction=contradiction_status,
        pass_merge=merge_status,
        exclusions=exclusions,
        clusters=clusters,
        stale_candidates=stale_candidates,
        contradiction_candidates=contradiction_candidates,
        recheck_candidates=recheck_candidates,
    )


def _last_checked(provenance: Provenance | None) -> datetime | None:
    return provenance.last_checked() if provenance is not None else None


def _active_decisions(rows: list[dict[str, Any]], provenance: Mapping[str, Provenance]) -> set[str]:
    """Ids of Decision thoughts whose frontmatter says ``status: active``."""
    active: set[str] = set()
    for row in rows:
        if str(row["prefix"]) != STATUS_PREFIX:
            continue
        record = provenance.get(str(row["id"]))
        if record is not None and record.status == "active":
            active.add(str(row["id"]))
    return active


def _recheck_candidates(
    rows: list[dict[str, Any]],
    *,
    provenance: Mapping[str, Provenance],
    now: datetime,
) -> list[RecheckCandidate]:
    """Thoughts due for another look: ``recheck_after`` has arrived, or a Decision says revisit.

    Ordered oldest due date first; revisit Decisions without a date come after them.
    """
    today = now.date()
    dated: list[RecheckCandidate] = []
    undated: list[RecheckCandidate] = []
    for row in rows:
        record = provenance.get(str(row["id"]))
        if record is None:
            continue
        if record.recheck_after is not None and record.recheck_after <= today:
            dated.append(
                RecheckCandidate(
                    thought=_pin(row),
                    reason=RecheckReason.DATE,
                    recheck_after=record.recheck_after,
                    recheck_when=record.recheck_when,
                )
            )
        elif str(row["prefix"]) == STATUS_PREFIX and record.status == "revisit":
            undated.append(
                RecheckCandidate(
                    thought=_pin(row),
                    reason=RecheckReason.REVISIT,
                    recheck_after=record.recheck_after,
                    recheck_when=record.recheck_when,
                )
            )
    dated.sort(key=lambda c: (c.recheck_after or today, str(c.thought.thought_id)))
    return dated + undated


MERGE_NEEDS_A_DRAFT = (
    "near-duplicate cluster; merging needs a written draft, and engram writes none - "
    "review the members and supersede or delete by hand"
)


def _build_merge_proposals(
    raw_clusters: list[tuple[Cluster, bool]],
    *,
    by_id: dict[str, dict[str, Any]],
    settings: ReportSettings,
) -> tuple[PassStatus, list[ClusterProposal]]:
    """Convert raw similarity clusters into manual-review proposals.

    A merge needs a distilled draft, and engram writes none. The reason
    names the most specific cause, so an oversized or degenerate cluster
    still says why it deserves a second look before anything else.
    """
    proposals: list[ClusterProposal] = []
    for cluster, degenerate in raw_clusters:
        member_rows = [by_id[i] for i in cluster.member_ids]
        fingerprints = [str(r["fingerprint"]) for r in member_rows]
        portability = most_restrictive_portability([str(r["portability"]) for r in member_rows])
        if degenerate:
            review_reason = (
                "cluster spans more than a quarter of the vault; "
                "the threshold is likely mis-set for this corpus"
            )
        elif len(cluster.member_ids) > settings.max_cluster_size:
            review_reason = (
                f"cluster has {len(cluster.member_ids)} members "
                f"(max-cluster-size {settings.max_cluster_size}); review manually"
            )
        else:
            review_reason = MERGE_NEEDS_A_DRAFT
        proposals.append(
            ClusterProposal(
                cluster_id=cluster_id_for(fingerprints),
                action=ClusterAction.MANUAL_REVIEW,
                prefix=str(member_rows[0]["prefix"]),
                members=[_pin(r) for r in member_rows],
                similarity_floor=max(0.0, cluster.similarity_floor),
                portability=portability,
                review_reason=review_reason,
            )
        )
    status = PassStatus(
        state=PassState.COMPLETE,
        reason=("clusters emitted as manual-review; engram writes no merge draft")
        if raw_clusters
        else None,
        done=len(proposals),
        total=len(raw_clusters),
    )
    return status, proposals


def _contradiction_candidates(
    *,
    by_prefix: dict[str, list[dict[str, Any]]],
    matrices: dict[str, Any],
    prefix_ids: dict[str, list[str]],
    by_id: dict[str, dict[str, Any]],
    settings: ReportSettings,
    active_decisions: set[str] | None = None,
) -> tuple[PassStatus, list[ContradictionCandidate], int]:
    """List contradiction-band pairs for a reader to judge.

    A pair in the band is related but not a duplicate: the two may agree,
    refine each other, or disagree. engram cannot tell which without reading
    them for meaning, so each is reported ``unjudged``. ``portability=block``
    thoughts stay out of the list, as they did when a model judged it.

    A pair of two active Decisions is two live answers to one question, so it is
    marked and sorted ahead of the rest, where the pair cap cannot cut it.
    """
    active_decisions = active_decisions or set()
    blocked = {
        str(row["id"])
        for rows in by_prefix.values()
        for row in rows
        if row["portability"] == "block"
    }
    all_pairs: list[tuple[str, str, float]] = []
    for prefix, matrix in matrices.items():
        ids = prefix_ids[prefix]
        keep_indexes = [k for k, tid in enumerate(ids) if tid not in blocked]
        if len(keep_indexes) < 2:
            continue
        kept_ids = [ids[k] for k in keep_indexes]
        sub_matrix = matrix[keep_indexes][:, keep_indexes]
        all_pairs.extend(
            contradiction_band_pairs(
                kept_ids,
                sub_matrix,
                low=settings.contradiction_threshold,
                high=settings.near_dup_threshold,
            )
        )
    all_pairs.sort(
        key=lambda p: (not (p[0] in active_decisions and p[1] in active_decisions), -p[2])
    )
    total_candidates = len(all_pairs)
    all_pairs = all_pairs[: settings.contradiction_pair_cap]

    candidates = [
        _contradiction(
            first_id,
            second_id,
            similarity,
            by_id=by_id,
            settings=settings,
            both_active=first_id in active_decisions and second_id in active_decisions,
        )
        for first_id, second_id, similarity in all_pairs
    ]
    capped = total_candidates > settings.contradiction_pair_cap
    status = PassStatus(
        state=PassState.COMPLETE,
        reason=(
            f"candidate set capped at {settings.contradiction_pair_cap} of {total_candidates}"
            if capped
            else None
        ),
        done=len(candidates),
        total=len(candidates),
    )
    return status, candidates, len(blocked)


def _contradiction(
    first_id: str,
    second_id: str,
    similarity: float,
    *,
    by_id: dict[str, dict[str, Any]],
    settings: ReportSettings,
    both_active: bool,
) -> ContradictionCandidate:
    rationale = (
        f"similarity {similarity:.3f} sits between the contradiction "
        f"({settings.contradiction_threshold}) and near-duplicate "
        f"({settings.near_dup_threshold}) thresholds; not judged"
    )
    if both_active:
        rationale += "; both are active Decisions, so at most one should stay active"
    return ContradictionCandidate(
        first=_pin(by_id[first_id]),
        second=_pin(by_id[second_id]),
        similarity=similarity,
        verdict=ContradictionVerdict.UNJUDGED,
        rationale=rationale,
        both_active_decisions=both_active,
    )
