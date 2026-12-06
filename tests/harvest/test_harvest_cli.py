"""``engram harvest`` at the Typer runner level, in-process.

HOME and the per-user config paths point into ``tmp_path``; transcripts are synthetic files
written here. The subprocess smoke in ``tests/test_harvest_cli_smoke.py`` covers the
installed binary.
"""

from __future__ import annotations

import json
import sqlite3
import time
import typing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from engram.cli import app
from engram.cli import harvest as harvest_cli
from engram.harvest import DuplicateLookup, list_reports, load_report
from engram.harvest.extract import ProposalStatus
from engram.storage.facade import VaultStorage
from tests.harvest.test_scan import DECISION, LESSON, PATTERN, _transcript


@pytest.fixture
def config(tmp_path: Path, user_config_home: Path) -> Path:
    """A vault named ``primary`` with an index; its config path is returned."""
    root = tmp_path / "vault"
    (root / "thoughts").mkdir(parents=True)
    storage = VaultStorage(
        thoughts_dir=root / "thoughts",
        index_db_path=root / ".indexes" / "engram.db",
        embedding_dim=4,
        vault_name="primary",
    )
    storage.close()
    path = root / "engram.config.yaml"
    path.write_text("vault_name: primary\n", encoding="utf-8")
    return path


def test_the_hook_stops_marking_duplicates_at_its_deadline(
    tmp_path: Path, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked_up: list[str] = []

    def slow_lookup(conn: sqlite3.Connection) -> DuplicateLookup:
        del conn

        def find(fingerprint: str) -> str | None:
            looked_up.append(fingerprint)
            time.sleep(0.2)
            return None

        return find

    monkeypatch.setattr(harvest_cli, "vault_duplicate_lookup", slow_lookup)
    monkeypatch.setattr(harvest_cli, "HOOK_DUPLICATE_SECONDS", 0.1)
    transcript = _transcript(tmp_path / "one.jsonl", LESSON, DECISION, PATTERN)
    stdin = json.dumps({"transcript_path": str(transcript), "hook_event_name": "SessionEnd"})
    command = ["harvest", "scan", "--format", "claude-hook", "--config", str(config)]
    result = CliRunner().invoke(app, command, input=stdin)
    assert result.exit_code == 0, result.output
    assert (result.stdout, result.stderr) == ("", "")
    assert len(looked_up) == 1
    (report_file,) = list_reports(config.parent / ".indexes")
    report = load_report(report_file)
    assert len(report.proposals) == 3
    assert report.duplicates_unchecked == 2


def test_the_show_status_filter_names_every_proposal_status() -> None:
    filters = {status.value for status in harvest_cli.ProposalStatusFilter}
    assert filters == set(typing.get_args(ProposalStatus))
