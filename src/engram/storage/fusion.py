"""Rank fusion for hybrid search: Reciprocal Rank Fusion, a recency decay and link expansion.

Pure functions over ranked thought ids and query text; no I/O. :meth:`VaultStorage.search`
runs the vector and keyword searches, passes each one's ranked ids here, and turns the fused
ids back into results. :func:`resolve_search_mode` decides what an ``auto`` search runs.
:func:`merge_link_neighbours` adds the thoughts one link away from the fused results.

Reciprocal Rank Fusion scores a thought ``sum(weight / (k_rrf + rank))`` over the legs that
returned it, with ``rank`` counted from 1 and each leg's weight 1.0 unless given. It reads only
positions, so a cosine similarity and a BM25 score never have to be put on one scale, and a
thought both legs found outranks one that only a single leg found at the same position.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Final

from engram.models.mcp import ResolvedSearchMode, SearchMode

#: The rank offset in Reciprocal Rank Fusion. 60 is the value the method was published with
#: (SIGIR 2009); it damps the gap between the first few ranks.
RRF_K: Final[int] = 60

#: Weight of the keyword ranking when hybrid search fuses it with the vector ranking (the
#: vector ranking counts 1.0): equal weights. A sweep chose 0.35 while hybrid served every
#: query; ``auto`` now sends hybrid only queries that carry an identifier-shaped token, where
#: an exact match is the strongest signal. Below 61/90, at k=10 a thought only the keyword
#: ranking finds (outside the vector ranking's 30 candidates) could never reach the top 10.
#: The sweep and the reasons are in docs/RETRIEVAL_EVAL.md; editing this constant reproduces
#: any point of it.
HYBRID_KEYWORD_WEIGHT: Final[float] = 1.0

#: Bonus added to a thought's fused score for the best position any leg gave it: index 0 is
#: rank 1, index 1 rank 2, and so on; ranks past the tuple earn nothing. A thought takes the
#: largest bonus it earns across legs. RRF alone lets a thought both legs found at middling
#: ranks overtake one a single leg ranked first; the bonus keeps a clear first place near the
#: top. Chosen by a rule fixed before the grid was read; the grid is in docs/RETRIEVAL_EVAL.md.
HYBRID_TOP_RANK_BONUS: Final[tuple[float, ...]] = (0.02, 0.01, 0.01)

_SECONDS_PER_DAY: Final[float] = 86400.0

#: The name ``matched_by`` gives a result that link expansion added.
LINK_LEG: Final[str] = "link"

#: ``(thought id, score, legs that returned it)``, best first.
FusedRow = tuple[str, float, list[str]]

#: Quoting and sentence punctuation stripped from both ends of a token before its shape is read.
_WRAPPING_PUNCTUATION = "\"'`()[]{}<>,;!?"
#: A dot, slash or colon between two letters or digits: ``engram.lock``, ``src/engram``, ``a:b``.
_INNER_SEPARATOR = re.compile(r"[A-Za-z0-9][./:][A-Za-z0-9]")


def _best_first(rows: list[FusedRow]) -> list[FusedRow]:
    """Order by score descending, equal scores by id."""
    return sorted(rows, key=lambda row: (-row[1], row[0]))


def rrf_fuse(
    legs: Mapping[str, Sequence[str]],
    *,
    k_rrf: int = RRF_K,
    weights: Mapping[str, float] | None = None,
    top_rank_bonus: Sequence[float] = (),
) -> list[FusedRow]:
    """Fuse ranked id lists with Reciprocal Rank Fusion.

    Args:
        legs: Each leg's name mapped to its ids, best first.
        k_rrf: The rank offset; :data:`RRF_K` by default.
        weights: Optional per-leg weights; a leg left out counts 1.0. A leg contributes
            ``weight / (k_rrf + rank)`` for each id it returned.
        top_rank_bonus: Bonus per rank, rank 1 first; an id adds the largest bonus any leg
            earned it. Empty by default, which is plain RRF.

    Returns:
        ``(id, score, sorted names of the legs that returned it)`` for every id in any leg,
        best score first, equal scores ordered by id.

    Raises:
        ValueError: if a weight is not positive or a bonus is negative.
    """
    if any(not bonus >= 0 for bonus in top_rank_bonus):
        msg = f"top_rank_bonus entries must be zero or more, got {tuple(top_rank_bonus)!r}"
        raise ValueError(msg)
    leg_weights = dict(weights or {})
    for leg_name, weight in leg_weights.items():
        if not weight > 0:
            msg = f"weight for leg {leg_name!r} must be positive, got {weight!r}"
            raise ValueError(msg)
    scores: dict[str, float] = {}
    sources: dict[str, set[str]] = {}
    for leg_name, ranked_ids in legs.items():
        weight = leg_weights.get(leg_name, 1.0)
        for rank, thought_id in enumerate(ranked_ids, start=1):
            scores[thought_id] = scores.get(thought_id, 0.0) + weight / (k_rrf + rank)
            sources.setdefault(thought_id, set()).add(leg_name)
    bonus_by_id: dict[str, float] = {}
    for ranked_ids in legs.values():
        for thought_id, bonus in zip(ranked_ids, top_rank_bonus, strict=False):
            bonus_by_id[thought_id] = max(bonus_by_id.get(thought_id, 0.0), bonus)
    for thought_id, bonus in bonus_by_id.items():
        scores[thought_id] += bonus
    return _best_first(
        [(thought_id, score, sorted(sources[thought_id])) for thought_id, score in scores.items()]
    )


def apply_recency(
    fused: Sequence[FusedRow],
    *,
    updated_at: Mapping[str, datetime],
    now: datetime,
    half_life_days: float,
) -> list[FusedRow]:
    """Decay each score by the age of its thought and re-sort.

    A score is multiplied by ``0.5 ** (age_days / half_life_days)``, so a thought last
    updated one half-life ago keeps half its score. A timestamp after ``now`` (clock skew
    between machines) counts as age 0 and is never boosted.

    Args:
        fused: Rows from :func:`rrf_fuse`.
        updated_at: Last-update time of every id in ``fused``; a missing id raises
            ``KeyError``.
        now: The reference time; compare like with like (both aware or both naive).
        half_life_days: Days for a score to halve; must be positive.

    Raises:
        ValueError: if ``half_life_days`` is not positive.
    """
    if not half_life_days > 0:
        msg = f"half_life_days must be positive, got {half_life_days!r}"
        raise ValueError(msg)
    decayed: list[FusedRow] = []
    for thought_id, score, legs in fused:
        age_days = max(0.0, (now - updated_at[thought_id]).total_seconds() / _SECONDS_PER_DAY)
        decayed.append((thought_id, score * 0.5 ** (age_days / half_life_days), legs))
    return _best_first(decayed)


def merge_link_neighbours(
    top: Sequence[FusedRow],
    neighbours: Sequence[tuple[str, str]],
    *,
    k: int,
    ranked_below: Sequence[FusedRow] = (),
) -> list[FusedRow]:
    """Add the linked neighbours of ``top`` and cut the list back to ``k``.

    ``neighbours`` are ``(seed id, neighbour id)`` pairs, best first: the seed is a row of
    ``top`` and the neighbour is one link away from it. Up to ``k // 2`` neighbours that are
    not in ``top`` are added, each once, scored at half its seed's score and matched by
    :data:`LINK_LEG`. ``ranked_below`` are the fused rows that did not make ``top``: a
    neighbour among them keeps the larger of its own score and half its seed's, and its own
    legs with :data:`LINK_LEG` added. The combined rows are re-sorted (score descending, then
    id) and cut to ``k``, so a neighbour appears only when its score beats the weakest row
    kept, and it never outranks its seed.
    """
    budget = k // 2
    present = {thought_id for thought_id, _, _ in top}
    score_by_id = {thought_id: score for thought_id, score, _ in top}
    fused_below = {thought_id: (score, legs) for thought_id, score, legs in ranked_below}
    added: list[FusedRow] = []
    for seed_id, neighbour_id in neighbours:
        if len(added) >= budget:
            break
        if neighbour_id in present or seed_id not in score_by_id:
            continue
        present.add(neighbour_id)
        own_score, own_legs = fused_below.get(neighbour_id, (0.0, []))
        score = max(own_score, score_by_id[seed_id] / 2)
        added.append((neighbour_id, score, [*own_legs, LINK_LEG]))
    if not added:
        return list(top)[:k]
    return _best_first([*top, *added])[:k]


def identifier_shaped(token: str) -> bool:
    """Whether a whitespace token looks like an identifier rather than a word of prose.

    Surrounding quotes, brackets and sentence punctuation are stripped first. What is left
    must be at least two characters with a letter or digit in it, and then counts when it
    is a command-line flag (a ``-`` run followed by a letter: ``--no-verify``, ``-k``), has
    a digit or an underscore (``v2``, ``0.7.0``, ``SQLITE_BUSY``), a dot, slash or colon
    between two letters or digits (``engram.lock``, ``src/engram``), or a capital after its
    first character (``FastEmbed``, ``ADR``, and so any capitalised acronym). ``Hello``,
    ``read-only`` and ``what?`` do not.
    """
    core = token.strip(_WRAPPING_PUNCTUATION)
    if len(core) < 2 or not any(ch.isalnum() for ch in core):
        return False
    if core.startswith("-") and core.lstrip("-")[:1].isalpha():
        return True
    if any(ch.isdigit() for ch in core) or "_" in core:
        return True
    if _INNER_SEPARATOR.search(core):
        return True
    return any(ch.isupper() for ch in core[1:])


def resolve_search_mode(mode: SearchMode, query_text: str | None) -> ResolvedSearchMode:
    """The mode a search actually runs: ``auto`` becomes ``hybrid`` or ``semantic``.

    An ``auto`` search runs ``hybrid`` when any whitespace token of ``query_text`` is
    :func:`identifier_shaped`, so an exact token gets the keyword ranking's help, and
    ``semantic`` otherwise (including empty or missing text), where measured natural-language
    queries rank better by meaning alone. Every other mode is returned unchanged.
    """
    if mode == "auto":
        if query_text is not None and any(identifier_shaped(token) for token in query_text.split()):
            return "hybrid"
        return "semantic"
    return mode


def resolve_search_request(
    mode: SearchMode, query_text: str | None, recency_half_life_days: float | None
) -> tuple[ResolvedSearchMode, float | None]:
    """The mode a search runs and the recency half-life it keeps.

    ``auto`` resolves as :func:`resolve_search_mode` says. Recency decays fused scores, so
    it is kept only when the search runs ``hybrid``; an ``auto`` request that resolves to
    ``semantic`` drops it.

    Raises:
        ValueError: ``recency_half_life_days`` with an explicit ``semantic`` or ``keyword``
            mode, which has no fused score for it to decay.
    """
    if recency_half_life_days is not None and mode not in ("auto", "hybrid"):
        msg = f"recency_half_life_days applies to mode 'hybrid' or 'auto' only, not {mode!r}"
        raise ValueError(msg)
    run_mode = resolve_search_mode(mode, query_text)
    return run_mode, (recency_half_life_days if run_mode == "hybrid" else None)


def resolve_expand_links(
    mode: SearchMode, run_mode: ResolvedSearchMode, expand_links: bool
) -> bool:
    """Whether a search adds linked neighbours: only when it runs ``hybrid``.

    Mirrors the recency rule of :func:`resolve_search_request`: ``expand_links`` is accepted
    with ``hybrid`` and ``auto``, and an ``auto`` request that ran ``semantic`` drops it.

    Raises:
        ValueError: ``expand_links`` with an explicit ``semantic`` or ``keyword`` mode, which
            has no fused ranking for the neighbours to join.
    """
    if expand_links and mode not in ("auto", "hybrid"):
        msg = f"expand_links applies to mode 'hybrid' or 'auto' only, not {mode!r}"
        raise ValueError(msg)
    return expand_links and run_mode == "hybrid"


__all__ = [
    "HYBRID_KEYWORD_WEIGHT",
    "LINK_LEG",
    "RRF_K",
    "FusedRow",
    "apply_recency",
    "identifier_shaped",
    "merge_link_neighbours",
    "resolve_expand_links",
    "resolve_search_mode",
    "resolve_search_request",
    "rrf_fuse",
]
