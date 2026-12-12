"""Stand in for a merge draft that someone other than engram wrote.

engram's report never proposes a merge itself: every near-duplicate cluster is
emitted as manual review, because writing the merged text is a judgement engram
leaves to the person or their client. ``apply`` still honours a ``merge``
proposal that carries a draft (an edited report, or one written by an earlier
engram), so these tests attach one to exercise that path.
"""

from __future__ import annotations

from collections.abc import Callable

from engram.consolidate.models import ClusterAction, ClusterProposal, ConsolidationReport
from engram.consolidate.passes import MERGE_NEEDS_A_DRAFT

Loader = Callable[[str], str]
Drafter = Callable[[list[tuple[str, str]], str], str]


def with_merge_drafts(
    report: ConsolidationReport, load: Loader, draft: Drafter
) -> ConsolidationReport:
    """Turn every draft-less near-duplicate cluster into a ``merge`` with a draft."""
    clusters: list[ClusterProposal] = []
    for cluster in report.clusters:
        if cluster.review_reason != MERGE_NEEDS_A_DRAFT:
            clusters.append(cluster)
            continue
        members = [(str(m.thought_id), load(str(m.thought_id))) for m in cluster.members]
        clusters.append(
            cluster.model_copy(
                update={
                    "action": ClusterAction.MERGE,
                    "distilled_draft": draft(members, cluster.prefix),
                    "review_reason": None,
                }
            )
        )
    return report.model_copy(update={"clusters": clusters})
