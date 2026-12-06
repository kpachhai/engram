"""``engram harvest apply`` at the Typer runner level, in-process.

Each test points the per-user config paths and HOME into ``tmp_path`` and replaces the serve
command with a stand-in, so no run can read a real config or start a real ``engram serve``.
The subprocess smoke in ``tests/test_harvest_cli_smoke.py`` covers the installed binary.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from click.testing import Result
from typer.testing import CliRunner

from engram.cli import app
from engram.cli import harvest as harvest_cli
from engram.harvest import apply as apply_module
from engram.harvest import apply_lock, load_report, proposal_id_for, save_report
from engram.harvest.report import HarvestReport
from engram.storage.facade import VaultStorage
from tests.harvest.test_apply import (
    _STUB_SERVE,
    DECISION,
    LESSON,
    _proposal,
    _statuses,
    _thought_id,
    _write,
)

EXITS_AT_ONCE = [sys.executable, "-c", "raise SystemExit(3)"]


@dataclass(frozen=True)
class CliVault:
    """A vault named ``primary`` whose config the command is pointed at."""

    config: Path
    index_dir: Path
    tmp: Path


@pytest.fixture
def cli_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_config_home: Path) -> CliVault:
    """The vault, with HOME and the per-user config paths in ``tmp_path``."""
    vault = tmp_path / "vault"
    (vault / "thoughts").mkdir(parents=True)
    config = vault / "engram.config.yaml"
    config.write_text("vault_name: primary\n", encoding="utf-8")
    serve_with(monkeypatch, EXITS_AT_ONCE)
    return CliVault(config=config, index_dir=vault / ".indexes", tmp=tmp_path)


def serve_with(monkeypatch: pytest.MonkeyPatch, command: list[str]) -> None:
    """Make the command start ``command`` where it would start ``engram serve``."""
    monkeypatch.setattr(harvest_cli, "serve_command", lambda **_: list(command))


def _invoke(cli_vault: CliVault, path: Path, *args: str) -> Result:
    report_id = load_report(path).report_id
    command = ["harvest", "apply", report_id, *args, "--config", str(cli_vault.config)]
    return CliRunner().invoke(app, command)


def test_apply_exits_2_while_another_apply_holds_the_report(
    cli_vault: CliVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(cli_vault.index_dir, [_proposal(LESSON)])
    before = path.read_bytes()
    monkeypatch.setattr(apply_module, "APPLY_LOCK_TIMEOUT_SECONDS", 0.3)
    with apply_lock(path, timeout=0.0):
        result = _invoke(cli_vault, path, "--all")
    assert result.exit_code == 2, result.output
    assert "another harvest apply is running on this report" in result.stderr
    assert path.read_bytes() == before


def test_apply_refuses_a_report_scanned_for_another_vault_before_the_lock(
    cli_vault: CliVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write(cli_vault.index_dir, [_proposal(LESSON)], vault="work")
    before = path.read_bytes()
    monkeypatch.setattr(apply_module, "APPLY_LOCK_TIMEOUT_SECONDS", 0.3)
    # Held, so a check made after taking the lock would report the lock instead.
    with apply_lock(path, timeout=0.0):
        result = _invoke(cli_vault, path, "--all")
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert result.stderr.count("\n") == 1, result.stderr
    assert "'work'" in result.stderr
    assert "'primary'" in result.stderr
    assert "another harvest apply" not in result.stderr
    assert path.read_bytes() == before


def _stub_serve(cli_vault: CliVault, monkeypatch: pytest.MonkeyPatch) -> Path:
    script = cli_vault.tmp / "stub_serve.py"
    script.write_text(_STUB_SERVE, encoding="utf-8")
    record = cli_vault.tmp / "record.jsonl"
    serve_with(monkeypatch, [sys.executable, str(script), str(record)])
    return record


def test_apply_prints_each_proposal_in_order_then_the_totals(
    cli_vault: CliVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_serve(cli_vault, monkeypatch)
    path = _write(cli_vault.index_dir, [_proposal(LESSON), _proposal(DECISION)])
    result = _invoke(cli_vault, path, "--all")
    assert result.exit_code == 0, result.output
    note, *lines = result.stdout.splitlines()
    assert note == _no_index_note(cli_vault)
    assert lines[0].split() == ["applied", proposal_id_for(LESSON), _thought_id(LESSON)]
    assert lines[1].split() == ["applied", proposal_id_for(DECISION), _thought_id(DECISION)]
    assert lines[2].startswith("Applied 2, failed 0, skipped 0, rejected 0. Report: ")
    assert len(lines) == 3


def _failing_on_save(number: int) -> Callable[[HarvestReport, Path], None]:
    calls: list[Path] = []

    def save(report: HarvestReport, path: Path) -> None:
        calls.append(path)
        if len(calls) == number:
            msg = "No space left on device"
            raise OSError(28, msg)
        save_report(report, path)

    return save


def test_a_report_that_cannot_be_rewritten_keeps_the_lines_printed_and_exits_2(
    cli_vault: CliVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    _stub_serve(cli_vault, monkeypatch)
    monkeypatch.setattr(apply_module, "save_report", _failing_on_save(2))
    path = _write(cli_vault.index_dir, [_proposal(LESSON), _proposal(DECISION)])
    result = _invoke(cli_vault, path, "--all")
    assert result.exit_code == 2, result.output
    assert result.stdout.splitlines() == [
        _no_index_note(cli_vault),
        f"applied   {proposal_id_for(LESSON)}  {_thought_id(LESSON)}",
    ]
    assert result.stderr.count("\n") == 1, result.stderr
    assert str(path) in result.stderr
    assert "No space left on device" in result.stderr
    assert _statuses(path)[LESSON][0] == "applied"
    assert _statuses(path)[DECISION][0] == "pending"


def _no_index_note(cli_vault: CliVault) -> str:
    db_path = cli_vault.index_dir / "engram.db"
    return f"No index at {db_path} yet; duplicates of stored thoughts were not checked."


def test_apply_without_an_index_says_duplicates_were_not_checked(
    cli_vault: CliVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _stub_serve(cli_vault, monkeypatch)
    path = _write(cli_vault.index_dir, [_proposal(LESSON)])
    result = _invoke(cli_vault, path, "--all")
    assert result.exit_code == 0, result.output
    assert result.stdout.splitlines()[0] == _no_index_note(cli_vault)
    assert len(record.read_text(encoding="utf-8").splitlines()) == 1


def test_apply_skips_a_proposal_the_index_now_holds(
    cli_vault: CliVault, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _stub_serve(cli_vault, monkeypatch)
    path = _write(cli_vault.index_dir, [_proposal(LESSON), _proposal(DECISION)])
    storage = VaultStorage(
        thoughts_dir=cli_vault.index_dir.parent / "thoughts",
        index_db_path=cli_vault.index_dir / "engram.db",
        embedding_dim=4,
        vault_name="primary",
    )
    try:
        stored = str(storage.capture(content=LESSON, portability="portable").id)
    finally:
        storage.close()
    result = _invoke(cli_vault, path, "--all")
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert lines[0].split()[:5] == ["skipped", proposal_id_for(LESSON), "duplicate", "of", "stored"]
    assert stored in lines[0]
    assert lines[1].split() == ["applied", proposal_id_for(DECISION), _thought_id(DECISION)]
    captured = [json.loads(line)["content"] for line in record.read_text().splitlines()]
    assert captured == [DECISION]
    assert {p.content: p.duplicate_of for p in load_report(path).proposals}[LESSON] == stored
