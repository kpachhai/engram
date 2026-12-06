"""Grounded proposals: memories a client proposes, each tied to a verbatim quote.

engram calls no model, so it cannot read a transcript for meaning. An MCP client can, and
``engram harvest propose`` lets it hand engram what it found: each item is the thought to
capture and the passage of the transcript it rests on. engram checks the passage is
really there - word for word, with runs of whitespace treated as one space - in one turn
of the transcript (the turn the item names, when it names one). An item whose quote is
not found is dropped and its reason reported, unless the caller keeps it for review,
marked ungrounded.

A grounded item becomes an ordinary review-report proposal of kind ``client`` carrying
its quote, so nothing reaches the vault until ``engram harvest apply`` accepts it, and
the quote is recorded on the captured thought's transcript source. The content is
transcript-derived, so its tier is never looser than ``sensitive``; an item may ask for a
stricter one.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from engram.config.models import HarvestConfig
from engram.errors import HarvestError
from engram.harvest.extract import (
    Proposal,
    harvest_portability,
    proposal_id_for,
    trimmed,
)
from engram.harvest.redact import redact
from engram.harvest.report import HarvestReport, new_report_id, write_report
from engram.harvest.scan import DuplicateLookup, mark_duplicates
from engram.harvest.state import ScanState, scan_lock
from engram.harvest.transcripts import ParsedTranscript, Turn, parse_transcript
from engram.models.frontmatter import Portability, strictest_portability
from engram.models.provenance import MAX_QUOTE_CHARS
from engram.storage.facade import parse_prefix_from_content

#: Shortest quote, after whitespace is collapsed, that can ground an item. A shorter one
#: matches too easily to show the item came from the passage.
MIN_QUOTE_CHARS: Final[int] = 20
#: Most items one proposals file may hold; a larger file is refused before any is read.
MAX_CLIENT_ITEMS: Final[int] = 500
#: Longest content an item may carry before redaction and trimming.
MAX_CLIENT_CONTENT_CHARS: Final[int] = 20_000


class ClientProposal(BaseModel):
    """One memory a client proposes, with the transcript passage it rests on."""

    model_config = ConfigDict(extra="forbid")

    #: The thought to capture, ``[Prefix]`` marker included when it has one.
    content: str = Field(min_length=1, max_length=MAX_CLIENT_CONTENT_CHARS)
    #: The passage of the transcript the content rests on, copied verbatim.
    quote: str = Field(min_length=1, max_length=MAX_QUOTE_CHARS)
    #: The id of the message that holds the quote; any turn may hold it when absent.
    message_id: str | None = Field(default=None, min_length=1, max_length=256)
    #: A stricter tier than the harvest default; a looser one is ignored.
    portability: Portability | None = None


class ClientProposalFile(BaseModel):
    """The file ``engram harvest propose --from`` reads."""

    model_config = ConfigDict(extra="forbid")

    proposals: list[ClientProposal] = Field(max_length=MAX_CLIENT_ITEMS)


@dataclass(frozen=True)
class Dropped:
    """An item left out of the report, by its position in the file, and why."""

    index: int
    reason: str


@dataclass(frozen=True)
class Grounded:
    """What grounding one file's items against one transcript produced."""

    proposals: list[Proposal]
    #: Items left out of ``proposals``.
    dropped: list[Dropped]
    #: Items kept in ``proposals`` as ungrounded, because their quote was not found.
    flagged: list[Dropped] = field(default_factory=list)


@dataclass(frozen=True)
class ProposeOutcome:
    """What one ``engram harvest propose`` run read and wrote."""

    report: HarvestReport | None
    report_path: Path | None
    #: Items in the file.
    items: int
    dropped: list[Dropped] = field(default_factory=list)
    #: Items kept for review as ungrounded, with why their quote was not found.
    flagged: list[Dropped] = field(default_factory=list)
    #: Items an earlier scan or propose run already wrote to a report.
    already_proposed: int = 0
    #: Items left out because ``max_proposals_per_scan`` was reached.
    over_cap: int = 0
    #: Proposals the duplicate check did not reach before its time limit.
    duplicates_unchecked: int = 0
    duplicates_checked: bool = False


