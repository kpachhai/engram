"""Hermetic CLI smoke for ``engram harvest scan``, ``list``, ``show`` and ``apply``.

Every run sets HOME to a short temporary directory and passes ``--config`` for a temporary
vault, so no run can read a real vault, a per-user config or a real transcript. Transcripts
are the synthetic fixtures under ``tests/fixtures/harvest`` or files written here. The
claude-hook cases pin the hook contract: exit 0 on every path, nothing on stdout, and on a
failure exactly one line on stderr. ``apply`` captures through ``engram serve``, which spawns
a daemon for the temporary vault; every test that can start one stops it in teardown.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from engram.cli.harvest import HOOK_LOCK_TIMEOUT_SECONDS
from engram.harvest import scan_lock
from engram.storage.facade import VaultStorage

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "harvest" / "claude_code_session.jsonl"
CAPTURED = "[Lesson] Widgets need gaskets"
FILLER = "Q" * 30


def _engram_bin() -> str:
    binary = shutil.which("engram")
    if binary is None:
        pytest.skip("engram binary not on PATH; run `uv sync` then `uv pip install -e .`")
    return binary


def _smoke_env(home: Path) -> dict[str, str]:
    # GIT_* variables (set when the suite runs inside a git hook) would point git at this repo.
    inherited = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return {**inherited, "HOME": str(home), "COLUMNS": "200", "NO_COLOR": "1", "TERM": "dumb"}


@dataclass(frozen=True)
class SmokeVault:
    """A vault under the temporary HOME."""

    home: Path
    root: Path

    @property
    def config(self) -> Path:
        return self.root / "engram.config.yaml"

    @property
    def harvest(self) -> Path:
        return self.root / ".indexes" / "harvest"

    def reports(self) -> list[Path]:
        return sorted(self.harvest.glob("report-*.json")) if self.harvest.exists() else []


@pytest.fixture
def home() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="eng-hv-", dir="/tmp") as root:
        # Resolved, because the CLI prints resolved paths and /tmp is a symlink on macOS.
        yield Path(root).resolve()


@pytest.fixture
def vault(home: Path) -> SmokeVault:
    root = home / "vault"
    (root / "thoughts").mkdir(parents=True)
    (root / "engram.config.yaml").write_text("vault_name: primary\n", encoding="utf-8")
    return SmokeVault(home=home, root=root)


def _run(home: Path, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    # stdin is always a pipe, so a run never waits on the terminal.
    return subprocess.run(  # noqa: S603 - test-only, controlled args
        [_engram_bin(), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
        env=_smoke_env(home),
    )


def _harvest(
    vault: SmokeVault, command: str, *args: str, stdin: str = ""
) -> subprocess.CompletedProcess[str]:
    return _run(vault.home, "harvest", command, "--config", str(vault.config), *args, stdin=stdin)


def _hook_input(transcript: object) -> str:
    return json.dumps(
        {
            "transcript_path": transcript,
            "session_id": "s",
            "cwd": "/tmp",
            "hook_event_name": "SessionEnd",
            "reason": "other",
        }
    )


def _store(vault: SmokeVault, content: str) -> str:
    """Capture ``content`` into the vault's index in-process; return the stored id."""
    storage = VaultStorage(
        thoughts_dir=vault.root / "thoughts",
        index_db_path=vault.root / ".indexes" / "engram.db",
        embedding_dim=384,
        vault_name="primary",
    )
    try:
        return str(storage.capture(content=content, portability="sensitive").id)
    finally:
        storage.close()


def _report_line_path(stdout: str) -> Path:
    (line,) = [line for line in stdout.splitlines() if line.startswith("Report: ")]
    return Path(line.removeprefix("Report: "))


