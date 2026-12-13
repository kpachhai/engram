"""CLAUDE.md's repository layout is a map an agent reads instead of listing the tree.

A map that omits a guide or a subsystem sends the reader past it, so the two directions are checked
against the tree: every guide in docs/ and every subsystem in src/engram/ is named in the layout
block, and every guide the block names exists.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _layout_block() -> str:
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    after = text.split("## Repository layout", 1)[1]
    return after.split("```", 2)[1]


def _named(block: str) -> set[str]:
    return set(re.findall(r"── ([A-Za-z0-9_.-]+/?)", block))


def test_every_guide_is_in_the_layout() -> None:
    named = _named(_layout_block())
    missing = sorted(p.name for p in (ROOT / "docs").glob("*.md") if p.name not in named)
    assert not missing, f"docs/ guides CLAUDE.md's layout does not name: {missing}"


def test_every_subsystem_is_in_the_layout() -> None:
    named = _named(_layout_block())
    subsystems = [
        p.name
        for p in (ROOT / "src" / "engram").iterdir()
        if p.is_dir() and (p / "__init__.py").exists()
    ]
    assert subsystems, "src/engram/ holds no subsystem: the path is wrong"
    missing = sorted(n for n in subsystems if f"{n}/" not in named)
    assert not missing, f"src/engram/ subsystems CLAUDE.md's layout does not name: {missing}"


def test_every_named_guide_exists() -> None:
    guides = [n for n in _named(_layout_block()) if re.fullmatch(r"[A-Z_]+\.md", n)]
    assert guides, "the layout block names no guide: its format changed"
    gone = sorted(n for n in guides if not (ROOT / "docs" / n).exists() and not (ROOT / n).exists())
    assert not gone, f"CLAUDE.md's layout names guides that do not exist: {gone}"
