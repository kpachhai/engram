"""Where a thought's claim came from, when it was last checked, and when to look again.

Four optional frontmatter fields carry it:

* ``sources``: a list of ``{ref, kind, checked_at, quote}`` entries. ``ref`` names the
  evidence (a URL, a file path, a transcript reference, another thought's id), ``kind`` says
  which of those it is, ``checked_at`` is when someone last confirmed the evidence still says
  what the thought says, and ``quote`` is the passage relied on, verbatim.
* ``recheck_after``: a date after which the claim is due to be checked again.
* ``recheck_when``: a free-text condition for the same ("when the API reaches v2").
* ``status``: on a Decision thought, ``active``, ``superseded`` or ``revisit``.

All four are additive: a file without them reads as before, and one a later release wrote
with more keys keeps them. Reading is lenient, as it is for ``links``: a malformed value is
left out of the parsed thought with a warning instead of making the file unreadable, and the
file keeps it until something rewrites that field.

:func:`freshness` is the one rule that turns these into the flag search and the brief show.
engram reads no source itself: checking evidence is the client's job, and ``verify`` records
that it was done.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

_log = logging.getLogger("engram.models.provenance")

#: What a source's ``ref`` points at.
SourceKind = Literal["url", "file", "transcript", "thought"]

#: Where a Decision stands.
DecisionStatus = Literal["active", "superseded", "revisit"]

#: The flag a read thought carries: ``recheck_due`` once ``recheck_after`` has arrived,
#: otherwise ``sourced`` when it records at least one source and ``unsourced`` when none.
Freshness = Literal["sourced", "unsourced", "recheck_due"]

#: The provenance frontmatter keys, in the order they are written.
PROVENANCE_FIELDS: Final[tuple[str, ...]] = ("sources", "recheck_after", "recheck_when", "status")

#: The prefix ``status`` belongs to.
STATUS_PREFIX: Final[str] = "Decision"

MAX_REF_CHARS: Final[int] = 2048
MAX_QUOTE_CHARS: Final[int] = 2000
MAX_RECHECK_WHEN_CHARS: Final[int] = 500
MAX_SOURCES: Final[int] = 50


def _as_utc(value: datetime | None) -> datetime | None:
    """A naive time read from a hand-edited file is taken as UTC rather than refused."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


class RecordedSource(BaseModel):
    """A source as a thought's frontmatter records it.

    ``kind`` is any non-empty string and keys beyond the four known ones are kept, so an
    entry a later release writes still parses and survives a rewrite by this one.
    """

    model_config = ConfigDict(extra="allow", frozen=True)

    ref: str = Field(min_length=1, max_length=MAX_REF_CHARS)
    kind: str = Field(min_length=1, max_length=64)
    checked_at: datetime | None = None
    quote: str | None = Field(default=None, max_length=MAX_QUOTE_CHARS)

    @field_validator("checked_at")
    @classmethod
    def _aware(cls, value: datetime | None) -> datetime | None:
        return _as_utc(value)


