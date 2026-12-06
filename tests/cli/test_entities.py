"""Tests for the ``engram entities`` CLI at the Typer runner level.

The subprocess smoke in ``tests/test_entities_cli_smoke.py`` covers the installed binary; this
file covers what the command reads: which tiers, how a name is matched, and that it never
writes to the index.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest
from click.testing import Result
from typer.testing import CliRunner

from engram.cli import app
from engram.cli import entities as entities_module
from engram.models.frontmatter import Portability
from engram.storage.facade import VaultStorage
from engram.storage.sqlite import open_connection_readonly

runner = CliRunner()


@dataclass(frozen=True)
class Seeded:
    """A vault's config path, its user-config HOME, and the seeded thoughts' ids by key."""

    config: Path
    home: Path
    ids: dict[str, str]


@pytest.fixture
def seeded(tmp_path: Path, user_config_home: Path) -> Seeded:
    vault = tmp_path / "vault"
    (vault / "thoughts").mkdir(parents=True)
    config = vault / "engram.config.yaml"
    config.write_text("vault_name: primary\n", encoding="utf-8")
    storage = VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        vault_name="primary",
    )
    ids: dict[str, str] = {}
    try:
        rows: list[tuple[str, str, Portability, list[str]]] = [
            ("old", "[Decision] Ada reviews the gasket order", "portable", ["Ada Lovelace"]),
            ("new", "[Note] the engine runs at 40 rpm", "portable", ["ada  lovelace", "Engine"]),
            ("secret", "[Note] zqsensitive Ada salary talk", "sensitive", ["Ada Lovelace"]),
            ("blocked", "[Note] zqblock Ada medical leave", "block", ["Ada Lovelace"]),
            ("other", "[Note] Babbage alone", "portable", ["Babbage"]),
        ]
        for key, content, portability, names in rows:
            thought = storage.capture(content=content, portability=portability, entities=names)
            ids[key] = str(thought.id)
    finally:
        storage.close()
    return Seeded(config=config, home=user_config_home, ids=ids)


def _run(seeded: Seeded, *args: str) -> Result:
    return runner.invoke(app, ["entities", *args, "--config", str(seeded.config)])


def test_the_list_counts_portable_thoughts_most_named_first(seeded: Seeded) -> None:
    result = _run(seeded, "--json")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == [
        {"entity": "Ada Lovelace", "thoughts": 2},
        {"entity": "Babbage", "thoughts": 1},
        {"entity": "Engine", "thoughts": 1},
    ]


def test_sensitive_thoughts_count_only_when_asked_and_block_never(seeded: Seeded) -> None:
    result = _run(seeded, "--json", "--include-sensitive")
    assert result.exit_code == 0, result.output
    counts = {row["entity"]: row["thoughts"] for row in json.loads(result.stdout)}
    assert counts["Ada Lovelace"] == 3


def test_a_name_lists_its_thoughts_newest_first_whatever_the_spelling(seeded: Seeded) -> None:
    result = _run(seeded, "ADA   lovelace", "--json")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["entity"] == "ADA lovelace"
    assert payload["total"] == 2
    assert [row["id"] for row in payload["thoughts"]] == [seeded.ids["new"], seeded.ids["old"]]
    assert all(row["portability"] == "portable" for row in payload["thoughts"])


def test_a_name_reads_sensitive_on_request_and_never_block(seeded: Seeded) -> None:
    result = _run(seeded, "Ada Lovelace", "--include-sensitive")
    assert result.exit_code == 0, result.output
    assert "zqsensitive" in result.stdout
    assert "zqblock" not in result.stdout
    assert seeded.ids["blocked"] not in result.stdout


def test_a_part_of_a_name_matches_nothing(seeded: Seeded) -> None:
    result = _run(seeded, "Ada")
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "No thought names 'Ada'."


def test_the_text_format_prints_one_line_per_thought_and_says_what_was_cut(
    seeded: Seeded,
) -> None:
    result = _run(seeded, "Ada Lovelace", "--limit", "1")
    assert result.exit_code == 0, result.output
    lines = result.stdout.splitlines()
    assert len(lines) == 2
    assert seeded.ids["new"] in lines[0]
    assert "[Note] the engine runs at 40 rpm" in lines[0]
    assert lines[1] == "... 1 more; raise --limit to see them."


def test_a_withheld_tier_is_never_read(seeded: Seeded) -> None:
    config_dir = seeded.home / ".config" / "engram"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(
        "mcp:\n  withhold_bodies_for: [sensitive]\n", encoding="utf-8"
    )
    named = _run(seeded, "Ada Lovelace", "--include-sensitive", "--json")
    assert named.exit_code == 0, named.output
    assert seeded.ids["secret"] not in named.stdout
    listed = _run(seeded, "--include-sensitive", "--json")
    counts = {row["entity"]: row["thoughts"] for row in json.loads(listed.stdout)}
    assert counts["Ada Lovelace"] == 2


def test_withholding_portable_leaves_nothing(seeded: Seeded) -> None:
    config_dir = seeded.home / ".config" / "engram"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(
        "mcp:\n  withhold_bodies_for: [portable]\n", encoding="utf-8"
    )
    assert _run(seeded, "--json").stdout.strip() == "[]"
    assert json.loads(_run(seeded, "Ada Lovelace", "--json").stdout)["total"] == 0


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("   ",), "the entity name is blank"),
        (("--limit", "0"), "--limit must be between 1 and 500"),
        (("--limit", "501"), "--limit must be between 1 and 500"),
    ],
)
def test_usage_errors_exit_2(seeded: Seeded, args: tuple[str, ...], message: str) -> None:
    result = _run(seeded, *args)
    assert result.exit_code == 2
    assert message in result.stderr


def test_a_vault_with_no_index_exits_2(tmp_path: Path, user_config_home: Path) -> None:
    del user_config_home
    vault = tmp_path / "empty"
    vault.mkdir()
    config = vault / "engram.config.yaml"
    config.write_text("vault_name: primary\n", encoding="utf-8")
    result = runner.invoke(app, ["entities", "--config", str(config)])
    assert result.exit_code == 2
    assert result.stderr.startswith("engram entities: ")
    assert not (vault / ".indexes" / "engram.db").exists()


def test_every_connection_the_command_opens_refuses_writes(
    seeded: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[sqlite3.Connection] = []

    def spy(path: Path) -> sqlite3.Connection:
        conn = open_connection_readonly(path)
        opened.append(conn)
        return conn

    monkeypatch.setattr(entities_module, "open_connection_readonly", spy)
    for args in ((), ("Ada Lovelace",)):
        assert _run(seeded, *args).exit_code == 0
    assert len(opened) == 2
    db = seeded.config.parent / ".indexes" / "engram.db"
    probe = open_connection_readonly(db)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            probe.execute("DELETE FROM thoughts")
    finally:
        probe.close()


def test_block_is_never_read_even_when_nothing_is_withheld(seeded: Seeded) -> None:
    # The default withhold list already names block; an empty one must not let it through.
    config_dir = seeded.home / ".config" / "engram"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text("mcp:\n  withhold_bodies_for: []\n", encoding="utf-8")
    named = _run(seeded, "Ada Lovelace", "--include-sensitive")
    assert named.exit_code == 0, named.output
    assert "zqsensitive" in named.stdout
    assert "zqblock" not in named.stdout
    listed = _run(seeded, "--include-sensitive", "--json")
    counts = {row["entity"]: row["thoughts"] for row in json.loads(listed.stdout)}
    assert counts["Ada Lovelace"] == 3
