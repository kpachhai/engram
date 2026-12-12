"""Character budgets for ``search_thoughts`` and ``list_thoughts`` result pages.

A client that cannot read a large page without flooding its context passes ``max_chars``
(a cap on the bodies of the whole page) and ``max_chars_per_result`` (a cap on any one
body). :func:`apply_char_budget` shortens or drops bodies to honour them. It is a pure
function over an already ranked list: it never reorders, and it reads and writes nothing,
so a caller can run further steps over its output.

Counts are over each thought's ``content`` (the body) only, not the metadata around it.
"""

from __future__ import annotations

from collections.abc import Sequence

from engram.models.thought import ThoughtT

#: Appended to a body that was shortened. It counts toward the limit, so a shortened body
#: including the marker is never longer than the cap that cut it.
TRIM_MARKER = " [...]"

#: A row that crosses the page budget is shortened to what is left only when at least this
#: many characters are left; a smaller scrap would not say enough to be worth returning.
MIN_PARTIAL_CHARS = 50


def _require_room_for_marker(name: str, limit: int | None) -> None:
    smallest = len(TRIM_MARKER) + 1
    if limit is not None and limit < smallest:
        msg = f"{name} must be at least {smallest} to leave room for the trim marker, got {limit}"
        raise ValueError(msg)


def _shorten(thought: ThoughtT, limit: int) -> ThoughtT:
    """``thought`` with a body, trim marker included, at most ``limit`` long.

    A longer body is cut in a copy. A body that already fits is not copied:
    ``thought`` itself comes back, and :func:`apply_char_budget` reads ``is`` on
    that to tell which rows were shortened.
    """
    if len(thought.content) <= limit:
        return thought
    body = thought.content[: limit - len(TRIM_MARKER)] + TRIM_MARKER
    return thought.model_copy(update={"content": body})


def apply_char_budget(
    thoughts: Sequence[ThoughtT],
    *,
    max_chars: int | None,
    max_chars_per_result: int | None,
) -> tuple[list[ThoughtT], list[str]]:
    """Fit a ranked page of thoughts to ``max_chars`` and ``max_chars_per_result``.

    Rows are taken in the order given. Each body is first cut to ``max_chars_per_result``;
    rows are then added while the running total of bodies stays within ``max_chars``. The
    row that would cross the limit is shortened to what is left when at least
    ``MIN_PARTIAL_CHARS`` remain, otherwise it is dropped; every row after it is dropped
    too, so a smaller later row never jumps ahead of a larger, higher-ranked one. The first
    row is always kept (shortened if it alone exceeds ``max_chars``), so a budget never
    turns a non-empty page into an empty one.

    Returns the kept rows in the same order and the ids, as strings and in rank order, of
    every row that was shortened or dropped. The inputs are not modified: a shortened row is
    a copy, and a row that was not shortened is the input object itself. The number of rows
    dropped is ``len(thoughts) - len(kept)``.

    Raises:
        ValueError: if a limit is too small to hold the trim marker. The MCP inputs set
            higher floors, so this only guards a direct caller.
    """
    _require_room_for_marker("max_chars", max_chars)
    _require_room_for_marker("max_chars_per_result", max_chars_per_result)

    kept: list[ThoughtT] = []
    cut: list[str] = []
    used = 0
    page_full = False
    for thought in thoughts:
        if page_full:
            cut.append(str(thought.id))
            continue
        row = thought if max_chars_per_result is None else _shorten(thought, max_chars_per_result)
        if max_chars is not None and len(row.content) > max_chars - used:
            left = max_chars - used
            page_full = True
            if kept and left < MIN_PARTIAL_CHARS:
                cut.append(str(thought.id))
                continue
            row = _shorten(row, left)
        kept.append(row)
        used += len(row.content)
        # ``_shorten`` returns its argument when the body fits, so a different object means
        # the body was shortened.
        if row is not thought:
            cut.append(str(thought.id))
    return kept, cut
