"""Assemble the memory brief a session starts from.

The brief is a bounded markdown block in four sections, in this order: Core (the newest
thoughts of the standing prefixes), Open loops (action items and parked work nothing
resolves), Recent (what changed lately) and Relevant (what matches the caller's query).
With ``open_max_age_days`` set, Open loops created before that day collapse into one line
that counts them and names the ``list_thoughts`` call that lists them.
It reads through a :class:`BriefSource`, does no I/O of its own and never reads the clock:
the caller passes ``now``. Ties already break by id in every list and search path, so an
unchanged vault gives byte-identical text, which keeps the top of a session cache-stable.

Portability: the default brief holds ``portable`` thoughts only; ``include_sensitive`` adds
``sensitive`` ones; ``block`` thoughts never appear; a ``withheld`` tier is left out whatever
the other flags say. A thought with no text after its prefix marker, as when the markdown
file under its index row is gone, is left out.

Provenance: a line ends with what the reader should know before acting on it, after the
date: ``recheck due`` once the thought's ``recheck_after`` date has arrived, ``revisit`` or
``superseded`` for a Decision with that status, and ``unsourced`` for a thought of a
``mark_unsourced_prefixes`` prefix that records no source. A thought with none shows as
before.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Protocol

from engram.config.models import BriefConfig
from engram.models.frontmatter import Portability
from engram.models.mcp import Filter, SearchMode, SortOption
from engram.models.provenance import STATUS_PREFIX
from engram.models.thought import Thought, ThoughtWithSimilarity, is_withheld
from engram.utils.tokens import estimate_tokens

_TRIM_MARKER = " [...]"
_PREFIX_MARKER = re.compile(r"^\s*\[[^\]]*\]\s*")


class BriefSource(Protocol):
    """What the assembler needs from a vault: ordered listing and ranked search."""

    def list_thoughts(
        self,
        *,
        filter_: Filter | None,
        limit: int,
        offset: int,
        sort: SortOption,
    ) -> tuple[list[Thought], int]:
        """Return one page of thoughts in ``sort`` order and the total match count."""
        ...

    def search(
        self,
        *,
        query_embedding: Sequence[float] | None,
        k: int,
        filter_: Filter | None,
        query_text: str | None,
        mode: SearchMode,
    ) -> tuple[list[ThoughtWithSimilarity], int]:
        """Return the ``k`` best matches for the query and the candidate count."""
        ...


@dataclass(frozen=True)
class BriefSection:
    """One rendered section: its heading text and the ids of the thoughts it shows."""

    title: str
    thought_ids: list[str]


@dataclass(frozen=True)
class Brief:
    """The assembled brief.

    ``text`` is the markdown, ``included_ids`` every id shown, and ``omitted`` the number of
    candidate thoughts the character budget left out.
    """

    text: str
    sections: list[BriefSection]
    included_ids: list[str]
    omitted: int


def brief_payload(brief: Brief) -> dict[str, Any]:
    """The brief in the fields ``get_context`` returns: text, included_ids, omitted, sections.

    The MCP tool and ``engram brief --format json`` both build their output from this, so the
    two surfaces carry the same fields in the same shapes.
    """
    return {
        "text": brief.text,
        "included_ids": list(brief.included_ids),
        "omitted": brief.omitted,
        "sections": [
            {"title": section.title, "ids": list(section.thought_ids)} for section in brief.sections
        ],
    }


def build_brief(
    source: BriefSource,
    *,
    config: BriefConfig,
    query: str | None,
    now: datetime,
    include_sensitive: bool = False,
    withheld: Collection[str] = (),
    query_embedding: Sequence[float] | None = None,
    max_chars: int | None = None,
    pending_proposals: int | None = None,
) -> Brief:
    """Assemble the brief; ``max_chars`` overrides ``config.max_chars``.

    ``len(text) <= max_chars`` holds for every budget of 500 or more (the floor
    :class:`BriefConfig` enforces); a smaller direct argument still renders the header and
    the first item, trimmed, so ``text`` may then exceed it.

    ``pending_proposals`` is the caller's count of harvest proposals waiting for review.
    Above 0 it adds a second header line, which counts toward the budget; 0 or None leaves
    the text as it would be without it.

    ``withheld`` names tiers no thought of which is eligible, as ``mcp.withhold_bodies_for``
    does for ``get_context``. With every eligible tier withheld the brief holds no thought,
    and the source is not read.
    """
    allowed: list[Portability] = ["portable", "sensitive"] if include_sensitive else ["portable"]
    tiers = [tier for tier in allowed if not is_withheld(tier, withheld)]
    candidates, trailers = (
        _gather(source, config, query, now, tiers, query_embedding) if tiers else ([], {})
    )
    budget = config.max_chars if max_chars is None else max_chars
    return _render(candidates, trailers, now, config, budget, pending_proposals or 0)


def provenance_marks(
    thought: Thought, *, now: datetime, unsourced_prefixes: Collection[str]
) -> list[str]:
    """What a brief line flags about the thought's provenance, as of ``now``; may be empty."""
    marks: list[str] = []
    if thought.recheck_after is not None and thought.recheck_after <= now.date():
        marks.append("recheck due")
    if thought.prefix == STATUS_PREFIX and thought.status in {"revisit", "superseded"}:
        marks.append(thought.status)
    if thought.prefix in unsourced_prefixes and not thought.sources:
        marks.append("unsourced")
    return marks


