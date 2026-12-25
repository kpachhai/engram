"""CONTRIBUTING names the gate that actually runs, and no gate that does not.

GitHub Actions runs the workflow only after a push, so a CONTRIBUTING that says
"CI runs" the checks sends a contributor to a result that comes too late.
`scripts/release-check.sh` is the gate; the Python range it names is read from
that script's default.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRIBUTING = REPO_ROOT / "CONTRIBUTING.md"
RELEASE_CHECK = REPO_ROOT / "scripts" / "release-check.sh"


def _text() -> str:
    return " ".join(CONTRIBUTING.read_text(encoding="utf-8").split())


def _release_check_pythons() -> list[str]:
    text = RELEASE_CHECK.read_text(encoding="utf-8")
    match = re.search(r'PYTHONS="\$\{PYTHONS:-([0-9. ]+)\}"', text)
    assert match is not None, "release-check.sh lacks its PYTHONS default"
    return match.group(1).split()


def test_contributing_names_the_release_gate_and_it_is_runnable() -> None:
    assert "`scripts/release-check.sh` is the gate" in _text()
    assert RELEASE_CHECK.is_file()
    assert os.access(RELEASE_CHECK, os.X_OK)


def test_contributing_does_not_claim_ci_runs_the_gates() -> None:
    text = _text()
    assert "CI reports after the push" in text
    assert "jobs do not run" not in text
    for claim in ("CI runs", "CI included", "and in CI"):
        assert claim not in text, claim


def test_contributing_names_the_python_range_release_check_runs() -> None:
    pythons = _release_check_pythons()
    assert pythons == ["3.11", "3.12", "3.13"]
    assert "Python " + ", ".join(pythons[:-1]) + " and " + pythons[-1] in _text()
