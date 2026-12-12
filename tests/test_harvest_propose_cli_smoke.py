"""Hermetic CLI smoke for ``engram harvest propose``: grounded client proposals.

Runs the installed binary with HOME in a short temporary directory and ``--config`` for a
temporary vault, as ``tests/test_harvest_cli_smoke.py`` does. Nothing here starts a server:
an ungrounded proposal is skipped before ``apply`` would reach one.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from tests.test_harvest_cli_smoke import (
    SmokeVault,
    _harvest,
    _report_line_path,
    _run,
    home,  # noqa: F401 - pytest fixture
    vault,  # noqa: F401 - pytest fixture
)

PASSAGE = "We measured it twice: the pump fails only when the gasket runs dry for a minute."
LESSON = "[Lesson] A pump fails when its gasket runs dry"


def _transcript(path: Path, *texts: str) -> Path:
    lines = []
    for index, text in enumerate(texts):
        record: dict[str, Any] = {
            "type": "assistant",
            "uuid": f"a-{index}",
            "sessionId": "sess-1",
            "timestamp": "2026-01-02T03:04:05.000Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        }
        lines.append(json.dumps(record) + "\n")
    path.write_text("".join(lines), encoding="utf-8")
    return path


def _items(path: Path, *items: dict[str, Any]) -> Path:
    path.write_text(json.dumps({"proposals": list(items)}), encoding="utf-8")
    return path


def test_propose_is_registered_with_its_options(home: Path) -> None:  # noqa: F811
    group = _run(home, "harvest", "--help")
    assert group.returncode == 0, group.stderr
    assert "propose" in group.stdout
    result = _run(home, "harvest", "propose", "--help")
    assert result.returncode == 0, result.stderr
    for option in ("--from", "--keep-ungrounded", "--format", "--vault", "--config"):
        assert option in result.stdout


def test_a_grounded_item_reaches_the_report_and_show_prints_its_quote(
    vault: SmokeVault,  # noqa: F811
) -> None:
    transcript = _transcript(vault.home / "t.jsonl", "hello there", PASSAGE)
    items = _items(vault.home / "p.json", {"content": LESSON, "quote": PASSAGE})

    result = _harvest(vault, "propose", str(transcript), "--from", str(items))

    assert result.returncode == 0, result.stderr
    assert "1 new proposal: 1 grounded, 0 ungrounded." in result.stdout
    path = _report_line_path(result.stdout)
    (row,) = json.loads(path.read_text(encoding="utf-8"))["proposals"]
    assert (row["kind"], row["grounded"], row["quote"]) == ("client", True, PASSAGE)
    assert row["message_id"] == "a-1"
    shown = _harvest(vault, "show", str(path))
    assert shown.returncode == 0, shown.stderr
    assert f'quote: "{PASSAGE}"' in shown.stdout
    assert "client" in shown.stdout


def test_a_paraphrase_is_left_out_and_named(vault: SmokeVault) -> None:  # noqa: F811
    transcript = _transcript(vault.home / "t.jsonl", PASSAGE)
    items = _items(
        vault.home / "p.json",
        {"content": LESSON, "quote": "the pump breaks whenever its gasket is dry"},
    )

    result = _harvest(vault, "propose", str(transcript), "--from", str(items), "--format", "json")

    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["new_proposals"] == 0
    assert summary["report"] is None
    assert summary["dropped"] == [{"index": 0, "reason": "quote not found in the transcript"}]
    assert vault.reports() == []


def test_a_kept_ungrounded_item_is_skipped_by_apply_all(vault: SmokeVault) -> None:  # noqa: F811
    transcript = _transcript(vault.home / "t.jsonl", PASSAGE)
    items = _items(
        vault.home / "p.json",
        {"content": LESSON, "quote": "the pump breaks whenever its gasket is dry"},
    )
    proposed = _harvest(
        vault, "propose", str(transcript), "--from", str(items), "--keep-ungrounded"
    )
    assert proposed.returncode == 0, proposed.stderr
    assert "kept ungrounded" in proposed.stdout
    path = _report_line_path(proposed.stdout)
    report_id = json.loads(path.read_text(encoding="utf-8"))["report_id"]

    applied = _harvest(vault, "apply", report_id, "--all")

    assert applied.returncode == 0, applied.stdout + applied.stderr
    assert "quote not found in the transcript" in applied.stdout
    assert "skipped 1" in applied.stdout.lower()
    assert not (vault.root / ".indexes" / "engram.state.json").exists()


def test_a_bad_proposals_file_or_transcript_exits_2_with_one_line(
    vault: SmokeVault,  # noqa: F811
) -> None:
    transcript = _transcript(vault.home / "t.jsonl", PASSAGE)
    bad = vault.home / "bad.json"
    bad.write_text(json.dumps({"proposals": [{"content": LESSON}]}), encoding="utf-8")

    wrong_file = _harvest(vault, "propose", str(transcript), "--from", str(bad))
    no_transcript = _harvest(
        vault, "propose", str(vault.home / "missing.jsonl"), "--from", str(bad)
    )

    for result in (wrong_file, no_transcript):
        assert result.returncode == 2, result.stdout
        assert result.stderr.startswith("engram harvest propose: ")
        assert result.stderr.count("\n") == 1
    assert "quote" in wrong_file.stderr
    assert vault.reports() == []
