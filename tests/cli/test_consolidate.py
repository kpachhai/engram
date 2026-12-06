"""Tests for the ``engram consolidate`` CLI (Typer runner level)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml  # type: ignore[import-untyped]
from typer.testing import CliRunner

from engram.cli import app
from engram.utils.lock import VaultLock

runner = CliRunner()


def _args(vault: Path, *extra: str) -> list[str]:
    return ["consolidate", *extra, "--config", str(vault / "engram.config.yaml")]


_NOW = datetime(2026, 6, 9, 12, 0, 0, tzinfo=UTC)


def _setup_vault(tmp_path: Path) -> Path:
    """Vault with two exact-duplicate thoughts; targeted via explicit --config
    (the user-config path is import-time-resolved and not monkeypatchable)."""
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "engram.config.yaml").write_text(
        yaml.safe_dump(
            {
                "vault_name": "primary",
                "thoughts_dir": str(vault / "thoughts"),
            }
        )
    )

    from engram.storage.facade import VaultStorage

    storage = VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        vault_name="primary",
    )
    try:
        # Identical content -> exact-duplicate cluster needing no embeddings.
        storage.capture(content="[Lesson] duplicated wisdom", created_at=_NOW - timedelta(days=9))
        storage.capture(content="[Lesson] duplicated wisdom", created_at=_NOW - timedelta(days=1))
    finally:
        storage.close()
    return vault


def test_help_renders_and_command_registered():
    result = runner.invoke(app, ["consolidate", "--help"])
    assert result.exit_code == 0
    assert "--apply" in result.output
    assert "NOT deletion" in result.output


def test_report_mode_finds_exact_duplicates(tmp_path: Path):
    vault = _setup_vault(tmp_path)
    result = runner.invoke(app, _args(vault))
    assert result.exit_code == 0, result.output
    assert "1 actionable" in result.output
    reports = list((vault / ".indexes" / "consolidate").glob("report-*.json"))
    assert len(reports) == 1
    # Zero vault mutation: both thoughts still present.
    assert len(list((vault / "thoughts").rglob("*.md"))) == 2


def test_report_mode_without_index_refuses(tmp_path: Path):
    vault = tmp_path / "vault"
    (vault / "thoughts").mkdir(parents=True)
    (vault / "engram.config.yaml").write_text(
        yaml.safe_dump({"vault_name": "primary", "thoughts_dir": str(vault / "thoughts")})
    )
    result = runner.invoke(app, _args(vault))
    assert result.exit_code == 2
    assert "does not exist" in result.output


def test_apply_without_report_refuses(tmp_path: Path):
    vault = _setup_vault(tmp_path)
    result = runner.invoke(app, _args(vault, "--apply", "--yes"))
    assert result.exit_code == 2
    assert "no report found" in result.output


def test_apply_executes_keep_newest(tmp_path: Path):
    vault = _setup_vault(tmp_path)
    report_run = runner.invoke(app, _args(vault))
    assert report_run.exit_code == 0, report_run.output
    result = runner.invoke(app, _args(vault, "--apply", "--yes"))
    assert result.exit_code == 0, result.output
    assert "Applied 1 cluster(s)" in result.output
    assert "not a git repository" in result.output
    assert len(list((vault / "thoughts").rglob("*.md"))) == 1
    assert len(list((vault / "archive").rglob("*.md"))) == 1


def test_apply_prints_the_links_it_could_not_repoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import engram.consolidate.apply as apply_module
    from engram.consolidate.models import ApplyResult

    archived, replacement, source = "archived-id", "replacement-id", "source-id"

    def _apply_with_an_unmoved_link(*_args: object, **_kwargs: object) -> ApplyResult:
        return ApplyResult(
            report_path="report.md",
            applied=1,
            skipped=0,
            failed=0,
            id_map={archived: replacement},
            unmoved_links={archived: [source]},
        )

    vault = _setup_vault(tmp_path)
    report_run = runner.invoke(app, _args(vault))
    assert report_run.exit_code == 0, report_run.output
    monkeypatch.setattr(apply_module, "apply_report", _apply_with_an_unmoved_link)
    result = runner.invoke(app, _args(vault, "--apply", "--yes"))
    assert result.exit_code == 0, result.output
    notes = [line for line in result.output.splitlines() if archived in line]
    assert len(notes) == 1
    assert source in notes[0]
    assert replacement in notes[0]
    assert "link_thoughts" in notes[0]


def test_apply_typed_confirmation_abort(tmp_path: Path):
    vault = _setup_vault(tmp_path)
    runner.invoke(app, _args(vault))
    result = runner.invoke(app, _args(vault, "--apply"), input="nope\n")
    assert result.exit_code == 1
    assert "Aborted" in result.output
    assert len(list((vault / "thoughts").rglob("*.md"))) == 2


def test_apply_refused_while_daemon_holds_vault(tmp_path: Path):
    vault = _setup_vault(tmp_path)
    runner.invoke(app, _args(vault))
    holder = VaultLock(vault)
    holder.acquire()
    try:
        result = runner.invoke(app, _args(vault, "--apply", "--yes"))
        assert result.exit_code == 2
        assert "daemon stop" in result.output
    finally:
        holder.release()
    assert len(list((vault / "thoughts").rglob("*.md"))) == 2


def test_apply_refused_on_team_vault_shape(tmp_path: Path):
    vault = _setup_vault(tmp_path)
    runner.invoke(app, _args(vault))
    members_dir = vault / ".engram"
    members_dir.mkdir(exist_ok=True)
    (members_dir / "members.yaml").write_text("members: []\n")
    result = runner.invoke(app, _args(vault, "--apply", "--yes"))
    assert result.exit_code == 2
    assert "team-write" in result.output


def test_stale_report_partial_apply_exits_three(tmp_path: Path):
    """A thought edited between report and apply skips its proposal; the run
    signals partial application via exit code 3."""
    vault = _setup_vault(tmp_path)
    assert runner.invoke(app, _args(vault)).exit_code == 0

    from engram.storage.facade import VaultStorage

    storage = VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        vault_name="primary",
    )
    try:
        thoughts, _total = storage.list_thoughts(limit=10)
        storage.update_body(thoughts[0].id, new_content="[Lesson] edited after the report")
    finally:
        storage.close()

    result = runner.invoke(app, _args(vault, "--apply", "--yes"))
    assert result.exit_code == 3
    assert "did not apply" in result.output
    # Nothing was archived: the only proposal was skipped.
    assert not (vault / "archive").exists()


def test_listed_read_only_mirror_keeps_its_role_under_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`consolidate --apply --config <mirror>` still sees the mirror as read-only.

    The role comes from the per-user vaults: list, so an explicit config that
    dropped that list for every vault would have let --apply curate a mirror.
    """
    from engram.cli.consolidate import _vault_role
    from engram.config import loader as loader_module

    user_file = tmp_path / ".config" / "engram" / "config.yaml"
    monkeypatch.setattr(loader_module, "_USER_CONFIG_DIR", user_file.parent)
    monkeypatch.setattr(loader_module, "_USER_CONFIG_FILE", user_file)
    primary, mirror = tmp_path / "personal", tmp_path / "mirror"
    for vault in (primary, mirror):
        vault.mkdir()
    (mirror / "engram.config.yaml").write_text("vault_name: mirror\n", encoding="utf-8")
    user_file.parent.mkdir(parents=True)
    user_file.write_text(
        "vaults:\n"
        f"  - name: personal\n    path: {primary}\n    role: primary\n"
        f"  - name: mirror\n    path: {mirror}\n    role: read-only\n",
        encoding="utf-8",
    )
    config = loader_module.load_config(explicit_vault_config=mirror / "engram.config.yaml")
    assert _vault_role(config) == "read-only"


