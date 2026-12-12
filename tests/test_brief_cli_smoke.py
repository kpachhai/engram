"""Hermetic CLI smoke for ``engram brief`` against the installed binary.

Every run sets HOME to a short temporary directory and passes ``--config`` for a temporary
vault, so no run can read a real vault or per-user config. The claude-hook cases pin the hook
contract: one JSON object on stdout when the brief has an item and nothing otherwise, and on
every failure exit 0 with nothing on stdout and exactly one line on stderr.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from engram.models.frontmatter import Portability
from engram.storage.facade import VaultStorage
from tests.conftest import write_harvest_report

_DIM = 384
_HEADER = "Memory brief from engram:"
_PORTABLE_TEXT = "answer in short plain sentences"
_SENSITIVE_MARKER = "zqsensitivemarker"
_BLOCK_MARKER = "zqblockmarker"


def _engram_bin() -> str:
    binary = shutil.which("engram")
    if binary is None:
        pytest.skip("engram binary not on PATH; run `uv sync` then `uv pip install -e .`")
    return binary


def _smoke_env(home: Path) -> dict[str, str]:
    # GIT_* variables (set when the suite runs inside a git hook) would point git at this repo.
    inherited = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    return {**inherited, "HOME": str(home), "COLUMNS": "200", "NO_COLOR": "1", "TERM": "dumb"}


def _vec(slot: int) -> list[float]:
    vec = [0.0] * _DIM
    vec[slot % _DIM] = 1.0
    return vec


@dataclass(frozen=True)
class SmokeVault:
    """A vault under the temporary HOME, and the ids of the thoughts seeded into it."""

    home: Path
    root: Path
    ids: dict[str, str]

    @property
    def config(self) -> Path:
        return self.root / "engram.config.yaml"

    @property
    def db(self) -> Path:
        return self.root / ".indexes" / "engram.db"


def _make_vault(home: Path, name: str = "vault") -> SmokeVault:
    root = home / name
    (root / "thoughts").mkdir(parents=True)
    (root / "engram.config.yaml").write_text("vault_name: primary\n", encoding="utf-8")
    return SmokeVault(home=home, root=root, ids={})


def _seed(vault: SmokeVault, thoughts: dict[str, tuple[str, Portability]]) -> SmokeVault:
    """Capture ``{key: (content, portability)}``, each with an embedding, through the facade."""
    storage = VaultStorage(
        thoughts_dir=vault.root / "thoughts",
        index_db_path=vault.db,
        embedding_dim=_DIM,
        vault_name="primary",
    )
    ids: dict[str, str] = {}
    try:
        for slot, (key, (content, portability)) in enumerate(thoughts.items()):
            thought = storage.capture(
                content=content, portability=portability, embedding=_vec(slot)
            )
            ids[key] = str(thought.id)
    finally:
        storage.close()
    return SmokeVault(home=vault.home, root=vault.root, ids=ids)


@pytest.fixture
def home() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="eng-brief-", dir="/tmp") as root:
        yield Path(root)


@pytest.fixture
def seeded(home: Path) -> SmokeVault:
    """One Style thought per portability tier: only the portable one is in a default brief."""
    return _seed(
        _make_vault(home),
        {
            "portable": (f"[Style] {_PORTABLE_TEXT}", "portable"),
            "sensitive": (f"[Style] {_SENSITIVE_MARKER} keeps names out", "sensitive"),
            "block": (f"[Style] {_BLOCK_MARKER} never leaves this machine", "block"),
        },
    )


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


def _brief(vault: SmokeVault, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return _run(vault.home, "brief", "--config", str(vault.config), *args, stdin=stdin)


def _hook_input(cwd: Path) -> str:
    return json.dumps(
        {
            "cwd": str(cwd),
            "source": "startup",
            "session_id": "x",
            "transcript_path": "/nonexistent",
            "hook_event_name": "SessionStart",
        }
    )


def _hook(
    vault: SmokeVault, *args: str, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    stdin = _hook_input(cwd if cwd is not None else vault.home)
    return _brief(vault, "--format", "claude-hook", *args, stdin=stdin)


def _hook_context(result: subprocess.CompletedProcess[str]) -> str:
    """The additionalContext of the one JSON object a successful hook run prints."""
    assert result.returncode == 0, result.stderr
    assert result.stdout.endswith("}\n")
    assert result.stdout.count("\n") == 1, "the hook printed more than one line"
    payload: dict[str, Any] = json.loads(result.stdout)
    assert list(payload) == ["hookSpecificOutput"]
    inner = payload["hookSpecificOutput"]
    assert sorted(inner) == ["additionalContext", "hookEventName"]
    assert inner["hookEventName"] == "SessionStart"
    context: str = inner["additionalContext"]
    return context


def _assert_silent_failure(result: subprocess.CompletedProcess[str]) -> None:
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr.strip(), "a failure must say why on stderr"
    assert result.stderr.count("\n") == 1, f"expected one stderr line: {result.stderr!r}"
    assert result.stderr.startswith("engram brief: ")


def test_brief_is_registered_and_documents_its_formats(home: Path) -> None:
    root_help = _run(home, "--help")
    assert root_help.returncode == 0
    assert "brief" in root_help.stdout
    result = _run(home, "brief", "--help")
    assert result.returncode == 0, result.stderr
    for option in ("--query", "--max-chars", "--include-sensitive", "--format", "--vault"):
        assert option in result.stdout
    assert "claude-hook" in result.stdout


def test_text_format_prints_the_header_and_the_portable_thought(seeded: SmokeVault) -> None:
    result = _brief(seeded, "--format", "text")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(_HEADER)
    assert "## Core" in result.stdout
    assert _PORTABLE_TEXT in result.stdout
    assert result.stderr == ""


def test_text_is_the_default_format(seeded: SmokeVault) -> None:
    result = _brief(seeded)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith(_HEADER)


def test_json_format_carries_the_get_context_fields(seeded: SmokeVault) -> None:
    result = _brief(seeded, "--format", "json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert sorted(payload) == ["included_ids", "omitted", "sections", "text"]
    assert payload["text"].startswith(_HEADER)
    assert payload["included_ids"] == [seeded.ids["portable"]]
    assert payload["sections"] == [{"title": "Core", "ids": [seeded.ids["portable"]]}]
    assert payload["omitted"] == 0


def test_claude_hook_prints_one_session_start_object(seeded: SmokeVault) -> None:
    result = _hook(seeded)
    context = _hook_context(result)
    assert context.startswith(_HEADER)
    assert _PORTABLE_TEXT in context
    assert result.stderr == ""


@pytest.mark.parametrize("output_format", ["text", "json", "claude-hook"])
def test_block_never_appears_and_sensitive_only_on_request(
    seeded: SmokeVault, output_format: str
) -> None:
    stdin = _hook_input(seeded.home)
    default = _brief(seeded, "--format", output_format, stdin=stdin)
    with_sensitive = _brief(seeded, "--format", output_format, "--include-sensitive", stdin=stdin)
    for result in (default, with_sensitive):
        assert result.returncode == 0, result.stderr
        assert _PORTABLE_TEXT in result.stdout
        assert _BLOCK_MARKER not in result.stdout
        # Ids share their leading timestamp digits, so only a full id identifies a thought.
        assert seeded.ids["block"] not in result.stdout
    assert _SENSITIVE_MARKER not in default.stdout
    assert seeded.ids["sensitive"] not in default.stdout
    assert _SENSITIVE_MARKER in with_sensitive.stdout
    if output_format == "json":
        included = json.loads(with_sensitive.stdout)["included_ids"]
        assert sorted(included) == sorted([seeded.ids["portable"], seeded.ids["sensitive"]])


@pytest.mark.parametrize(
    "stdin",
    [
        "not json",
        "",
        json.dumps({"source": "startup", "hook_event_name": "SessionStart"}),
        json.dumps(["cwd", "/tmp"]),
        json.dumps({"cwd": 7, "source": "startup"}),
        json.dumps({"cwd": "  ", "source": "startup"}),
    ],
    ids=["not-json", "empty", "no-cwd", "not-an-object", "cwd-not-a-string", "cwd-blank"],
)
def test_claude_hook_with_bad_stdin_exits_zero_silently(seeded: SmokeVault, stdin: str) -> None:
    _assert_silent_failure(_brief(seeded, "--format", "claude-hook", stdin=stdin))


def test_a_vault_with_no_index(home: Path) -> None:
    vault = _make_vault(home)
    _assert_silent_failure(_hook(vault))
    text = _brief(vault, "--format", "text")
    assert text.returncode == 2
    assert text.stdout == ""
    assert "index database does not exist" in text.stderr


def test_a_config_path_that_does_not_exist(home: Path) -> None:
    missing = SmokeVault(home=home, root=home / "absent", ids={})
    _assert_silent_failure(_hook(missing))
    json_run = _brief(missing, "--format", "json")
    assert json_run.returncode == 2
    assert json_run.stdout == ""
    assert "does not exist" in json_run.stderr


def test_an_invalid_per_user_config_is_one_stderr_line_in_hook_format(
    seeded: SmokeVault,
) -> None:
    config_dir = seeded.home / ".config" / "engram"
    config_dir.mkdir(parents=True)
    # Two invalid fields give a multi-line validation message; the hook still prints one line.
    (config_dir / "config.yaml").write_text(
        "brief:\n  max_chars: 10\n  per_item_chars: 1\n", encoding="utf-8"
    )
    _assert_silent_failure(_hook(seeded))
    text = _brief(seeded, "--format", "text")
    assert text.returncode == 2
    assert "per-user config" in text.stderr


@pytest.mark.parametrize(
    "args",
    [("--max-chars", "abc"), ("--bogus",), ("--max-chars",)],
    ids=["max-chars-not-an-integer", "unknown-option", "max-chars-without-a-value"],
)
def test_claude_hook_with_a_bad_command_line_exits_zero_silently(
    seeded: SmokeVault, args: tuple[str, ...]
) -> None:
    result = _hook(seeded, *args)
    _assert_silent_failure(result)
    assert args[0] in result.stderr, "the line should name the option at fault"


def test_the_hook_format_is_recognised_in_either_spelling_and_position(
    seeded: SmokeVault,
) -> None:
    stdin = _hook_input(seeded.home)
    _assert_silent_failure(
        _brief(seeded, "--format=claude-hook", "--max-chars", "abc", stdin=stdin)
    )
    _assert_silent_failure(_brief(seeded, "--bogus", "--format", "claude-hook", stdin=stdin))


def test_a_bad_command_line_in_text_format_still_exits_2(seeded: SmokeVault) -> None:
    result = _brief(seeded, "--format", "text", "--max-chars", "abc")
    assert result.returncode == 2
    assert result.stdout == ""
    assert "abc" in result.stderr


@pytest.mark.parametrize("max_chars", ["499", "50001"])
def test_an_out_of_range_max_chars(seeded: SmokeVault, max_chars: str) -> None:
    _assert_silent_failure(_hook(seeded, "--max-chars", max_chars))
    for output_format in ("text", "json"):
        result = _brief(seeded, "--format", output_format, "--max-chars", max_chars)
        assert result.returncode == 2, result.stdout
        assert result.stdout == ""
        assert "--max-chars" in result.stderr


def test_an_empty_vault(home: Path) -> None:
    vault = _seed(_make_vault(home), {})
    hook = _hook(vault)
    assert (hook.returncode, hook.stdout, hook.stderr) == (0, "", "")
    text = _brief(vault, "--format", "text")
    assert text.returncode == 0, text.stderr
    assert text.stdout.startswith(f"{_HEADER} 0 thoughts")


def _assert_quiet_about_the_query(result: subprocess.CompletedProcess[str], query: str) -> None:
    """At most the one keyword-search warning on stderr, and never the query in it."""
    assert result.stderr.count("\n") <= 1, f"expected at most one stderr line: {result.stderr!r}"
    assert query not in result.stderr


@pytest.mark.skipif(
    os.geteuid() == 0, reason="root writes through mode 0444, so this proves nothing"
)
def test_the_cli_opens_the_index_read_only(seeded: SmokeVault) -> None:
    # A writable open fails on a write-protected index file; a read-only open does not.
    seeded.db.chmod(0o444)
    try:
        result = _brief(seeded, "--format", "text")
    finally:
        seeded.db.chmod(0o644)
    assert result.returncode == 0, result.stderr
    assert _PORTABLE_TEXT in result.stdout


def test_claude_hook_queries_by_the_git_top_level_directory_name(home: Path) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git not on PATH")
    project = home / "zqproject"
    nested = project / "src" / "deep"
    nested.mkdir(parents=True)
    subprocess.run(  # noqa: S603 - test-only, controlled args
        [git, "init", "-q", str(project)],
        check=True,
        capture_output=True,
        env=_smoke_env(home),
        timeout=30.0,
    )
    vault = _seed(
        _make_vault(home),
        {
            "project": ("[Note] zqproject release checklist", "portable"),
            "deep": ("[Note] the deep folder holds fixtures", "portable"),
        },
    )
    context = _hook_context(_hook(vault, cwd=nested))
    assert "zqproject release checklist" in context
    assert "deep folder" not in context


def test_claude_hook_outside_git_queries_by_the_directory_name(home: Path) -> None:
    loose = home / "zqloose"
    loose.mkdir()
    vault = _seed(
        _make_vault(home),
        {
            "loose": ("[Note] zqloose scratch notes", "portable"),
            "other": ("[Note] zqother scratch notes", "portable"),
        },
    )
    context = _hook_context(_hook(vault, cwd=loose))
    assert "zqloose scratch notes" in context
    assert "zqother" not in context
    explicit = _hook_context(_hook(vault, "--query", "zqother", cwd=loose))
    assert "zqother scratch notes" in explicit
    assert "zqloose" not in explicit


def test_claude_hook_caps_the_budget_below_the_hook_string_limit(home: Path) -> None:
    filler = " ".join(f"word{index}" for index in range(90))
    thoughts: dict[str, tuple[str, Portability]] = {}
    for prefix, count in (
        ("Style", 3),
        ("Workflow", 3),
        ("Domain", 3),
        ("Action Item", 6),
        ("Decision", 8),
        ("Note", 6),
    ):
        for index in range(count):
            thoughts[f"{prefix}-{index}"] = (f"[{prefix}] zqbulk {index} {filler}", "portable")
    vault = _seed(_make_vault(home), thoughts)
    bulk = home / "zqbulk"
    bulk.mkdir()

    hook_context = _hook_context(_hook(vault, "--max-chars", "50000", cwd=bulk))
    text = _brief(vault, "--format", "text", "--max-chars", "50000", "--query", "zqbulk")

    assert text.returncode == 0, text.stderr
    assert len(text.stdout.rstrip("\n")) > 9000, "the vault is too small to reach the hook cap"
    assert 6000 < len(hook_context) <= 9000


_PENDING_LINE = "Pending harvest proposals: {} (review with: engram harvest list)"


def test_pending_harvest_proposals_add_a_header_line_in_text_and_json(
    seeded: SmokeVault,
) -> None:
    plain = _brief(seeded, "--format", "text")
    assert plain.returncode == 0, plain.stderr
    write_harvest_report(seeded.root / ".indexes", pending=2, duplicates=1)
    text = _brief(seeded, "--format", "text")
    assert text.returncode == 0, text.stderr
    lines = text.stdout.splitlines()
    assert lines[1] == _PENDING_LINE.format(2)
    assert "\n".join([lines[0], *lines[2:]]) + "\n" == plain.stdout
    as_json = _brief(seeded, "--format", "json")
    assert as_json.returncode == 0, as_json.stderr
    payload = json.loads(as_json.stdout)
    assert sorted(payload) == ["included_ids", "omitted", "sections", "text"]
    assert payload["text"].splitlines()[1] == _PENDING_LINE.format(2)
    assert _PENDING_LINE.format(2) in _hook_context(_hook(seeded))


def test_an_empty_vault_with_pending_proposals_prints_nothing_as_a_hook(home: Path) -> None:
    vault = _seed(_make_vault(home), {})
    write_harvest_report(vault.root / ".indexes", pending=3)
    hook = _hook(vault)
    assert (hook.returncode, hook.stdout, hook.stderr) == (0, "", "")
    text = _brief(vault, "--format", "text")
    assert text.returncode == 0, text.stderr
    assert text.stdout.splitlines()[1] == _PENDING_LINE.format(3)


def test_an_unreadable_harvest_report_does_not_fail_the_brief(seeded: SmokeVault) -> None:
    write_harvest_report(seeded.root / ".indexes", pending=1)
    broken = seeded.root / ".indexes" / "harvest" / "report-20260304T050608000000Z-beef.json"
    broken.write_text('{"proposals": [{"content": "zqharvestsecret"}]}', encoding="utf-8")
    for output_format in ("text", "json"):
        result = _brief(seeded, "--format", output_format)
        assert result.returncode == 0, result.stderr
        assert _PENDING_LINE.format(1) in result.stdout
        assert "zqharvestsecret" not in result.stdout + result.stderr
    hook = _hook(seeded)
    assert _PENDING_LINE.format(1) in _hook_context(hook)
    assert "zqharvestsecret" not in hook.stderr


def test_reports_scanned_for_another_vault_name_are_not_counted(seeded: SmokeVault) -> None:
    write_harvest_report(seeded.root / ".indexes", pending=4, vault="renamed-away")
    write_harvest_report(seeded.root / ".indexes", pending=1)
    result = _brief(seeded, "--format", "text")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[1] == _PENDING_LINE.format(1)


# --- the per-user mcp.withhold_bodies_for block ---------------------------------------------


def _write_user_config(vault: SmokeVault, content: str) -> None:
    config_dir = vault.home / ".config" / "engram"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yaml").write_text(content, encoding="utf-8")


def _run_format(vault: SmokeVault, output_format: str) -> subprocess.CompletedProcess[str]:
    stdin = _hook_input(vault.home) if output_format == "claude-hook" else ""
    return _brief(vault, "--format", output_format, "--include-sensitive", stdin=stdin)


_FORMATS = ["text", "json", "claude-hook"]


@pytest.mark.parametrize("output_format", _FORMATS)
def test_a_withheld_tier_is_left_out_of_every_brief_format(
    seeded: SmokeVault, output_format: str
) -> None:
    shown = _run_format(seeded, output_format)
    assert _SENSITIVE_MARKER in shown.stdout
    _write_user_config(seeded, "mcp:\n  withhold_bodies_for: [sensitive]\n")
    result = _run_format(seeded, output_format)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert _PORTABLE_TEXT in result.stdout
    assert _SENSITIVE_MARKER not in result.stdout
    assert seeded.ids["sensitive"] not in result.stdout
    assert _BLOCK_MARKER not in result.stdout


@pytest.mark.parametrize("output_format", _FORMATS)
def test_withholding_portable_leaves_no_thought_in_any_brief_format(
    seeded: SmokeVault, output_format: str
) -> None:
    _write_user_config(seeded, "mcp:\n  withhold_bodies_for: [portable]\n")
    result = _run_format(seeded, output_format)
    assert result.returncode == 0, result.stderr
    for text in (_PORTABLE_TEXT, _SENSITIVE_MARKER, _BLOCK_MARKER):
        assert text not in result.stdout
    if output_format == "claude-hook":
        assert result.stdout == ""
    elif output_format == "json":
        assert json.loads(result.stdout)["included_ids"] == []
    else:
        assert result.stdout.startswith(f"{_HEADER} 0 thoughts")


@pytest.mark.parametrize("output_format", _FORMATS)
def test_an_empty_withhold_list_prints_the_same_brief_as_no_mcp_block(
    seeded: SmokeVault, output_format: str
) -> None:
    before = _run_format(seeded, output_format)
    _write_user_config(seeded, "mcp:\n  withhold_bodies_for: []\n")
    after = _run_format(seeded, output_format)
    assert (after.returncode, after.stdout, after.stderr) == (
        before.returncode,
        before.stdout,
        before.stderr,
    )
    assert _SENSITIVE_MARKER in after.stdout
