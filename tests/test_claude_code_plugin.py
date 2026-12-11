"""The Claude Code plugin in ``integrations/claude-code``: its manifests, and its scripts.

The plugin wraps the engram command and adds nothing of its own, so these tests hold two
things: the manifests point at scripts that exist, and each script refuses loudly, never
silently, when engram cannot be run. The scripts run here against a stub engram and, once,
against the installed one.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from itertools import chain
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "integrations" / "claude-code"
SCRIPTS = PLUGIN / "scripts"
# Directories with the tools the scripts use and, on any machine this suite runs on, no engram.
SYSTEM_PATH = "/usr/bin:/bin"


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _script(command: str) -> Path:
    """The script a manifest command names, its placeholder resolved to the plugin root."""
    name = command.strip('"').replace("${CLAUDE_PLUGIN_ROOT}", str(PLUGIN))
    return Path(name)


def _run(
    script: str,
    *args: str,
    stdin: str = '{"cwd": "/tmp"}',
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    full_env = {"PATH": SYSTEM_PATH, "HOME": "/nonexistent", **(env or {})}
    return subprocess.run(  # noqa: S603 - a fixed script of this repo
        [str(SCRIPTS / script), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=full_env,
        timeout=60,
        check=False,
    )


def _stub(tmp_path: Path, body: str) -> Path:
    """An executable engram stand-in that records its arguments and runs ``body``."""
    stub = tmp_path / "engram"
    stub.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$@" > "{tmp_path / "args"}"\n{body}\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return stub


def _args(tmp_path: Path) -> list[str]:
    return (tmp_path / "args").read_text(encoding="utf-8").splitlines()


@pytest.fixture(autouse=True)
def _no_engram_on_the_system_path() -> None:
    assert shutil.which("engram", path=SYSTEM_PATH) is None


# --- manifests ------------------------------------------------------------------------


def test_the_plugin_version_is_the_package_version() -> None:
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    manifest = _json(PLUGIN / ".claude-plugin" / "plugin.json")
    assert manifest["name"] == "engram"
    assert manifest["version"] == pyproject["project"]["version"]
    assert manifest["network"] == {"hosts": []}


def test_the_marketplace_lists_the_plugin_directory() -> None:
    marketplace = _json(REPO / ".claude-plugin" / "marketplace.json")
    (entry,) = marketplace["plugins"]
    assert entry["name"] == "engram"
    assert (REPO / entry["source"] / ".claude-plugin" / "plugin.json").is_file()


def test_every_hook_and_the_server_run_an_executable_script_of_the_plugin() -> None:
    hooks = _json(PLUGIN / "hooks" / "hooks.json")["hooks"]
    commands = {
        event: [hook["command"] for group in groups for hook in group["hooks"]]
        for event, groups in hooks.items()
    }
    assert set(commands) == {"SessionStart"}
    server = _json(PLUGIN / ".mcp.json")["mcpServers"]["engram"]["command"]
    for command in [*chain.from_iterable(commands.values()), server]:
        script = _script(command)
        assert script.parent == SCRIPTS, command
        assert script.is_file(), command
        assert os.access(script, os.X_OK), command
    assert {_script(c).name for c in commands["SessionStart"]} == {"engram-brief-hook"}


def test_the_hook_timeouts_leave_room_for_the_commands_own_limits() -> None:
    hooks = _json(PLUGIN / "hooks" / "hooks.json")["hooks"]
    timeouts = {
        event: {hook["timeout"] for group in groups for hook in group["hooks"]}
        for event, groups in hooks.items()
    }
    assert timeouts == {"SessionStart": {10}}


def test_the_plugin_does_not_harvest_by_default() -> None:
    hooks_file = _json(PLUGIN / "hooks" / "hooks.json")
    commands = [
        hook["command"]
        for groups in hooks_file["hooks"].values()
        for group in groups
        for hook in group["hooks"]
    ]
    assert all(_script(c).name != "engram-harvest-hook" for c in commands)
    marketplace = _json(REPO / ".claude-plugin" / "marketplace.json")
    descriptions = [
        hooks_file["description"],
        _json(PLUGIN / ".claude-plugin" / "plugin.json")["description"],
        marketplace["plugins"][0]["description"],
    ]
    for text in descriptions:
        assert "harvest of each session" not in text
        assert "harvest of the transcript" not in text


def test_the_manual_harvest_settings_stay_documented() -> None:
    """Upgrading from a plugin that harvested must leave a documented way to keep harvesting."""
    doc = (REPO / "docs" / "CLAUDE_CODE_HOOKS.md").read_text(encoding="utf-8")
    section = doc.split("## Harvest each session when it ends", 1)[1]
    block = re.search(r"```json\n(.*?)\n```", section, re.S)
    assert block is not None
    hooks = json.loads(block.group(1))["hooks"]
    for event in ("SessionEnd", "PreCompact"):
        (group,) = hooks[event]
        assert group["hooks"][0]["command"] == "engram harvest scan --format claude-hook"
    assert "does not register" in doc


def test_the_weekly_review_skill_runs_only_when_the_user_asks() -> None:
    text = (PLUGIN / "skills" / "weekly-review" / "SKILL.md").read_text(encoding="utf-8")
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert match is not None
    fields = dict(line.split(": ", 1) for line in match.group(1).splitlines())
    assert fields["name"] == "weekly-review"
    assert fields["disable-model-invocation"] == "true"
    assert fields["description"]
    assert "--all" in text  # named, and only on the user's word
    assert "engram harvest propose" in text


# --- engram cannot be run -------------------------------------------------------------


def test_the_brief_hook_tells_the_user_and_the_model_when_engram_is_missing() -> None:
    result = _run("engram-brief-hook")

    assert result.returncode == 0
    assert result.stderr == ""
    output = json.loads(result.stdout)
    assert output["systemMessage"].startswith("engram memory is unavailable this session: ")
    assert "not on PATH" in output["systemMessage"]
    specific = output["hookSpecificOutput"]
    assert specific["hookEventName"] == "SessionStart"
    assert "do not assume earlier memories exist" in specific["additionalContext"]


def test_the_harvest_hook_exits_1_with_one_line_when_engram_is_missing() -> None:
    result = _run("engram-harvest-hook", stdin='{"transcript_path": "/tmp/t.jsonl"}')

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith("engram plugin: the engram command is not on PATH")
    assert result.stderr.count("\n") == 1


def test_the_server_script_exits_127_when_engram_is_missing() -> None:
    result = _run("engram-serve", stdin="")

    assert result.returncode == 127
    assert result.stdout == ""
    assert "not on PATH" in result.stderr


def test_an_engram_bin_that_is_not_executable_is_named(tmp_path: Path) -> None:
    plain = tmp_path / "engram"
    plain.write_text("#!/bin/sh\n", encoding="utf-8")

    result = _run("engram-harvest-hook", env={"ENGRAM_BIN": str(plain)})

    assert result.returncode == 1
    assert f"ENGRAM_BIN={plain} is not an executable file" in result.stderr


# --- engram runs ----------------------------------------------------------------------


def test_the_brief_hook_passes_the_brief_and_the_vault_settings_through(tmp_path: Path) -> None:
    brief = {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "x"}}
    stub = _stub(tmp_path, f"cat > /dev/null; printf '%s\\n' '{json.dumps(brief)}'")

    result = _run(
        "engram-brief-hook",
        env={"ENGRAM_BIN": str(stub), "ENGRAM_VAULT": "work", "ENGRAM_CONFIG": "/v/c.yaml"},
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == brief
    assert _args(tmp_path) == [
        "brief",
        "--format",
        "claude-hook",
        "--vault",
        "work",
        "--config",
        "/v/c.yaml",
    ]


def test_an_empty_brief_prints_nothing(tmp_path: Path) -> None:
    stub = _stub(tmp_path, "cat > /dev/null")

    result = _run("engram-brief-hook", env={"ENGRAM_BIN": str(stub)})

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("echo 'engram brief: no \"vault\" \\ configured' >&2", 'no \\"vault\\" \\\\ configured'),
        ("echo 'Traceback (most recent call last):' >&2; exit 1", "engram brief exited 1: Trace"),
    ],
)
def test_a_brief_that_fails_is_reported_not_swallowed(
    tmp_path: Path, body: str, reason: str
) -> None:
    stub = _stub(tmp_path, body)

    result = _run("engram-brief-hook", env={"ENGRAM_BIN": str(stub)})

    assert result.returncode == 0
    assert reason in result.stdout  # escaped inside the JSON string
    output = json.loads(result.stdout)
    assert "unavailable" in output["systemMessage"]
    assert output["hookSpecificOutput"]["hookEventName"] == "SessionStart"


def test_the_harvest_hook_never_exits_2(tmp_path: Path) -> None:
    stub = _stub(tmp_path, "exit 2")

    result = _run("engram-harvest-hook", env={"ENGRAM_BIN": str(stub), "ENGRAM_VAULT": "work"})

    assert result.returncode == 1
    assert "engram harvest scan exited 2" in result.stderr
    assert _args(tmp_path) == ["harvest", "scan", "--format", "claude-hook", "--vault", "work"]


def test_the_harvest_hook_passes_stdin_and_a_clean_exit_through(tmp_path: Path) -> None:
    stub = _stub(tmp_path, f'cat > "{tmp_path / "stdin"}"')
    hook = '{"transcript_path": "/tmp/t.jsonl"}'

    result = _run("engram-harvest-hook", stdin=hook, env={"ENGRAM_BIN": str(stub)})

    assert (result.returncode, result.stdout) == (0, "")
    assert (tmp_path / "stdin").read_text(encoding="utf-8") == hook


def test_the_server_script_hands_stdio_and_arguments_to_engram_serve(tmp_path: Path) -> None:
    stub = _stub(tmp_path, "cat")

    result = _run(
        "engram-serve",
        "--log-level",
        "DEBUG",
        stdin='{"jsonrpc": "2.0"}\n',
        env={"ENGRAM_BIN": str(stub), "ENGRAM_CONFIG": "/v/c.yaml"},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == '{"jsonrpc": "2.0"}\n'
    assert _args(tmp_path) == ["serve", "--config", "/v/c.yaml", "--log-level", "DEBUG"]


def test_the_brief_hook_reports_the_installed_engram_s_own_error(tmp_path: Path) -> None:
    binary = shutil.which("engram")
    if binary is None:
        pytest.skip("engram binary not on PATH; run `uv sync`")
    missing = tmp_path / "missing" / "engram.config.yaml"

    result = _run(
        "engram-brief-hook",
        env={"ENGRAM_BIN": binary, "ENGRAM_CONFIG": str(missing), "HOME": str(tmp_path)},
    )

    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["systemMessage"].startswith("engram memory is unavailable this session: ")
    assert "missing" in output["systemMessage"]
