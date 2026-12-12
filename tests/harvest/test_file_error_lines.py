"""A damaged report or scan state is named in one error line that quotes nothing inside it.

Reports hold transcript excerpts and the scan state holds transcript paths, so an error line
built from the validation error's text would print them. Each case plants a marker string
where that text would pick it up, then runs the command in-process and checks the marker
appears in neither stdout nor stderr.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import Result
from typer.testing import CliRunner

from engram.cli import app
from engram.cli import harvest as harvest_cli
from engram.harvest import harvest_dir

MARKER = "zqloadmarker"
REPORT_ID = "20260304T050607000000Z-abcd"
FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "harvest"
TRANSCRIPT = FIXTURES / "claude_code_session.jsonl"


def _proposal(**drop: object) -> dict[str, object]:
    proposal: dict[str, object] = {
        "proposal_id": "0123456789abcdef",
        "prefix": "Lesson",
        "portability": "sensitive",
        "kind": "marked",
        "session_id": "s-1",
        "message_id": "m-1",
        "timestamp": None,
        "transcript": "session.jsonl",
        "content": f"[Lesson] gaskets {MARKER}",
    }
    for key in drop:
        del proposal[key]
    return proposal


def _report_text(proposal: dict[str, object]) -> str:
    report = {
        "schema_version": 1,
        "report_id": REPORT_ID,
        "created_at": "2026-03-04T05:06:07Z",
        "vault": "primary",
        "sources": ["session.jsonl"],
        "skipped_lines": 0,
        "proposals": [proposal],
    }
    return json.dumps(report, indent=2)


def _truncated() -> str:
    """A report cut off right after the marker, as a full disk could leave it."""
    text = _report_text(_proposal())
    return text[: text.index(MARKER) + len(MARKER)]


def _missing_field() -> str:
    return _report_text(_proposal(kind=None))


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_config_home: Path) -> Path:
    """A vault named ``primary``; its config path is returned. Serve is never started."""
    root = tmp_path / "vault"
    (root / "thoughts").mkdir(parents=True)
    config = root / "engram.config.yaml"
    config.write_text("vault_name: primary\n", encoding="utf-8")
    monkeypatch.setattr(
        harvest_cli, "serve_command", lambda **_: [sys.executable, "-c", "raise SystemExit(3)"]
    )
    return config


def _harvest(config: Path, *args: str, stdin: str = "") -> Result:
    return CliRunner().invoke(app, ["harvest", *args, "--config", str(config)], input=stdin)


def _assert_no_marker(result: Result) -> None:
    assert MARKER not in result.stdout
    assert MARKER not in result.stderr


@pytest.mark.parametrize("damaged", [_truncated, _missing_field], ids=["truncated", "missing"])
@pytest.mark.parametrize(
    "command",
    [("list",), ("show", REPORT_ID), ("apply", REPORT_ID, "--all")],
    ids=["list", "show", "apply"],
)
def test_a_damaged_report_is_named_without_quoting_it(
    vault: Path, damaged: Callable[[], str], command: tuple[str, ...]
) -> None:
    folder = harvest_dir(vault.parent / ".indexes")
    folder.mkdir(parents=True)
    report = folder / f"report-{REPORT_ID}.json"
    report.write_text(damaged(), encoding="utf-8")
    result = _harvest(vault, *command)
    assert result.exit_code != 0, result.output
    assert report.name in result.stderr
    assert result.stderr.count("\n") == 1, result.stderr
    _assert_no_marker(result)


@pytest.mark.parametrize(
    "state",
    [
        '{"schema_version": 1, "files": {"/tmp/' + MARKER + '/s.jsonl": {"size": "big"}}}',
        '{"schema_version": 1, "files": {"/tmp/' + MARKER + '/s.jsonl"',
    ],
    ids=["invalid-entry", "truncated"],
)
def test_a_damaged_scan_state_is_named_without_quoting_it(vault: Path, state: str) -> None:
    folder = harvest_dir(vault.parent / ".indexes")
    folder.mkdir(parents=True)
    (folder / "scanned.json").write_text(state, encoding="utf-8")
    hook_input = json.dumps({"transcript_path": str(TRANSCRIPT), "hook_event_name": "SessionEnd"})
    result = _harvest(vault, "scan", "--format", "claude-hook", stdin=hook_input)
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert result.stderr.count("\n") == 1, result.stderr
    assert "scanned.json" in result.stderr
    _assert_no_marker(result)
