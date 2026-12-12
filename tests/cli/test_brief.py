"""Tests for the ``engram brief`` CLI at the Typer runner level.

The subprocess smoke in ``tests/test_brief_cli_smoke.py`` covers the binary's behaviour; this
file proves what it cannot see from outside: every connection the command opens refuses
writes. SQLite enforces ``mode=ro`` itself, so the proof holds when the suite runs as root,
where file permission bits do not stop a writer.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import NoReturn

import pytest
from typer.testing import CliRunner

from engram.cli import app
from engram.cli import brief as brief_module
from engram.config import loader as loader_module
from engram.storage import facade as facade_module
from engram.storage import sqlite as sqlite_module
from engram.storage.facade import VaultStorage
from engram.storage.sqlite import open_connection_readonly

runner = CliRunner()


@pytest.fixture
def vault_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """A vault holding one portable Style thought; the per-user config paths point into tmp."""
    user_dir = tmp_path / "home" / ".config" / "engram"
    monkeypatch.setattr(loader_module, "_USER_CONFIG_DIR", user_dir)
    monkeypatch.setattr(loader_module, "_USER_CONFIG_FILE", user_dir / "config.yaml")
    monkeypatch.setattr(
        loader_module, "_DEVKIT_IDENTITY_PATH", tmp_path / "home" / "devkit" / "identity.json"
    )
    vault = tmp_path / "vault"
    (vault / "thoughts").mkdir(parents=True)
    config = vault / "engram.config.yaml"
    config.write_text("vault_name: primary\n", encoding="utf-8")
    storage = VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        vault_name="primary",
    )
    try:
        thought = storage.capture(content="[Style] answer in short plain sentences")
    finally:
        storage.close()
    return config, str(thought.id)


def test_every_connection_the_command_opens_refuses_writes(
    vault_config: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    config, thought_id = vault_config
    opened: list[Path] = []
    write_errors: list[sqlite3.OperationalError] = []

    def recording_open(db_path: Path) -> sqlite3.Connection:
        conn = open_connection_readonly(db_path)
        opened.append(db_path)
        try:
            conn.execute("DELETE FROM thoughts")
        except sqlite3.OperationalError as exc:
            write_errors.append(exc)
        return conn

    def writable_open(*_args: object, **_kwargs: object) -> NoReturn:
        msg = "engram brief opened a writable connection"
        raise AssertionError(msg)

    monkeypatch.setattr(brief_module, "open_connection_readonly", recording_open)
    monkeypatch.setattr(sqlite_module, "open_connection", writable_open)
    monkeypatch.setattr(facade_module, "open_connection", writable_open)

    result = runner.invoke(app, ["brief", "--config", str(config), "--format", "json"])

    assert result.exit_code == 0, result.output
    assert len(opened) == 1
    assert len(write_errors) == 1
    assert "readonly" in str(write_errors[0])
    # The refused DELETE removed nothing: the thought is still in the brief.
    assert json.loads(result.stdout)["included_ids"] == [thought_id]