class SourceInput(BaseModel):
    """A source a caller records: one of the :data:`SourceKind` values and nothing else."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ref: str = Field(
        min_length=1,
        max_length=MAX_REF_CHARS,
        description=(
            "What the claim rests on: a URL, a file path, a transcript reference or "
            "another thought's id."
        ),
    )
    kind: SourceKind = Field(description="'url', 'file', 'transcript' or 'thought'.")
    checked_at: datetime | None = Field(
        default=None,
        description=(
            "When the source was last confirmed to say what the thought says. Omit for now."
        ),
    )
    quote: str | None = Field(
        default=None,
        max_length=MAX_QUOTE_CHARS,
        description="The passage relied on, verbatim. Optional.",
    )

    def recorded(self, now: datetime) -> RecordedSource:
        """This source as frontmatter records it, ``checked_at`` defaulting to ``now``."""
        return RecordedSource(
            ref=self.ref,
            kind=self.kind,
            checked_at=_as_utc(self.checked_at) or now,
            quote=self.quote,
        )


class Provenance(BaseModel):
    """The four provenance fields as one value, parsed leniently from a frontmatter mapping."""

    model_config = ConfigDict(frozen=True)

    sources: tuple[RecordedSource, ...] = ()
    recheck_after: date | None = None
    recheck_when: str | None = None
    status: str | None = None

    @property
    def is_empty(self) -> bool:
        """True when the thought records no provenance at all."""
        return (
            not self.sources
            and self.recheck_after is None
            and self.recheck_when is None
            and self.status is None
        )

    def last_checked(self) -> datetime | None:
        """The latest ``checked_at`` across the sources, or ``None`` when none records one."""
        times = [source.checked_at for source in self.sources if source.checked_at is not None]
        return max(times) if times else None

    def freshness(self, today: date) -> Freshness:
        """The freshness flag as of ``today``; see :func:`freshness`."""
        return freshness(self.sources, self.recheck_after, today)


def provenance_view(provenance: Provenance, *, today: date | None = None) -> dict[str, Any]:
    """The provenance fields of a read thought, ``freshness`` worked out as of ``today``.

    ``today`` defaults to the current UTC date.
    """
    return {
        "sources": list(provenance.sources) or None,
        "recheck_after": provenance.recheck_after,
        "recheck_when": provenance.recheck_when,
        "status": provenance.status,
        "freshness": provenance.freshness(today or datetime.now(UTC).date()),
    }


def freshness(
    sources: Iterable[RecordedSource] | None, recheck_after: date | None, today: date
) -> Freshness:
    """The freshness flag: ``recheck_due`` from the ``recheck_after`` date on, else by sources."""
    if recheck_after is not None and recheck_after <= today:
        return "recheck_due"
    return "sourced" if list(sources or ()) else "unsourced"


def _warn(thought_id: str, field: str) -> None:
    _log.warning(
        "thought %s: left out a malformed %r value in its frontmatter", thought_id[:64], field
    )


def _parse_date(value: object) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            return datetime.fromisoformat(text).date()
    raise ValueError(f"not a date: {type(value).__name__}")


def parse_sources(raw: object, *, thought_id: str = "?") -> tuple[RecordedSource, ...]:
    """The well-formed entries of a ``sources`` value; malformed ones are left out, warned once."""
    if raw is None:
        return ()
    entries = raw if isinstance(raw, list) else [raw]
    kept: list[RecordedSource] = []
    dropped = 0
    for entry in entries:
        try:
            kept.append(RecordedSource.model_validate(entry))
        except ValidationError:
            dropped += 1
    if dropped:
        _warn(thought_id, "sources")
    return tuple(kept)


def parse_provenance(fields: Mapping[str, Any], *, thought_id: str = "?") -> Provenance:
    """The provenance a frontmatter mapping carries. Never raises on a malformed value."""
    sources = parse_sources(fields.get("sources"), thought_id=thought_id)
    recheck_after: date | None = None
    if fields.get("recheck_after") is not None:
        try:
            recheck_after = _parse_date(fields["recheck_after"])
        except ValueError:
            _warn(thought_id, "recheck_after")
    recheck_when: str | None = None
    raw_when = fields.get("recheck_when")
    if raw_when is not None:
        if isinstance(raw_when, str) and raw_when.strip():
            recheck_when = raw_when.strip()[:MAX_RECHECK_WHEN_CHARS]
        else:
            _warn(thought_id, "recheck_when")
    status: str | None = None
    raw_status = fields.get("status")
    if raw_status is not None:
        if isinstance(raw_status, str) and raw_status.strip():
            status = raw_status.strip()
        else:
            _warn(thought_id, "status")
    return Provenance(
        sources=sources, recheck_after=recheck_after, recheck_when=recheck_when, status=status
    )


def source_key(source: RecordedSource) -> tuple[str, str]:
    """What makes two entries the same source: the reference and its kind."""
    return source.ref, source.kind


def merge_sources(
    existing: Iterable[RecordedSource], added: Iterable[RecordedSource]
) -> list[RecordedSource]:
    """``existing`` then ``added``, one entry per source.

    A source already recorded keeps its place; the newer ``checked_at`` of the two wins, and a
    quote fills in only where the recorded entry had none.
    """
    merged: dict[tuple[str, str], RecordedSource] = {}
    for source in [*existing, *added]:
        key = source_key(source)
        held = merged.get(key)
        if held is None:
            merged[key] = source
            continue
        times = [t for t in (held.checked_at, source.checked_at) if t is not None]
        merged[key] = held.model_copy(
            update={
                "checked_at": max(times) if times else None,
                "quote": held.quote if held.quote is not None else source.quote,
            }
        )
    return list(merged.values())[:MAX_SOURCES]


def serialize_sources(sources: Iterable[RecordedSource]) -> list[dict[str, Any]]:
    """The ``sources`` frontmatter value: one mapping per source, keys a later release added kept.

    ``checked_at`` is written as an ISO-8601 string, and a field with no value is left out.
    """
    entries: list[dict[str, Any]] = []
    for source in sources:
        entry = source.model_dump(mode="json", exclude_none=True)
        entries.append(entry)
    return entries


def provenance_frontmatter(
    *,
    sources: Iterable[RecordedSource] | None = None,
    recheck_after: date | None = None,
    recheck_when: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """The frontmatter fields for the provenance given; a field left unset is not written."""
    fields: dict[str, Any] = {}
    listed = list(sources or [])
    if listed:
        fields["sources"] = serialize_sources(listed)
    if recheck_after is not None:
        fields["recheck_after"] = recheck_after.isoformat()
    if recheck_when is not None:
        fields["recheck_when"] = recheck_when
    if status is not None:
        fields["status"] = status
    return fields


def check_status_prefix(status: str | None, prefix: str) -> None:
    """Refuse ``status`` on anything but a Decision thought."""
    if status is not None and prefix != STATUS_PREFIX:
        msg = f"status applies to {STATUS_PREFIX} thoughts only, not {prefix!r}"
        raise ValueError(msg)


__all__ = [
    "MAX_QUOTE_CHARS",
    "MAX_RECHECK_WHEN_CHARS",
    "MAX_REF_CHARS",
    "MAX_SOURCES",
    "PROVENANCE_FIELDS",
    "STATUS_PREFIX",
    "DecisionStatus",
    "Freshness",
    "Provenance",
    "RecordedSource",
    "SourceInput",
    "SourceKind",
    "check_status_prefix",
    "freshness",
    "merge_sources",
    "parse_provenance",
    "parse_sources",
    "provenance_frontmatter",
    "provenance_view",
    "serialize_sources",
    "source_key",
]