def _gather(
    source: BriefSource,
    config: BriefConfig,
    query: str | None,
    now: datetime,
    tiers: list[Portability],
    query_embedding: Sequence[float] | None,
) -> tuple[list[tuple[str, list[Thought]]], dict[str, str]]:
    """The candidate sections, and the trailer line closing a section, keyed by its title."""
    seen: set[str] = set()

    def fresh(thoughts: Sequence[Thought]) -> list[Thought]:
        kept: list[Thought] = []
        for thought in thoughts:
            key = str(thought.id)
            if thought.portability not in tiers or key in seen or not _body_text(thought):
                continue
            seen.add(key)
            kept.append(thought)
        return kept

    sections: list[tuple[str, list[Thought]]] = []
    core: list[Thought] = []
    if config.core_per_prefix > 0:
        for prefix in config.core_prefixes:
            rows, _ = source.list_thoughts(
                filter_=Filter(prefix=prefix, portability=tiers),
                limit=config.core_per_prefix,
                offset=0,
                sort="updated_at_desc",
            )
            core.extend(rows)
    sections.append(("Core", fresh(core)))
    loops, older_line = _open_loops(source, config, now, tiers)
    sections.append(("Open loops", fresh(loops)))
    trailers = {"Open loops": older_line} if older_line is not None else {}

    cutoff = now - timedelta(days=config.recent_days)
    recent: list[Thought] = []
    if config.recent_max > 0:
        rows, _ = source.list_thoughts(
            filter_=Filter(prefix=config.recent_prefixes, portability=tiers),
            limit=config.recent_max,
            offset=0,
            sort="updated_at_desc",
        )
        recent = [row for row in rows if row.updated_at >= cutoff]
    sections.append(("Recent", fresh(recent)))

    if query is not None and query.strip() and config.relevant_max > 0:
        found, _ = source.search(
            query_embedding=query_embedding,
            k=config.relevant_max + len(seen),
            filter_=Filter(portability=tiers),
            query_text=query,
            mode="auto" if query_embedding is not None else "keyword",
        )
        sections.append(("Relevant", fresh(found)[: config.relevant_max]))
    kept = [(title, items) for title, items in sections if items or title in trailers]
    return kept, trailers


def _open_loops(
    source: BriefSource, config: BriefConfig, now: datetime, tiers: list[Portability]
) -> tuple[list[Thought], str | None]:
    """The open loops to list, and the line counting older ones (None when there are none).

    With ``open_max_age_days`` set, the list holds loops created at or after midnight of the
    day that many days ago, and one count covers those created before it.
    """
    if config.open_max <= 0:
        return [], None
    age = config.open_max_age_days
    cutoff = (
        None
        if age is None
        else datetime.combine((now - timedelta(days=age)).date(), time.min, tzinfo=now.tzinfo)
    )
    # Both Filter date bounds are strict; one microsecond back makes this "at or after".
    after = None if cutoff is None else cutoff - timedelta(microseconds=1)
    rows, _ = source.list_thoughts(
        filter_=Filter(
            prefix=config.open_prefixes, unresolved=True, portability=tiers, created_after=after
        ),
        limit=config.open_max,
        offset=0,
        sort="updated_at_desc",
    )
    if cutoff is None:
        return rows, None
    _, older = source.list_thoughts(
        filter_=Filter(
            prefix=config.open_prefixes, unresolved=True, portability=tiers, created_before=cutoff
        ),
        limit=0,
        offset=0,
        sort="updated_at_desc",
    )
    if older <= 0:
        return rows, None
    day = cutoff.date().isoformat()
    noun = "loop" if older == 1 else "loops"
    line = (
        f"- {older} older open {noun} ({', '.join(config.open_prefixes)}) "
        f"created before {day}: list_thoughts with filter "
        f"prefix={json.dumps(config.open_prefixes)}, unresolved=true, "
        f"portability={json.dumps(tiers)}, created_before={day}"
    )
    return rows, line


