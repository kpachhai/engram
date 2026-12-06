"""Split a collection file into chunks a search hit can point at.

A hit names a heading and a line range, so a chunk must be a contiguous run of the file's
lines. Markdown files break at headings first (a heading inside a fenced code block is
code, not a heading); every file then packs whole paragraphs into chunks of at most
:data:`MAX_CHUNK_CHARS`. A paragraph longer than that breaks between lines, and a single
line longer than that breaks inside the line, its pieces all naming that line.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Longest chunk text, in characters. Small enough that a hit is worth reading whole.
MAX_CHUNK_CHARS = 2000

_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t#]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


@dataclass(frozen=True, slots=True)
class Chunk:
    """A contiguous run of a file's lines: ``line_start`` and ``line_end`` count from 1."""

    heading: str | None
    line_start: int
    line_end: int
    text: str


@dataclass(slots=True)
class _Section:
    heading: str | None
    first_line: int
    lines: list[str]


def _sections(lines: list[str], *, markdown: bool) -> list[_Section]:
    """Group ``lines`` under the heading trail (``"Setup > Linux"``) each one falls under."""
    sections = [_Section(heading=None, first_line=1, lines=[])]
    if not markdown:
        sections[0].lines = lines
        return sections
    trail: list[tuple[int, str]] = []
    fence: str | None = None
    for number, line in enumerate(lines, start=1):
        fence_match = _FENCE.match(line)
        if fence is not None:
            if (
                fence_match
                and fence_match.group(1)[0] == fence[0]
                and len(fence_match.group(1)) >= len(fence)
            ):
                fence = None
            sections[-1].lines.append(line)
            continue
        if fence_match:
            fence = fence_match.group(1)
            sections[-1].lines.append(line)
            continue
        heading = _HEADING.match(line)
        if heading is None:
            sections[-1].lines.append(line)
            continue
        level = len(heading.group(1))
        title = (heading.group(2) or "").strip()
        trail = [(lvl, text) for lvl, text in trail if lvl < level]
        if title:
            trail.append((level, title))
        name = " > ".join(text for _, text in trail) or None
        sections.append(_Section(heading=name, first_line=number, lines=[line]))
    return [section for section in sections if section.lines]


def _paragraphs(section: _Section) -> list[tuple[int, list[str]]]:
    """The section's paragraphs: runs of non-blank lines, each with its first line number."""
    paragraphs: list[tuple[int, list[str]]] = []
    current: list[str] = []
    start = section.first_line
    for offset, line in enumerate(section.lines):
        if line.strip():
            if not current:
                start = section.first_line + offset
            current.append(line)
        elif current:
            paragraphs.append((start, current))
            current = []
    if current:
        paragraphs.append((start, current))
    return paragraphs


def _pieces(start: int, lines: list[str], max_chars: int) -> list[tuple[int, int, str]]:
    """Break one paragraph into ``(line_start, line_end, text)`` pieces of at most ``max_chars``."""
    pieces: list[tuple[int, int, str]] = []
    buffer: list[str] = []
    buffer_start = start
    for offset, line in enumerate(lines):
        number = start + offset
        if len(line) > max_chars:
            if buffer:
                pieces.append((buffer_start, number - 1, "\n".join(buffer)))
                buffer = []
            for cut in range(0, len(line), max_chars):
                pieces.append((number, number, line[cut : cut + max_chars]))
            continue
        if buffer and len("\n".join([*buffer, line])) > max_chars:
            pieces.append((buffer_start, number - 1, "\n".join(buffer)))
            buffer = []
        if not buffer:
            buffer_start = number
        buffer.append(line)
    if buffer:
        pieces.append((buffer_start, start + len(lines) - 1, "\n".join(buffer)))
    return pieces


def chunk_text(text: str, *, markdown: bool, max_chars: int = MAX_CHUNK_CHARS) -> list[Chunk]:
    """Split ``text`` into chunks of at most ``max_chars`` characters, in file order.

    ``markdown`` breaks at ATX headings outside fenced code; otherwise the file is one
    section with no heading. Blank-only text yields no chunk.
    """
    if max_chars < 1:
        msg = f"max_chars must be positive, got {max_chars}"
        raise ValueError(msg)
    chunks: list[Chunk] = []
    for section in _sections(text.splitlines(), markdown=markdown):
        pending: list[tuple[int, int, str]] = []
        for start, lines in _paragraphs(section):
            for piece in _pieces(start, lines, max_chars):
                if pending:
                    first, _, joined = pending[0]
                    merged = joined + "\n\n" + piece[2]
                    if len(merged) <= max_chars:
                        pending[0] = (first, piece[1], merged)
                        continue
                    chunks.append(Chunk(section.heading, *pending[0]))
                pending = [piece]
        if pending:
            chunks.append(Chunk(section.heading, *pending[0]))
    return chunks


__all__ = ["MAX_CHUNK_CHARS", "Chunk", "chunk_text"]
