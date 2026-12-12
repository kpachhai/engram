"""Chunking: each chunk is a contiguous run of lines, named by the heading trail above it."""

from __future__ import annotations

import pytest

from engram.collections.chunking import Chunk, chunk_text


def _lines(text: str, chunk: Chunk) -> str:
    return "\n".join(text.splitlines()[chunk.line_start - 1 : chunk.line_end])


def test_markdown_breaks_at_headings_and_names_the_trail() -> None:
    text = "intro line\n\n# Setup\n\nsetup body\n\n## Linux\n\nlinux body\n\n# Usage\n\nuse it\n"

    chunks = chunk_text(text, markdown=True)

    assert [c.heading for c in chunks] == [None, "Setup", "Setup > Linux", "Usage"]
    assert [(c.line_start, c.line_end) for c in chunks] == [(1, 1), (3, 5), (7, 9), (11, 13)]
    assert chunks[2].text == "## Linux\n\nlinux body"


def test_a_heading_inside_a_fence_is_code() -> None:
    text = "# Real\n\n```sh\n# not a heading\n```\n\n~~~\n# nor this\n```\n~~~\n\n## Next\n"

    chunks = chunk_text(text, markdown=True)

    assert [c.heading for c in chunks] == ["Real", "Real > Next"]
    assert "# not a heading" in chunks[0].text
    assert "# nor this" in chunks[0].text


def test_plain_text_is_one_headingless_section() -> None:
    chunks = chunk_text("# looks like a heading\n\nbody\n", markdown=False)

    assert [c.heading for c in chunks] == [None]
    assert chunks[0].text == "# looks like a heading\n\nbody"


def test_paragraphs_pack_up_to_the_limit_and_keep_their_lines() -> None:
    text = "\n\n".join(f"para {i} " + "x" * 30 for i in range(6))

    chunks = chunk_text(text, markdown=False, max_chars=90)

    assert all(len(c.text) <= 90 for c in chunks)
    assert len(chunks) == 3
    for chunk in chunks:
        assert chunk.text.replace("\n\n", "\n") == _lines(text, chunk).replace("\n\n", "\n")
    assert chunks[0].line_start == 1
    assert chunks[-1].line_end == len(text.splitlines())


def test_a_long_paragraph_breaks_between_lines() -> None:
    text = "\n".join("y" * 40 for _ in range(5))

    chunks = chunk_text(text, markdown=False, max_chars=100)

    assert [(c.line_start, c.line_end) for c in chunks] == [(1, 2), (3, 4), (5, 5)]
    assert all(len(c.text) <= 100 for c in chunks)


def test_a_long_line_breaks_inside_and_every_piece_names_it() -> None:
    text = "short\n" + "z" * 250 + "\ntail"

    chunks = chunk_text(text, markdown=False, max_chars=100)

    assert all(len(c.text) <= 100 for c in chunks)
    assert [(c.line_start, c.line_end) for c in chunks] == [(1, 1), (2, 2), (2, 2), (2, 3)]
    assert "".join(c.text for c in chunks).replace("\n", "") == "short" + "z" * 250 + "tail"


def test_blank_text_gives_no_chunks() -> None:
    assert chunk_text("", markdown=True) == []
    assert chunk_text("\n  \n\t\n", markdown=False) == []


def test_a_nonpositive_limit_is_refused() -> None:
    with pytest.raises(ValueError, match="positive"):
        chunk_text("x", markdown=False, max_chars=0)