def test_supersede_and_consolidation_archive_where_doctor_looks_with_a_nested_thoughts_dir(
    tmp_path: Path,
) -> None:
    """One archive per vault, ``<vault>/archive``, whatever ``thoughts_dir`` is.

    With ``thoughts_dir: data/thoughts`` the parent of the thoughts directory is not the
    vault root; supersede once archived under ``data/archive`` while consolidation and the
    doctor's archive scan use ``<vault>/archive``.
    """
    import asyncio

    from engram.cli.serve import _init_serve_runtime
    from engram.config.loader import load_config
    from engram.diagnostics.consolidate_checks import check_archive_conflict_markers
    from engram.diagnostics.doctor import CheckStatus, DoctorReport
    from engram.mcp.tools import supersede_thought_handler
    from engram.models.mcp import SupersedeInput

    class _Embedder:
        dimension = 384

        async def aembed(self, text: str) -> list[float]:
            del text
            return [1.0] + [0.0] * 383

    vault = tmp_path / "vault"
    vault.mkdir()
    config_file = vault / "engram.config.yaml"
    config_file.write_text(
        yaml.safe_dump({"vault_name": "primary", "thoughts_dir": "data/thoughts"})
    )
    config = load_config(explicit_vault_config=config_file)
    archive = config.vault_path / "archive"

    runtime = asyncio.run(
        _init_serve_runtime(
            config=config, force=False, skip_probes=True, install_signal_handlers=False
        )
    )
    try:
        storage = runtime.storage
        old = storage.capture(content="[Decision] retry three times")
        storage.capture(content="[Lesson] duplicated wisdom", created_at=_NOW - timedelta(days=9))
        storage.capture(content="[Lesson] duplicated wisdom", created_at=_NOW - timedelta(days=1))
        superseded = asyncio.run(
            supersede_thought_handler(
                storage,
                _Embedder(),  # type: ignore[arg-type]
                payload=SupersedeInput(id=old.id, content="[Decision] retry twice"),
            )
        )
    finally:
        runtime.teardown()

    assert superseded.superseded is True, superseded.message
    assert superseded.archived_path is not None
    assert superseded.archived_path.startswith("archive/")
    superseded_file = config.vault_path / superseded.archived_path
    assert superseded_file.is_file()

    assert runner.invoke(app, ["consolidate", "--config", str(config_file)]).exit_code == 0
    applied = runner.invoke(app, ["consolidate", "--apply", "--yes", "--config", str(config_file)])
    assert applied.exit_code == 0, applied.output
    archived = sorted(archive.rglob("*.md"))
    assert len(archived) == 2
    assert superseded_file in archived
    assert not (vault / "data" / "archive").exists()

    marker = "<<<<<<< HEAD\nmine\n=======\ntheirs\n>>>>>>> origin/main\n"
    superseded_file.write_text(superseded_file.read_text() + marker, encoding="utf-8")
    report = DoctorReport()
    check_archive_conflict_markers(report, config)
    (row,) = report.checks
    assert row.status is CheckStatus.WARN
    assert superseded_file.name in (row.detail or "")
