"""Deterministic extractors: proposals from marked paragraphs and from capture calls.

A proposal is a candidate thought nobody has accepted yet. Its ``content`` is exactly the
text ``engram harvest apply`` sends to ``capture_thought`` - prefix marker included, secrets
already redacted - and its ``proposal_id`` is the first 16 hex characters of that text's
fingerprint, so a scan and a capture hash the same bytes.

Transcript text is unclassified user data, so a marked paragraph is never proposed as more
portable than ``sensitive``. A capture call keeps the tier its original call chose, because
that choice was made explicitly at the time.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from engram.config.models import HarvestConfig
from engram.harvest.redact import redact
from engram.harvest.transcripts import CaptureCall, ParsedTranscript, Turn
from engram.models.frontmatter import (
    CANONICAL_PREFIXES,
    PORTABILITY_STRICTNESS,
    Portability,
    default_portability_for_prefix,
    strictest_portability,
)
from engram.storage.facade import parse_prefix_from_content
from engram.utils.fingerprint import compute_fingerprint

#: ``client`` names a proposal an MCP client made with a quote ``engram harvest propose``
#: checked.
ProposalKind = Literal["marked", "capture-call", "client"]
ProposalStatus = Literal["pending", "applied", "rejected", "failed"]

#: Hex characters of the content fingerprint that make a proposal id.
PROPOSAL_ID_CHARS: Final[int] = 16

#: Appended to a marked paragraph cut at ``max_chars``.
TRIM_MARKER: Final[str] = " [...]"

#: A bracketed word at the very start of a paragraph.
MARKER = re.compile(r"\[([^\[\]\n]+)\]")
#: A line that opens a fenced code block, and one that can close it. As in CommonMark, a
#: fence line has at most 3 spaces of indent; a deeper one is code, not a fence.
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_FENCE_CLOSE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*$")
#: Each canonical prefix, keyed by its casefolded spelling.
CANONICAL_BY_FOLD: Final[dict[str, str]] = {
    prefix.casefold(): prefix for prefix in CANONICAL_PREFIXES
}
#: Each portability tier by name, to turn a free string into a tier or None.
TIERS: Final[dict[str, Portability]] = {tier: tier for tier in PORTABILITY_STRICTNESS}
_EARLIEST: Final[datetime] = datetime.min.replace(tzinfo=UTC)


class Proposal(BaseModel):
    """A candidate thought found in a transcript, waiting for review."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: str
    prefix: str
    content: str
    portability: Portability
    kind: ProposalKind
    session_id: str | None
    message_id: str | None
    timestamp: datetime | None
    #: The transcript's file name only, never its full path.
    transcript: str
    #: Kinds of secret replaced in ``content``, in first-seen order.
    redactions: list[str] = Field(default_factory=list)
    #: Id of the stored thought with the same fingerprint, when the scan found one.
    duplicate_of: str | None = None
    status: ProposalStatus = "pending"
    applied_id: str | None = None
    error: str | None = None
    #: The transcript passage a ``client`` proposal rests on, redacted, whitespace collapsed.
    quote: str | None = None
    #: Whether ``quote`` was found in the transcript; ``None`` for kinds that carry no quote.
    grounded: bool | None = None


def proposal_id_for(content: str) -> str:
    """The id of a proposal whose content is ``content``."""
    return compute_fingerprint(content)[:PROPOSAL_ID_CHARS]


def harvest_portability(prefix: str) -> Portability:
    """The tier of harvested text: the prefix default, and never looser than ``sensitive``."""
    default = TIERS.get(default_portability_for_prefix(prefix), "sensitive")
    return strictest_portability([default, "sensitive"])


def _closes(line: str, fence: str) -> bool:
    """Whether ``line`` closes the fence opened by the run ``fence``."""
    match = _FENCE_CLOSE.match(line)
    if match is None:
        return False
    run = match.group(1)
    return run[0] == fence[0] and len(run) >= len(fence)


def _opening_fence(line: str) -> str | None:
    """The run that opens a fence on ``line``, or None when the line opens none.

    A backtick run followed later on the line by another backtick is inline code, as in
    CommonMark (```` ```x``` ````); a tilde fence may hold backticks.
    """
    match = _FENCE_OPEN.match(line)
    if match is None:
        return None
    run = match.group(1)
    if run[0] == "`" and "`" in line[match.end() :]:
        return None
    return run


def _paragraphs(text: str) -> Iterator[str]:
    """The blank-line separated paragraphs of ``text``, fenced code left out.

    Lines inside a fenced code block are dropped, so a ``[Prefix]`` example quoted in code
    is never proposed. A fence line, opening or closing, also ends the paragraph before it.
    A fence closes on a line of the same character, at least as long as the opening run;
    one that never closes runs to the end of the text, as in CommonMark.
    """
    lines: list[str] = []
    fence: str | None = None
    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if fence is not None:
            if _closes(line, fence):
                fence = None
            continue
        fence = _opening_fence(line)
        if line.strip() and fence is None:
            lines.append(line)
        elif lines:
            yield "\n".join(lines)
            lines = []
    if lines:
        yield "\n".join(lines)


