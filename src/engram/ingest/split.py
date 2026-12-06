"""Split a converted document into parts small enough to be thoughts (ADR 015).

A short document stays whole, byte for byte. A longer one is cut at headings first, then
between paragraphs, then between lines, and the pieces are packed back together in order
into parts of at most ``max_chars`` characters, so a part breaks inside a paragraph only
when that paragraph alone is longer than a part. Each part is then a thought of its own:
search finds the passage rather than the document, and the embedder, which reads only the
start of a long text, sees every part.
"""

from __future__ import annotations

from typing import Final

from engram.collections.chunking import chunk_text

#: Longest part, in characters, before its header line. Well under the capture limit and
#: small enough that one part is a passage a reader takes in whole.
DEFAULT_PART_CHARS: Final[int] = 24_000
#: Most parts one document may become unless the caller raises it.
DEFAULT_MAX_PARTS: Final[int] = 40


def split_markdown(markdown: str, *, max_chars: int = DEFAULT_PART_CHARS) -> list[str]:
    """``markdown`` as parts of at most ``max_chars`` characters, in document order.

    Text that fits is returned unchanged as the only part; blank text yields no part.
    """
    if max_chars < 1:
        msg = f"max_chars must be positive, got {max_chars}"
        raise ValueError(msg)
    text = markdown.strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]
    parts: list[str] = []
    current = ""
    for chunk in chunk_text(text, markdown=True, max_chars=max_chars):
        if not current:
            current = chunk.text
            continue
        merged = f"{current}\n\n{chunk.text}"
        if len(merged) <= max_chars:
            current = merged
        else:
            parts.append(current)
            current = chunk.text
    if current:
        parts.append(current)
    return parts


__all__ = ["DEFAULT_MAX_PARTS", "DEFAULT_PART_CHARS", "split_markdown"]