def _body_text(thought: Thought) -> str:
    """The thought's text after its ``[Prefix]`` marker, whitespace collapsed.

    Empty when the markdown file under an index row is gone: the markdown is the source of
    truth, so such a thought takes no place in the brief.
    """
    return " ".join(_PREFIX_MARKER.sub("", thought.content, count=1).split())


def _line(thought: Thought, text_limit: int, marks: Sequence[str] = ()) -> str:
    text = _body_text(thought)
    if len(text) > text_limit:
        text = text[: max(text_limit - len(_TRIM_MARKER), 0)].rstrip() + _TRIM_MARKER
    stamp = ", ".join([thought.updated_at.date().isoformat(), *marks])
    # The whole id: fetch takes nothing shorter, and leading digits repeat within a minute.
    return f"- [{thought.prefix}] {text} (id {thought.id}, {stamp})"


def _header(count: int, tokens: int, now: datetime, pending: int) -> str:
    noun = "thought" if count == 1 else "thoughts"
    header = (
        f"Memory brief from engram: {count} {noun}, about {tokens} tokens, "
        f"as of {now.date().isoformat()}. Full text: fetch(id) or search_thoughts."
    )
    if pending > 0:
        header += f"\nPending harvest proposals: {pending} (review with: engram harvest list)"
    return header


def _render(
    candidates: list[tuple[str, list[Thought]]],
    trailers: dict[str, str],
    now: datetime,
    config: BriefConfig,
    budget: int,
    pending: int,
) -> Brief:
    total = sum(len(items) for _, items in candidates)
    marks = {
        str(t.id): provenance_marks(t, now=now, unsourced_prefixes=config.mark_unsourced_prefixes)
        for _, items in candidates
        for t in items
    }
    full_lines = [
        _line(t, config.per_item_chars, marks[str(t.id)]) for _, items in candidates for t in items
    ]
    # Counts and token figure can only shrink below these, so the header never outgrows them.
    header_bound = _header(total, estimate_tokens("\n".join(full_lines)), now, pending)
    remaining = budget - len(header_bound)

    chosen: list[tuple[str, list[tuple[Thought, str]], str | None]] = []
    placed = 0
    stopped = False
    for title, items in candidates:
        taken: list[tuple[Thought, str]] = []
        for thought in items:
            if stopped:
                break
            thought_marks = marks[str(thought.id)]
            line = _line(thought, config.per_item_chars, thought_marks)
            cost = len(line) + 1 + (0 if taken else len(f"\n## {title}\n"))
            if cost > remaining:
                if placed:
                    stopped = True
                    break
                overhead = len(_line(thought, 0, thought_marks)) - len(_TRIM_MARKER)
                limit = max(remaining - len(f"\n## {title}\n") - 1 - overhead, len(_TRIM_MARKER))
                line = _line(thought, min(limit, config.per_item_chars), thought_marks)
                cost = len(line) + 1 + len(f"\n## {title}\n")
            remaining -= cost
            placed += 1
            taken.append((thought, line))
        # A trailer is not a thought: it is placed whole or not at all, and never trimmed.
        trailer = trailers.get(title)
        if trailer is not None and not stopped:
            cost = len(trailer) + 1 + (0 if taken else len(f"\n## {title}\n"))
            if cost <= remaining:
                remaining -= cost
            else:
                trailer = None
        else:
            trailer = None
        if taken or trailer is not None:
            chosen.append((title, taken, trailer))

    item_lines = [line for _, taken, _ in chosen for _, line in taken]
    tokens = estimate_tokens("\n".join(item_lines)) if item_lines else 0
    lines = [_header(placed, tokens, now, pending)]
    for title, taken, trailer in chosen:
        lines.extend(["", f"## {title}", *(line for _, line in taken)])
        if trailer is not None:
            lines.append(trailer)
    return Brief(
        text="\n".join(lines),
        sections=[
            BriefSection(title=title, thought_ids=[str(t.id) for t, _ in taken])
            for title, taken, _ in chosen
        ],
        included_ids=[str(t.id) for _, taken, _ in chosen for t, _ in taken],
        omitted=total - placed,
    )