def _marked(paragraph: str) -> tuple[str, str] | None:
    """The canonical prefix and content of a marked paragraph; None when it is not one."""
    stripped = paragraph.strip()
    match = MARKER.match(stripped)
    if match is None:
        return None
    prefix = CANONICAL_BY_FOLD.get(match.group(1).strip().casefold())
    if prefix is None:
        return None
    return prefix, f"[{prefix}]{stripped[match.end() :]}"


def trimmed(content: str, max_chars: int) -> str:
    """``content`` cut to ``max_chars``, ending with ``TRIM_MARKER`` when it was cut."""
    if len(content) <= max_chars:
        return content
    return content[: max_chars - len(TRIM_MARKER)].rstrip() + TRIM_MARKER


def extract_marked(
    turns: Sequence[Turn], *, config: HarvestConfig, transcript: str = ""
) -> list[Proposal]:
    """Proposals from paragraphs that open with a canonical ``[Prefix]`` marker.

    A paragraph ends at a blank line. The marker matches case-insensitively and is written
    in its canonical case. Secrets are redacted before the length bounds apply, so a trim
    can never keep part of one: a paragraph shorter than ``min_chars`` is dropped, one
    longer than ``max_chars`` is cut and ends with ``[...]``. Sidechain turns are skipped
    unless ``include_sidechains`` is set.

    Args:
        turns: The transcript's turns.
        config: The harvest settings.
        transcript: The transcript's file name, recorded on each proposal.
    """
    proposals: list[Proposal] = []
    for turn in turns:
        if turn.is_sidechain and not config.include_sidechains:
            continue
        for paragraph in _paragraphs(turn.text):
            marked = _marked(paragraph)
            if marked is None:
                continue
            prefix, content = marked
            redacted, kinds = redact(content)
            if len(redacted) < config.min_chars:
                continue
            final = trimmed(redacted, config.max_chars)
            proposals.append(
                Proposal(
                    proposal_id=proposal_id_for(final),
                    prefix=prefix,
                    content=final,
                    portability=harvest_portability(prefix),
                    kind="marked",
                    session_id=turn.session_id,
                    message_id=turn.message_id,
                    timestamp=turn.timestamp,
                    transcript=transcript,
                    redactions=kinds,
                )
            )
    return proposals


def _call_prefix(call: CaptureCall, content: str) -> str:
    """The prefix ``capture_thought`` resolves: the call's own, else the content's marker."""
    explicit = call.metadata.get("prefix")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return parse_prefix_from_content(content)


def extract_capture_calls(
    calls: Sequence[CaptureCall], *, config: HarvestConfig, transcript: str = ""
) -> list[Proposal]:
    """Proposals from ``capture_thought`` calls the agent already made in the session.

    The content is proposed as the call sent it, redacted and otherwise verbatim: the
    agent chose that text, so ``min_chars`` and ``max_chars`` do not apply. The tier is
    the call's ``metadata.portability`` when it names one, else the strict harvest default.

    Args:
        calls: The transcript's capture calls.
        config: The harvest settings; accepted so every extractor takes the same inputs.
        transcript: The transcript's file name, recorded on each proposal.
    """
    del config  # no harvest setting changes what a capture call proposes
    proposals: list[Proposal] = []
    for call in calls:
        if not call.content.strip():
            continue
        content, kinds = redact(call.content)
        prefix = _call_prefix(call, content)
        chosen = call.metadata.get("portability")
        tier = TIERS.get(chosen) if isinstance(chosen, str) else None
        proposals.append(
            Proposal(
                proposal_id=proposal_id_for(content),
                prefix=prefix,
                content=content,
                portability=tier if tier is not None else harvest_portability(prefix),
                kind="capture-call",
                session_id=call.session_id,
                message_id=call.message_id,
                timestamp=call.timestamp,
                transcript=transcript,
                redactions=kinds,
            )
        )
    return proposals


def unique(proposals: Iterable[Proposal]) -> list[Proposal]:
    """``proposals`` with each id once, the first occurrence kept."""
    seen: set[str] = set()
    kept: list[Proposal] = []
    for proposal in proposals:
        if proposal.proposal_id not in seen:
            seen.add(proposal.proposal_id)
            kept.append(proposal)
    return kept


def propose(parsed: ParsedTranscript, *, config: HarvestConfig) -> list[Proposal]:
    """Every deterministic proposal in one transcript, each content once, oldest first.

    When a capture call and a marked paragraph hold the same text, the capture call's
    proposal is kept, since it carries the tier the agent chose.
    """
    name = parsed.path.name
    found = unique(
        [
            *extract_capture_calls(parsed.capture_calls, config=config, transcript=name),
            *extract_marked(parsed.turns, config=config, transcript=name),
        ]
    )
    return sorted(found, key=lambda proposal: proposal.timestamp or _EARLIEST)


__all__ = [
    "CANONICAL_BY_FOLD",
    "MARKER",
    "PROPOSAL_ID_CHARS",
    "TIERS",
    "TRIM_MARKER",
    "Proposal",
    "ProposalKind",
    "ProposalStatus",
    "extract_capture_calls",
    "extract_marked",
    "harvest_portability",
    "proposal_id_for",
    "propose",
    "trimmed",
    "unique",
]
