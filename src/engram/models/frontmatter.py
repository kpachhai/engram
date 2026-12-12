"""Frontmatter schema and the canonical engram prefix vocabulary.

The :class:`Frontmatter` model is the strict-validation Pydantic boundary for
parsed YAML frontmatter. It accepts (with a structured drift warning raised
by the storage layer rather than an exception) any
``prefix`` value, including non-canonical strings, but enforces:

* All required fields present (``id``, ``prefix``, ``portability``, ``source``,
  ``created_at``, ``updated_at``, ``fingerprint``).
* ``schema_version`` defaults to ``1`` when missing (forward compatibility).
* ``portability`` is one of ``portable``, ``sensitive``, ``block``.
* ``created_at``, ``updated_at``, and ``archived_at`` are timezone-aware.
* ``prefix`` does not contain path-traversal characters or RTL-override unicode.
* ``links``, when present, is a list of :class:`RecordedLink` (a target id and a type).
  A type or key this release does not know still parses, so a file a later release wrote
  stays readable; a malformed entry is dropped with a warning instead of making the whole
  file unreadable.
* Unknown extra fields are preserved on the model so a write-side round-trip
  does not silently drop them.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from datetime import datetime
from typing import Final, Literal, TypeVar, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

_log = logging.getLogger("engram.models.frontmatter")

#: Thought ids already warned about for malformed link entries in this process. A running
#: daemon parses the same file on many reads; one warning per thought is enough, later ones
#: go to DEBUG. Bounded: past the cap a new id is still warned about but not remembered.
_MALFORMED_LINKS_WARNED: set[str] = set()
_MALFORMED_LINKS_WARNED_CAP: Final[int] = 4096

#: The 15 canonical prefix values in their authoritative case-sensitive form.
#: This tuple is the single source of truth for the canonical vocabulary.
CANONICAL_PREFIXES: Final[tuple[str, ...]] = (
    "Lesson",
    "Pattern",
    "Decision",
    "Friction",
    "Resolution",
    "Action Item",
    "Parked",
    "Notice",
    "Domain",
    "Workflow",
    "Style",
    "Artifact",
    "Session Summary",
    "Meta",
    "Note",
)

#: Per-prefix default portability when the user does not specify one.
#: Most prefixes default to ``portable``; only the BYOC-sensitive layers
#: (``Domain`` and ``Artifact``) default to ``sensitive``.
DEFAULT_PORTABILITY_BY_PREFIX: Final[dict[str, str]] = {
    "Domain": "sensitive",
    "Artifact": "sensitive",
}

#: Type alias for the portability classification.
Portability = Literal["portable", "sensitive", "block"]

#: How strict each tier is: a higher rank may reach fewer places.
PORTABILITY_STRICTNESS: Final[dict[Portability, int]] = {"portable": 0, "sensitive": 1, "block": 2}

#: How one thought relates to another: ``relates_to`` (a plain association), ``resolves`` (a
#: Resolution closes a Friction) and ``derived_from`` (distilled or built from the other).
LinkType = Literal["relates_to", "resolves", "derived_from"]

#: The link types this release understands. Only these get ``thought_links`` rows; a type a
#: later release adds is kept in the frontmatter and left out of the index.
KNOWN_LINK_TYPES: Final[frozenset[str]] = frozenset(get_args(LinkType))

_PATH_TRAVERSAL_RE = re.compile(r"\.\.|\x00")
_RTL_OVERRIDE_CHARS = "\u202d\u202e\u200e\u200f\u061c"
_FINGERPRINT_HEX_RE = re.compile(r"^[a-f0-9]{64}$")


def is_canonical_prefix(prefix: str) -> bool:
    """Return ``True`` iff ``prefix`` is one of the 15 canonical engram prefixes."""
    return prefix in CANONICAL_PREFIXES


def strictest_portability(tiers: Iterable[Portability]) -> Portability:
    """Return the strictest of ``tiers``: ``block`` over ``sensitive`` over ``portable``.

    Every operation that merges, replaces or deduplicates thoughts keeps the strictest tier
    involved, so content is never made reachable from somewhere its source was not.

    Raises:
        ValueError: if ``tiers`` is empty.
    """
    ranked = list(tiers)
    if not ranked:
        msg = "strictest_portability needs at least one tier"
        raise ValueError(msg)
    return max(ranked, key=PORTABILITY_STRICTNESS.__getitem__)


def default_portability_for_prefix(prefix: str | None) -> str:
    """Return the default portability for ``prefix``, matching case-insensitively.

    Prefixes are parsed out of capture bodies verbatim, so ``[domain]`` and
    ``[Domain]`` both reach this lookup. Matching exactly would silently
    downgrade a BYOC-sensitive capture to ``portable`` - the tier that may
    travel anywhere - so the comparison is folded.
    """
    if prefix is None:
        return "portable"
    folded = prefix.casefold()
    for known, portability in DEFAULT_PORTABILITY_BY_PREFIX.items():
        if known.casefold() == folded:
            return portability
    return "portable"


_LinkT = TypeVar("_LinkT", bound="RecordedLink")


def link_key(link: RecordedLink) -> tuple[UUID, str]:
    """What makes two link entries the same link: the target and the type."""
    return link.to, link.type


def unique_links(links: Iterable[_LinkT]) -> list[_LinkT]:
    """``links`` without repeats, in first-seen order: a target and type pair is one link."""
    kept: dict[tuple[UUID, str], _LinkT] = {}
    for link in links:
        kept.setdefault(link_key(link), link)
    return list(kept.values())


def _check_path_safe(value: str, kind: str) -> str:
    if _PATH_TRAVERSAL_RE.search(value):
        msg = f"{kind} contains path-traversal characters: {value!r}"
        raise ValueError(msg)
    if any(ch in _RTL_OVERRIDE_CHARS for ch in value):
        msg = f"{kind} contains right-to-left override characters: {value!r}"
        raise ValueError(msg)
    return value


class RecordedLink(BaseModel):
    """A typed link as a thought's frontmatter records it, to another thought in its vault.

    The link is recorded only on the thought it starts from; the index answers the reverse
    question (which thoughts link here). ``type`` is any non-empty string and keys beyond
    ``to`` and ``type`` are kept (``extra="allow"``), so a link a later release writes, with a
    type or a key this release does not know, still parses and survives this release
    rewriting the thought's links. Only :data:`KNOWN_LINK_TYPES` get index rows.
    """

    model_config = ConfigDict(extra="allow", frozen=True)

    to: UUID
    type: str = Field(min_length=1)


class ThoughtLink(RecordedLink):
    """A typed link a caller asks for: one of the :data:`LinkType` values and nothing else.

    The MCP inputs take this model, so an unknown type or key is a validation error there.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    to: UUID = Field(description="Id of the thought linked to, in the same vault.")
    type: LinkType = Field(
        description=(
            "'relates_to' for a plain association, 'resolves' when this thought closes the "
            "other (a Resolution for a Friction), 'derived_from' when it was built from it."
        )
    )