def _assert_silent_failure(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr.strip(), "a failure must say why on stderr"
    assert result.stderr.count("\n") == 1, f"expected one stderr line: {result.stderr!r}"
    assert result.stderr.startswith("engram harvest scan: ")


def test_harvest_commands_are_registered_with_their_options(home: Path) -> None:
    root_help = _run(home, "--help")
    assert root_help.returncode == 0
    assert "harvest" in root_help.stdout
    group = _run(home, "harvest", "--help")
    assert group.returncode == 0, group.stderr
    for command in ("scan", "propose", "list", "show", "apply"):
        assert command in group.stdout
    scan = _run(home, "harvest", "scan", "--help")
    assert scan.returncode == 0, scan.stderr
    for option in ("--format", "claude-hook", "--vault", "--config"):
        assert option in scan.stdout
    listed = _run(home, "harvest", "list", "--help")
    assert listed.returncode == 0, listed.stderr
    assert "--vault" in listed.stdout
    assert "--config" in listed.stdout
    show = _run(home, "harvest", "show", "--help")
    assert show.returncode == 0, show.stderr
    assert "--status" in show.stdout
    apply = _run(home, "harvest", "apply", "--help")
    assert apply.returncode == 0, apply.stderr
    for option in ("--accept", "--all", "--include-duplicates", "--reject", "--vault", "--config"):
        assert option in apply.stdout


def test_scan_writes_a_report_in_the_index_dir_and_prints_its_path(vault: SmokeVault) -> None:
    result = _harvest(vault, "scan", str(FIXTURE))
    assert result.returncode == 0, result.stderr
    assert "1 new proposal" in result.stdout
    assert "capture-call" in result.stdout
    assert "duplicates of stored thoughts were not checked" in result.stdout
    path = _report_line_path(result.stdout)
    assert path.parent == vault.harvest
    assert vault.reports() == [path]
    report = json.loads(path.read_text(encoding="utf-8"))
    (proposal,) = report["proposals"]
    assert proposal["content"] == CAPTURED
    assert proposal["portability"] == "sensitive"
    assert report["sources"] == [FIXTURE.name]
    assert report["skipped_lines"] == 2


def test_scanning_again_prints_zero_new_proposals(vault: SmokeVault) -> None:
    assert _harvest(vault, "scan", str(FIXTURE)).returncode == 0
    again = _harvest(vault, "scan", str(FIXTURE))
    assert again.returncode == 0, again.stderr
    assert "0 new proposals" in again.stdout
    assert "Report: " not in again.stdout
    assert len(vault.reports()) == 1


def test_json_format_prints_one_summary_object(vault: SmokeVault) -> None:
    result = _harvest(vault, "scan", str(FIXTURE), "--format", "json")
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["new_proposals"] == 1
    assert summary["by_kind"] == {"capture-call": 1}
    assert summary["duplicates_checked"] is False
    assert Path(summary["report"]) == vault.reports()[0]


def test_scan_needs_a_path_that_exists(vault: SmokeVault) -> None:
    none_given = _harvest(vault, "scan")
    assert none_given.returncode == 2
    assert "PATH" in none_given.stderr
    missing = _harvest(vault, "scan", str(vault.home / "nope.jsonl"))
    assert missing.returncode == 2
    assert "nope.jsonl" in missing.stderr
    assert vault.reports() == []
    unknown = _harvest(vault, "scan", "--bogus", str(FIXTURE))
    assert unknown.returncode == 2


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into a read-only directory")
def test_scan_with_an_unwritable_harvest_dir_prints_one_line_and_exits_2(
    vault: SmokeVault,
) -> None:
    vault.harvest.mkdir(parents=True)
    vault.harvest.chmod(0o500)
    try:
        result = _harvest(vault, "scan", str(FIXTURE))
    finally:
        vault.harvest.chmod(0o700)
    assert result.returncode == 2, result.stdout + result.stderr
    assert result.stdout == ""
    assert result.stderr.count("\n") == 1, result.stderr
    assert result.stderr.startswith("engram harvest scan: ")
    assert "Traceback" not in result.stderr
    assert vault.reports() == []


# === claude-hook format ===


def test_claude_hook_without_an_index_scans_silently(vault: SmokeVault) -> None:
    assert not (vault.root / ".indexes" / "engram.db").exists()
    result = _harvest(vault, "scan", "--format", "claude-hook", stdin=_hook_input(str(FIXTURE)))
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    # A missing index is not an error: text format says so, hook format stays silent.
    assert result.stderr == ""
    (path,) = vault.reports()
    assert json.loads(path.read_text(encoding="utf-8"))["proposals"][0]["content"] == CAPTURED


def test_claude_hook_marks_a_proposal_already_in_the_index(vault: SmokeVault) -> None:
    stored_id = _store(vault, CAPTURED)
    result = _harvest(vault, "scan", "--format", "claude-hook", stdin=_hook_input(str(FIXTURE)))
    assert result.returncode == 0, result.stderr
    assert (result.stdout, result.stderr) == ("", "")
    (path,) = vault.reports()
    (proposal,) = json.loads(path.read_text(encoding="utf-8"))["proposals"]
    assert proposal["duplicate_of"] == stored_id


def test_claude_hook_reports_a_transcript_it_cannot_read(vault: SmokeVault) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads a file whatever its mode")
    locked = vault.home / "locked.jsonl"
    shutil.copyfile(FIXTURE, locked)
    locked.chmod(0)
    try:
        result = _harvest(vault, "scan", "--format", "claude-hook", stdin=_hook_input(str(locked)))
    finally:
        locked.chmod(0o600)
    _assert_silent_failure(result)
    assert "locked.jsonl" in result.stderr
    assert vault.reports() == []


@pytest.mark.parametrize(
    "stdin",
    [
        "not json",
        "",
        "[1, 2]",
        json.dumps({"session_id": "s", "hook_event_name": "SessionEnd"}),
        _hook_input(5),
        _hook_input("/tmp/eng-hv-no-such-dir/none.jsonl"),
    ],
)
def test_claude_hook_failures_exit_zero_with_one_stderr_line(vault: SmokeVault, stdin: str) -> None:
    _assert_silent_failure(_harvest(vault, "scan", "--format", "claude-hook", stdin=stdin))
    assert vault.reports() == []


@pytest.mark.parametrize(
    "args",
    [
        ("--format", "claude-hook", "--bogus"),
        ("--bogus", "--format=claude-hook"),
        ("--format", "claude-hook", "--vault"),
    ],
)
def test_claude_hook_usage_errors_exit_zero(vault: SmokeVault, args: tuple[str, ...]) -> None:
    _assert_silent_failure(_harvest(vault, "scan", *args, stdin=_hook_input(str(FIXTURE))))


def test_claude_hook_survives_an_unreadable_scan_state(vault: SmokeVault) -> None:
    vault.harvest.mkdir(parents=True)
    (vault.harvest / "scanned.json").write_text("{broken", encoding="utf-8")
    result = _harvest(vault, "scan", "--format", "claude-hook", stdin=_hook_input(str(FIXTURE)))
    _assert_silent_failure(result)
    assert "scanned.json" in result.stderr


def test_claude_hook_gives_up_on_a_held_scan_lock_within_its_bound(vault: SmokeVault) -> None:
    with scan_lock(vault.root / ".indexes", timeout=0.0):
        started = time.monotonic()
        result = _harvest(vault, "scan", "--format", "claude-hook", stdin=_hook_input(str(FIXTURE)))
        elapsed = time.monotonic() - started
    _assert_silent_failure(result)
    assert "another harvest scan is running" in result.stderr
    assert HOOK_LOCK_TIMEOUT_SECONDS <= elapsed < HOOK_LOCK_TIMEOUT_SECONDS + 10
    assert vault.reports() == []


def test_claude_hook_refuses_path_arguments(vault: SmokeVault) -> None:
    result = _harvest(
        vault, "scan", "--format", "claude-hook", str(FIXTURE), stdin=_hook_input(str(FIXTURE))
    )
    _assert_silent_failure(result)
    assert vault.reports() == []


# === list and show ===


def test_list_and_show_print_the_report(vault: SmokeVault) -> None:
    scanned = _harvest(vault, "scan", str(FIXTURE))
    assert scanned.returncode == 0, scanned.stderr
    path = _report_line_path(scanned.stdout)
    report = json.loads(path.read_text(encoding="utf-8"))
    report_id = report["report_id"]
    proposal_id = report["proposals"][0]["proposal_id"]

    listed = _harvest(vault, "list")
    assert listed.returncode == 0, listed.stderr
    (row,) = [line for line in listed.stdout.splitlines() if report_id in line]
    for count in ("pending 1", "applied 0", "rejected 0", "duplicates 0"):
        assert count in row

    shown = _harvest(vault, "show", report_id)
    assert shown.returncode == 0, shown.stderr
    (header,) = [line for line in shown.stdout.splitlines() if line.startswith(proposal_id)]
    for field in ("capture-call", "Lesson", "sensitive", "pending"):
        assert field in header
    assert CAPTURED in shown.stdout

    by_path = _run(vault.home, "harvest", "show", str(path))
    assert by_path.returncode == 0, by_path.stderr
    assert proposal_id in by_path.stdout

    applied_only = _harvest(vault, "show", report_id, "--status", "applied")
    assert applied_only.returncode == 0, applied_only.stderr
    assert proposal_id not in applied_only.stdout
    assert "No proposals with status applied" in applied_only.stdout


def test_list_without_reports_says_so(vault: SmokeVault) -> None:
    result = _harvest(vault, "list")
    assert result.returncode == 0, result.stderr
    assert "No harvest reports" in result.stdout


def test_show_names_an_unknown_report(vault: SmokeVault) -> None:
    result = _harvest(vault, "show", "20260101T000000000000Z-0000")
    assert result.returncode == 2
    assert "not found" in result.stderr


# === duplicates, redaction and where the state lives ===


def test_a_proposal_already_in_the_vault_is_marked_duplicate(vault: SmokeVault) -> None:
    stored_id = _store(vault, CAPTURED)
    result = _harvest(vault, "scan", str(FIXTURE))
    assert result.returncode == 0, result.stderr
    assert "1 duplicate of a stored thought" in result.stdout
    assert "not checked" not in result.stdout
    report = json.loads(_report_line_path(result.stdout).read_text(encoding="utf-8"))
    assert report["proposals"][0]["duplicate_of"] == stored_id


def test_secrets_never_reach_the_report(vault: SmokeVault) -> None:
    secret = f"sk-ant-{FILLER}"
    record = {
        "type": "user",
        "uuid": "u-1",
        "sessionId": "sess-secret",
        "timestamp": "2026-01-02T03:04:05.000Z",
        "message": {"role": "user", "content": f"[Lesson] the staging key is {secret} for now"},
    }
    transcript = vault.home / "secret.jsonl"
    transcript.write_text(json.dumps(record) + "\n", encoding="utf-8")
    result = _harvest(vault, "scan", str(transcript))
    assert result.returncode == 0, result.stderr
    assert "1 with redactions" in result.stdout
    assert FILLER not in result.stdout
    text = _report_line_path(result.stdout).read_text(encoding="utf-8")
    assert FILLER not in text
    assert "[REDACTED:anthropic]" in text
    shown = _harvest(vault, "show", str(_report_line_path(result.stdout)))
    assert FILLER not in shown.stdout


def test_the_report_and_scan_state_are_gitignored_in_an_initialised_vault(home: Path) -> None:
    root = home / "initialised"
    init = _run(home, "init", str(root))
    assert init.returncode == 0, init.stderr
    git = shutil.which("git")
    if git is None:
        pytest.skip("git not on PATH")
    env = _smoke_env(home)
    subprocess.run([git, "init", "-q", str(root)], check=True, env=env)  # noqa: S603
    result = _run(
        home, "harvest", "scan", "--config", str(root / "engram.config.yaml"), str(FIXTURE)
    )
    assert result.returncode == 0, result.stderr
    report = _report_line_path(result.stdout)
    for path in (report, root / ".indexes" / "harvest" / "scanned.json"):
        assert path.is_file()
        ignored = subprocess.run(  # noqa: S603
            [git, "-C", str(root), "check-ignore", "-q", str(path)], check=False, env=env
        )
        assert ignored.returncode == 0, f"{path} is not gitignored"


# === apply ===

APPLY_CONFIG = "vault_name: primary\nsync:\n  disabled: true\n  auto_pull_on_startup: false\n"


@pytest.fixture
def served_vault(vault: SmokeVault) -> Iterator[SmokeVault]:
    """The vault with sync off; any daemon an apply spawned for it is stopped afterwards."""
    vault.config.write_text(APPLY_CONFIG, encoding="utf-8")
    try:
        yield vault
    finally:
        _run(
            vault.home,
            "daemon",
            "stop",
            "--force",
            "--timeout",
            "15",
            "--config",
            str(vault.config),
        )
        state = vault.root / ".indexes" / "engram.state.json"
        deadline = time.monotonic() + 5.0
        while state.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        assert not state.exists(), "a daemon spawned by apply is still running"


def _scanned_report(vault: SmokeVault) -> tuple[Path, dict[str, object]]:
    scanned = _harvest(vault, "scan", str(FIXTURE))
    assert scanned.returncode == 0, scanned.stderr
    path = _report_line_path(scanned.stdout)
    return path, json.loads(path.read_text(encoding="utf-8"))


def _proposal_rows(path: Path) -> list[dict[str, object]]:
    rows = json.loads(path.read_text(encoding="utf-8"))["proposals"]
    assert isinstance(rows, list)
    return rows


def test_apply_names_an_unknown_id_and_captures_nothing(vault: SmokeVault) -> None:
    path, report = _scanned_report(vault)
    before = path.read_bytes()
    unknown = "ffffffffffffffff"
    result = _harvest(vault, "apply", str(report["report_id"]), "--accept", unknown)
    assert result.returncode == 2, result.stdout
    assert unknown in result.stderr
    assert result.stderr.count("\n") == 1
    assert path.read_bytes() == before
    assert not (vault.root / ".indexes" / "engram.state.json").exists()


def test_apply_needs_accept_all_or_reject(vault: SmokeVault) -> None:
    path, report = _scanned_report(vault)
    before = path.read_bytes()
    result = _harvest(vault, "apply", str(report["report_id"]))
    assert result.returncode == 2
    assert "--accept" in result.stderr
    assert path.read_bytes() == before


def test_apply_reject_only_marks_the_report_and_starts_no_server(vault: SmokeVault) -> None:
    path, report = _scanned_report(vault)
    (proposal,) = _proposal_rows(path)
    result = _harvest(
        vault, "apply", str(report["report_id"]), "--reject", str(proposal["proposal_id"])
    )
    assert result.returncode == 0, result.stderr
    assert "rejected" in result.stdout
    assert _proposal_rows(path)[0]["status"] == "rejected"
    assert not (vault.root / ".indexes" / "engram.state.json").exists()


@pytest.mark.e2e
def test_apply_without_a_daemon_to_reach_fails_each_proposal(served_vault: SmokeVault) -> None:
    served_vault.config.write_text(
        APPLY_CONFIG + "daemon:\n  auto_spawn: false\n", encoding="utf-8"
    )
    path, report = _scanned_report(served_vault)
    result = _harvest(served_vault, "apply", str(report["report_id"]), "--all")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "engram daemon start" in result.stdout
    assert "failed 1" in result.stdout.lower()
    (proposal,) = _proposal_rows(path)
    assert proposal["status"] == "failed"
    assert proposal["applied_id"] is None
    assert "engram daemon start" in str(proposal["error"])


# The daemon embeds each capture with the real FastEmbed model, which a cold machine
# downloads first; CI deselects integration tests for that reason.
@pytest.mark.integration
@pytest.mark.e2e
def test_apply_captures_through_engram_serve_and_a_rerun_skips(served_vault: SmokeVault) -> None:
    path, report = _scanned_report(served_vault)
    report_id = str(report["report_id"])
    result = _harvest(served_vault, "apply", report_id, "--all")
    assert result.returncode == 0, result.stdout + result.stderr
    (proposal,) = _proposal_rows(path)
    assert proposal["status"] == "applied", proposal
    thought_id = str(proposal["applied_id"])
    assert thought_id in result.stdout
    (stored,) = [
        md
        for md in (served_vault.root / "thoughts").rglob("*.md")
        if CAPTURED in md.read_text(encoding="utf-8")
    ]
    text = stored.read_text(encoding="utf-8")
    assert thought_id in text
    assert "source: harvest" in text
    assert "harvested" in text
    assert "portability: sensitive" in text

    again = _harvest(served_vault, "apply", report_id, "--all")
    assert again.returncode == 0, again.stdout + again.stderr
    assert "already applied" in again.stdout
    assert _proposal_rows(path)[0]["applied_id"] == thought_id