def load_client_proposals(path: Path) -> list[ClientProposal]:
    """The items of the proposals file at ``path``.

    Raises:
        HarvestError: when the file cannot be read or does not match the format.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        msg = f"could not read {path}: {exc.strerror or exc}"
        raise HarvestError(msg) from exc
    try:
        return ClientProposalFile.model_validate_json(raw).proposals
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'file'}: {error['msg']}"
            for error in exc.errors()[:3]
        )
        extra = exc.error_count() - 3
        if extra > 0:
            problems += f"; and {extra} more"
        msg = f"{path} is not a proposals file ({problems})"
        raise HarvestError(msg) from exc


def collapsed(text: str) -> str:
    """``text`` with every run of whitespace made one space, and the ends stripped."""
    return " ".join(text.split())


def _holds(turn: Turn, quote: str, redacted_quote: str) -> bool:
    """Whether ``turn`` holds the quote, compared raw or both redacted."""
    if quote in collapsed(turn.text):
        return True
    return redacted_quote in collapsed(redact(turn.text)[0])


def find_quote(
    quote: str, turns: Sequence[Turn], *, message_id: str | None
) -> tuple[Turn | None, str | None]:
    """The first turn holding ``quote``, or None and why none does.

    Whitespace runs count as one space on both sides. A quote copied from the transcript
    as it stands, or from a redacted copy of it, is found.
    """
    wanted = collapsed(quote)
    if len(wanted) < MIN_QUOTE_CHARS:
        return None, f"quote is shorter than {MIN_QUOTE_CHARS} characters"
    candidates = [t for t in turns if message_id is None or t.message_id == message_id]
    if message_id is not None and not candidates:
        return None, f"message {message_id} is not in the transcript"
    redacted_quote = collapsed(redact(wanted)[0])
    for turn in candidates:
        if _holds(turn, wanted, redacted_quote):
            return turn, None
    where = f"message {message_id}" if message_id is not None else "the transcript"
    return None, f"quote not found in {where}"


def ground(
    parsed: ParsedTranscript,
    items: Sequence[ClientProposal],
    *,
    config: HarvestConfig,
    keep_ungrounded: bool = False,
) -> Grounded:
    """Each item checked against ``parsed``: grounded proposals, and the items left out.

    The content is redacted, held to ``min_chars`` and cut at ``max_chars`` as a marked
    paragraph is. An item whose quote is not found is left out with its reason; with
    ``keep_ungrounded`` it is kept, ``grounded=False``, and listed in ``flagged`` with the
    reason instead. Sidechain turns count only when
    ``include_sidechains`` is set. Items whose content comes out the same are kept once.
    """
    turns = [t for t in parsed.turns if config.include_sidechains or not t.is_sidechain]
    proposals: list[Proposal] = []
    dropped: list[Dropped] = []
    flagged: list[Dropped] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        content, kinds = redact(item.content.strip())
        if not content:
            dropped.append(Dropped(index, "content is empty"))
            continue
        if len(content) < config.min_chars:
            dropped.append(Dropped(index, f"content is shorter than {config.min_chars} characters"))
            continue
        content = trimmed(content, config.max_chars)
        proposal_id = proposal_id_for(content)
        if proposal_id in seen:
            dropped.append(Dropped(index, "same content as an earlier item"))
            continue
        turn, why = find_quote(item.quote, turns, message_id=item.message_id)
        if turn is None:
            reason = Dropped(index, why or "quote not found")
            if not keep_ungrounded:
                dropped.append(reason)
                continue
            flagged.append(reason)
        seen.add(proposal_id)
        prefix = parse_prefix_from_content(content)
        tier = harvest_portability(prefix)
        if item.portability is not None:
            tier = strictest_portability([tier, item.portability])
        quote, quote_kinds = redact(collapsed(item.quote))
        proposals.append(
            Proposal(
                proposal_id=proposal_id,
                prefix=prefix,
                content=content,
                portability=tier,
                kind="client",
                session_id=turn.session_id if turn is not None else parsed.session_id,
                message_id=turn.message_id if turn is not None else item.message_id,
                timestamp=turn.timestamp if turn is not None else None,
                transcript=parsed.path.name,
                redactions=list(dict.fromkeys([*kinds, *quote_kinds])),
                quote=quote[:MAX_QUOTE_CHARS],
                grounded=turn is not None,
            )
        )
    return Grounded(proposals=proposals, dropped=dropped, flagged=flagged)


def propose_from_client(
    transcript: Path,
    items: Sequence[ClientProposal],
    *,
    config: HarvestConfig,
    index_dir: Path,
    vault: str,
    find_duplicate: DuplicateLookup | None,
    lock_timeout: float,
    keep_ungrounded: bool = False,
    now: datetime | None = None,
) -> ProposeOutcome:
    """Ground ``items`` against ``transcript`` and write the new ones as one report.

    Holds the vault's scan lock throughout, as a scan does. An item an earlier scan or
    propose run already wrote is left out, and at most ``max_proposals_per_scan`` are
    written. The written ids are added to the scan state for ``transcript`` without
    marking it scanned, so the next scan still reads it.

    Raises:
        HarvestError: when the transcript or the scan state cannot be read, or another
            scan still holds the lock after ``lock_timeout`` seconds.
    """
    try:
        parsed = parse_transcript(transcript)
    except OSError as exc:
        msg = f"could not read {transcript.name}: {exc.strerror or exc}"
        raise HarvestError(msg) from exc
    grounded = ground(parsed, items, config=config, keep_ungrounded=keep_ungrounded)
    with scan_lock(index_dir, timeout=lock_timeout):
        state = ScanState.load(index_dir)
        seen = state.seen_proposal_ids()
        fresh = [p for p in grounded.proposals if p.proposal_id not in seen]
        kept = fresh[: config.max_proposals_per_scan]
        proposals, unchecked = mark_duplicates(kept, find_duplicate, None)
        report: HarvestReport | None = None
        report_file: Path | None = None
        if proposals:
            created_at = now if now is not None else datetime.now(UTC)
            report = HarvestReport(
                report_id=new_report_id(created_at),
                created_at=created_at,
                vault=vault,
                sources=[transcript.name],
                proposals=proposals,
                skipped_lines=parsed.skipped_lines,
                duplicates_unchecked=unchecked,
            )
            report_file = write_report(report, index_dir=index_dir)
            state.add_proposal_ids(transcript, [p.proposal_id for p in proposals])
            state.save()
    return ProposeOutcome(
        report=report,
        report_path=report_file,
        items=len(items),
        dropped=grounded.dropped,
        flagged=grounded.flagged,
        already_proposed=len(grounded.proposals) - len(fresh),
        over_cap=len(fresh) - len(kept),
        duplicates_unchecked=unchecked,
        duplicates_checked=find_duplicate is not None,
    )


__all__ = [
    "MAX_CLIENT_ITEMS",
    "MIN_QUOTE_CHARS",
    "ClientProposal",
    "ClientProposalFile",
    "Dropped",
    "Grounded",
    "ProposeOutcome",
    "collapsed",
    "find_quote",
    "ground",
    "load_client_proposals",
    "propose_from_client",
]