class Frontmatter(BaseModel):
    """YAML frontmatter for a thought markdown file."""

    model_config = ConfigDict(
        extra="allow",
        validate_assignment=True,
        str_strip_whitespace=False,
    )

    schema_version: int = Field(default=1, ge=1)
    id: UUID
    prefix: str = Field(min_length=1, max_length=128)
    portability: Portability = "portable"
    source: str = Field(min_length=1, max_length=256)
    created_at: datetime
    updated_at: datetime
    fingerprint: str
    tags: list[str] = Field(default_factory=list)
    vault: str | None = None
    legacy_id: str | None = None
    #: GPG primary-key fingerprint (40 hex) of the capturing user when the
    #: thought lives in a team-write vault. None for personal /
    #: read-only friend vaults.
    captured_by: str | None = None
    #: Set on archived originals at consolidation time (`engram consolidate
    #: --apply`); the file has left ``thoughts_dir`` for ``archive/``.
    archived_at: datetime | None = None
    #: Merged thought that superseded this archived original.
    superseded_by: UUID | None = None
    #: Thought this one replaced (``supersede_thought``); the original sits in ``archive/``.
    supersedes: UUID | None = None
    #: Source thought ids distilled into this merged thought.
    consolidated_from: list[UUID] | None = None
    #: (earliest, latest) created_at across the source thoughts.
    consolidated_range: tuple[datetime, datetime] | None = None
    #: Typed links to other thoughts in the same vault (``link_thoughts``).
    links: list[RecordedLink] | None = None

    @field_validator("prefix")
    @classmethod
    def _check_prefix(cls, value: str) -> str:
        return _check_path_safe(value, "prefix")

    @field_validator("source")
    @classmethod
    def _check_source(cls, value: str) -> str:
        return _check_path_safe(value, "source")

    @field_validator("fingerprint")
    @classmethod
    def _check_fingerprint(cls, value: str) -> str:
        if not _FINGERPRINT_HEX_RE.fullmatch(value):
            msg = f"fingerprint must be 64 lowercase hex characters: {value!r}"
            raise ValueError(msg)
        return value

    @field_validator("created_at", "updated_at", "archived_at")
    @classmethod
    def _require_timezone(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            msg = "datetime must be timezone-aware (UTC)"
            raise ValueError(msg)
        return value

    @field_validator("consolidated_range")
    @classmethod
    def _check_consolidated_range(
        cls, value: tuple[datetime, datetime] | None
    ) -> tuple[datetime, datetime] | None:
        if value is None:
            return value
        earliest, latest = value
        if earliest.tzinfo is None or latest.tzinfo is None:
            msg = "datetime must be timezone-aware (UTC)"
            raise ValueError(msg)
        if earliest > latest:
            msg = "consolidated_range must be ordered (earliest, latest)"
            raise ValueError(msg)
        return value

    @model_validator(mode="before")
    @classmethod
    def _default_schema_version(cls, data: object) -> object:
        """A missing schema_version is treated as 1."""
        if isinstance(data, dict) and "schema_version" not in data:
            data["schema_version"] = 1
        return data

    @model_validator(mode="before")
    @classmethod
    def _drop_malformed_links(cls, data: object) -> object:
        """Leave out link entries no release could use (no ``to``, a ``to`` that is no id).

        One bad entry must not make the whole thought unreadable. The warning names the
        thought and how many entries were left out, never their text, once per thought per
        process; later reads log it at DEBUG. The file keeps the entries until something
        rewrites the thought's links, which writes only what was understood.
        """
        if not isinstance(data, dict) or data.get("links") is None:
            return data
        raw = data["links"]
        entries = raw if isinstance(raw, list) else [raw]
        kept = [entry for entry in entries if _is_link_entry(entry)]
        if len(kept) != len(entries):
            # The id is not validated yet; cap its length so a hostile file cannot grow the
            # remembered set by bytes (a UUID is 36 characters).
            _report_malformed_links(str(data.get("id"))[:64], len(entries) - len(kept))
            data = {**data, "links": kept}
        return data


def _report_malformed_links(thought_id: str, dropped: int) -> None:
    """Warn the first time a thought's malformed link entries are seen; DEBUG after that."""
    message = "thought %s: left out %d malformed link entries in its frontmatter"
    if thought_id in _MALFORMED_LINKS_WARNED:
        _log.debug(message, thought_id, dropped)
        return
    if len(_MALFORMED_LINKS_WARNED) < _MALFORMED_LINKS_WARNED_CAP:
        _MALFORMED_LINKS_WARNED.add(thought_id)
    _log.warning(message, thought_id, dropped)


def _is_link_entry(entry: object) -> bool:
    try:
        RecordedLink.model_validate(entry)
    except ValidationError:
        return False
    return True


__all__ = [
    "CANONICAL_PREFIXES",
    "DEFAULT_PORTABILITY_BY_PREFIX",
    "KNOWN_LINK_TYPES",
    "PORTABILITY_STRICTNESS",
    "Frontmatter",
    "LinkType",
    "Portability",
    "RecordedLink",
    "ThoughtLink",
    "default_portability_for_prefix",
    "is_canonical_prefix",
    "link_key",
    "strictest_portability",
    "unique_links",
]
