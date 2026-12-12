"""The people, projects, places and things a thought is about.

A thought's ``entities`` frontmatter is a list of names the MCP client chose when it
captured the thought, or added later by capturing the same text again. engram does not
extract them: it calls no model, so naming what a thought is about is the client's job.
engram keeps the names, indexes them, and finds the thoughts that name one.

Two names are the same entity when :func:`entity_key` makes them equal: whitespace runs
collapse to one space and case folds, so ``"Ada  Lovelace"`` and ``"ada lovelace"`` are one
entity. The first spelling a thought records is the one it keeps.

Reading is lenient, as it is for provenance: a frontmatter value that is not a list of
strings loses the entries that are not, and the thought still parses.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any, Final

__all__ = [
    "ENTITIES_FIELD",
    "MAX_ENTITIES",
    "MAX_ENTITY_CHARS",
    "entity_key",
    "merge_entities",
    "normalise_entity",
    "parse_entities",
    "storable_entities",
    "unique_entities",
]

_log = logging.getLogger(__name__)

#: The frontmatter field that records a thought's entities.
ENTITIES_FIELD: Final[str] = "entities"
#: The most entities one thought records; a capture asking for more is refused.
MAX_ENTITIES: Final[int] = 32
#: The longest entity name, in characters, after whitespace is collapsed.
MAX_ENTITY_CHARS: Final[int] = 128


def normalise_entity(name: str) -> str:
    """``name`` with its whitespace runs collapsed to single spaces and the ends trimmed."""
    return " ".join(name.split())


def entity_key(name: str) -> str:
    """What makes two names the same entity: the normalised name, case folded."""
    return normalise_entity(name).casefold()


def unique_entities(names: Iterable[str]) -> list[str]:
    """The normalised, non-empty names, each entity once, in first-seen order."""
    kept: list[str] = []
    seen: set[str] = set()
    for name in names:
        cleaned = normalise_entity(name)
        key = cleaned.casefold()
        if not cleaned or key in seen:
            continue
        seen.add(key)
        kept.append(cleaned)
    return kept


def storable_entities(names: Iterable[str]) -> list[str]:
    """What a thought can record of ``names``, in first-seen order.

    Each entity once, none longer than :data:`MAX_ENTITY_CHARS`, at most :data:`MAX_ENTITIES`.
    Reading a file keeps exactly this much (:func:`parse_entities`), so a writer that stores
    only what this returns leaves its index and its markdown agreeing.
    """
    return [name for name in unique_entities(names) if len(name) <= MAX_ENTITY_CHARS][:MAX_ENTITIES]


def merge_entities(held: Iterable[str], added: Iterable[str]) -> list[str]:
    """``held`` followed by the entities of ``added`` it does not already name."""
    return unique_entities([*held, *added])


def parse_entities(value: Any, *, thought_id: str = "?") -> list[str]:
    """The entities a frontmatter value records. Never raises on a malformed value.

    A missing value is no entities. A list keeps its string entries that are not blank and
    fit :data:`MAX_ENTITY_CHARS`, each entity once, up to :data:`MAX_ENTITIES`; anything
    else is dropped with a warning, so a hand edit cannot make the thought unreadable.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        _log.warning("thought %s: frontmatter 'entities' is not a list; ignored", thought_id)
        return []
    strings = [item for item in value if isinstance(item, str)]
    kept = storable_entities(strings)
    if len(strings) != len(value) or len(kept) != len(unique_entities(strings)):
        _log.warning("thought %s: frontmatter 'entities' had entries engram cannot use", thought_id)
    return kept
