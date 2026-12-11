""".claudecode.md loads into every session through CLAUDE.md's import.

It therefore carries only this repository's contracts.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CLAUDECODE = REPO_ROOT / ".claudecode.md"


def test_claudecode_md_opens_with_the_project_contracts_block() -> None:
    first = CLAUDECODE.read_text(encoding="utf-8").splitlines()[0]
    assert first == "## Project contracts"


@pytest.mark.parametrize(
    "phrase", ["Principal Software Architect", "Solidity", "revert the changes"]
)
def test_claudecode_md_carries_no_generic_persona_or_rollback_step(phrase: str) -> None:
    assert phrase not in CLAUDECODE.read_text(encoding="utf-8")
