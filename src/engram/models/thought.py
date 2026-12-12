"""Runtime Thought objects exposed via MCP and used by the storage layer.

A :class:`Thought` is the union of frontmatter fields plus the markdown body
content and the vault-relative file path. :class:`ThoughtWithSimilarity` adds
a cosine similarity score for search results, plus the ranking score and the
search legs that found the result.

Both models include the optional ``vault`` and ``legacy_id`` fields. Single-
vault deployments default ``vault="default"``; ``legacy_id`` holds the id a thought
had in the system it was imported from (``engram import-memory-graph``), and is
unset otherwise.

:func:`withhold_bodies` is the one rule by which an MCP response leaves out the text of
the portability tiers ``mcp.withhold_bodies_for`` withholds; :func:`is_withheld` is its test
for a single tier, used where a response shows a preview rather than a thought, and
:func:`withheld_tiers` is the one place a listed tier is widened to the tiers it withholds.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import date, datetime
from pathlib import Path
from typing import TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from engram.models.frontmatter import PORTABILITY_STRICTNESS, Portability
from engram.models.provenance import Freshness, RecordedSource


class Thought(BaseModel):
    """A captured thought: frontmatter + body content + vault-relative path."""

    model_config = ConfigDict(
        extra="ignore",
        validate_assignment=True,
    )

    id: UUID
    schema_version: int = 1
    prefix: str
    portability: Portability
    source: str
    created_at: datetime
    updated_at: datetime
    fingerprint: str
    tags: list[str] = Field(default_factory=list)
    vault: str = "default"
    legacy_id: str | None = None
    #: GPG primary-key fingerprint (40 hex; canonical form) of the capturing
    #: user when the thought lands in a team-write vault. None for
    #: personal-vault captures.
    captured_by: str | None = None
    content: str
    file_path: Path
    #: Provenance read from the frontmatter (:mod:`engram.models.provenance`). The markdown
    #: writer never derives these from the model: a rewrite keeps what the file holds.
    sources: list[RecordedSource] | None = None
    recheck_after: date | None = None
    recheck_when: str | None = None
    status: str | None = None
    #: The names the frontmatter's ``entities`` records (:mod:`engram.models.entities`), read
    #: from the file like provenance; ``None`` on a thought built outside a read of its file.
    entities: list[str] | None = None
    #: ``sourced``, ``unsourced`` or ``recheck_due`` as of the read; ``None`` on a thought
    #: built outside a read of its file.
    freshness: Freshness | None = None


class ThoughtWithSimilarity(Thought):
    """A search-result thought: a :class:`Thought` plus a cosine similarity score (0..1).

    ``similarity`` is the cosine similarity to the query in every search mode (0 when a
    keyword search had no query vector). ``score`` is the value the result list is ranked
    by: the similarity in ``semantic`` mode, the BM25 score in ``keyword`` mode, and the
    fused rank score (after any recency decay) in ``hybrid`` mode. ``matched_by`` names the
    search legs that returned the thought (``"keyword"``, ``"semantic"``), plus ``"link"``
    when ``expand_links`` added it as a thought linked to a higher-ranked result. Both are
    ``None`` on results built outside a search.
    """

    similarity: float = Field(ge=0.0, le=1.0)
    score: float | None = None
    matched_by: list[str] | None = None


ThoughtT = TypeVar("ThoughtT", bound=Thought)

#: What a withheld thought's ``content`` reads, its tier filled in.
WITHHELD_CONTENT = "[withheld: portability={tier}]"


#: Each tier's rank, loosest first: portable < sensitive < block.
_STRICTNESS: dict[str, int] = {str(tier): rank for tier, rank in PORTABILITY_STRICTNESS.items()}


def withheld_tiers(tiers: Collection[str]) -> frozenset[str]:
    """The tiers whose text is withheld when ``tiers`` are listed: each one and every stricter.

    Tiers stack, portable < sensitive < block, so ``["sensitive"]`` withholds ``sensitive``
    and ``block`` and ``["portable"]`` withholds all three. A duplicate changes nothing, and
    an empty list withholds nothing. An unknown tier raises ``ValueError``.
    """
    if not tiers:
        return frozenset()
    unknown = sorted(set(tiers) - set(_STRICTNESS))
    if unknown:
        msg = f"unknown portability tier(s) {unknown}; choose from {sorted(_STRICTNESS)}"
        raise ValueError(msg)
    loosest = min(_STRICTNESS[tier] for tier in tiers)
    return frozenset(tier for tier, rank in _STRICTNESS.items() if rank >= loosest)


def is_withheld(portability: str, tiers: Collection[str]) -> bool:
    """True when listing ``tiers`` withholds the text of a thought of ``portability``."""
    return portability in withheld_tiers(tiers)


def withhold_bodies(thoughts: Sequence[ThoughtT], tiers: Collection[str]) -> list[ThoughtT]:
    """``thoughts`` in order, each one of a withheld tier replaced by a copy without its text.

    The copy's ``content`` is ``[withheld: portability=<tier>]`` and its ``file_path`` is the
    directory the file is in, since a thought's file name carries a slug of its first 30
    characters (:func:`engram.utils.file_naming.derive_slug`). Each source keeps its
    reference but loses its ``quote``, which is text from the evidence the thought rests on,
    and its ``entities`` are dropped, since the names of what it is about say what it says.
    Its id and every other field are kept. A thought of a tier ``tiers`` does not withhold is
    returned as it is, not copied.
    """
    return [
        thought.model_copy(
            update={
                "content": WITHHELD_CONTENT.format(tier=thought.portability),
                "file_path": thought.file_path.parent,
                "sources": _without_quotes(thought.sources),
                "entities": None,
            }
        )
        if is_withheld(thought.portability, tiers)
        else thought
        for thought in thoughts
    ]


def _without_quotes(sources: list[RecordedSource] | None) -> list[RecordedSource] | None:
    if sources is None:
        return None
    return [source.model_copy(update={"quote": None}) for source in sources]


def withheld_ids(thoughts: Sequence[Thought], tiers: Collection[str]) -> list[str]:
    """The ids, as strings and in order, of the ``thoughts`` whose tier is withheld."""
    return [str(thought.id) for thought in thoughts if is_withheld(thought.portability, tiers)]


__all__ = [
    "WITHHELD_CONTENT",
    "Thought",
    "ThoughtT",
    "ThoughtWithSimilarity",
    "is_withheld",
    "withheld_ids",
    "withheld_tiers",
    "withhold_bodies",
]
