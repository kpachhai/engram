"""Install and upgrade commands lead with git+https, pinned to the current release.

The repository is public, so an https install needs no GitHub credentials; an
SSH-only command shuts out every reader without SSH access set up. SSH stays on
offer, named once as the alternative.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

import engram

REPO_ROOT = Path(__file__).resolve().parents[2]
README = REPO_ROOT / "README.md"
DOCS = REPO_ROOT / "docs"
QUICKSTART = DOCS / "QUICKSTART.md"
GIT = shutil.which("git") or "git"

#: Files whose install lines are not checked. Empty: every guide is held to the rule.
_INSTALL_EXEMPT: frozenset[str] = frozenset()

#: Tag placeholders a guide may use where no released version can be named.
_TAG_PLACEHOLDERS = frozenset({"<new-tag>", "v<version>", "v${NEW}"})

#: The owner segment is matched, not named, so no username sits in this file.
_HTTPS_INSTALL = re.compile(
    r"git\+https://github\.com/[^/\s]+/engram@(v\d+\.\d+\.\d+|"
    + "|".join(re.escape(tag) for tag in sorted(_TAG_PLACEHOLDERS))
    + ")"
)


def _tracked_markdown() -> list[Path]:
    tracked = subprocess.run(  # noqa: S603 - test-only, controlled args
        [GIT, "ls-files"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert tracked, "git ls-files returned nothing; this test would prove nothing"
    return [REPO_ROOT / rel for rel in tracked if rel.endswith(".md")]


def _install_lines() -> list[tuple[str, str]]:
    lines: list[tuple[str, str]] = []
    for path in _tracked_markdown():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in _INSTALL_EXEMPT:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if "uv tool install" in line and "git+" in line:
                lines.append((rel, line))
    return lines


_JSON_BLOCK = re.compile(r"```json\n(.*?)\n```", re.S)


def _mcp_server_blocks(path: Path) -> list[dict[str, Any]]:
    """Every json block in ``path`` with an ``mcpServers`` key; an unparseable block raises."""
    return [
        block
        for raw in _JSON_BLOCK.findall(path.read_text(encoding="utf-8"))
        if isinstance(block := json.loads(raw), dict) and "mcpServers" in block
    ]


def test_install_commands_use_https_and_a_release_tag() -> None:
    lines = _install_lines()
    assert lines, "no install command found; this test would prove nothing"
    bad = [f"{path}: {line}" for path, line in lines if not _HTTPS_INSTALL.search(line)]
    assert bad == []


def test_install_commands_name_the_current_release() -> None:
    tags = {
        match.group(1)
        for _, line in _install_lines()
        if (match := _HTTPS_INSTALL.search(line)) and match.group(1) not in _TAG_PLACEHOLDERS
    }
    assert tags == {f"v{engram.__version__}"}


def test_requirement_specifiers_use_https() -> None:
    text = README.read_text(encoding="utf-8")
    assert "engram-mcp-server @ git+https://github.com/" in text
    assert "engram-mcp-server @ git+ssh://" not in text


def test_readme_and_quickstart_offer_ssh_only_as_the_alternative() -> None:
    for path in (README, QUICKSTART):
        text = " ".join(path.read_text(encoding="utf-8").split())
        assert "SSH access you use" not in text
        assert text.count("git+ssh://") == 1, path.name  # named once, as the alternative


def test_no_doc_runs_a_bare_engram_command() -> None:
    hits = [
        str(p)
        for p in _tracked_markdown()
        if '"command": "engram"' in p.read_text(encoding="utf-8")
    ]
    assert hits == []


@pytest.mark.parametrize("path", [QUICKSTART, DOCS / "DAEMON_MODE.md"], ids=lambda p: p.name)
def test_mcp_config_examples_parse_and_run_an_absolute_command(path: Path) -> None:
    blocks = _mcp_server_blocks(path)  # json.loads raises on a block a user cannot paste
    assert blocks, f"{path.name} has no mcpServers example"
    for block in blocks:
        for server in block["mcpServers"].values():
            assert server["command"].startswith("/"), server
            assert server["args"] == ["serve"]


def test_quickstart_offers_the_plugin_first_and_the_hand_registration_second() -> None:
    text = QUICKSTART.read_text(encoding="utf-8")
    plugin = text.index("claude plugin install engram@engram")
    manual = text.index('claude mcp add --scope user engram -- "$(which engram)" serve')
    assert plugin < manual
    assert "claude_desktop_config.json" in text
    assert "ENGRAM_BIN" in text


def test_readme_and_quickstart_say_not_both() -> None:
    for path in (README, QUICKSTART):
        assert "not both" in " ".join(path.read_text(encoding="utf-8").split()), path.name


def test_no_doc_leaves_an_owner_placeholder() -> None:
    hits = [
        str(p) for p in _tracked_markdown() if "<owner>/engram" in p.read_text(encoding="utf-8")
    ]
    assert hits == []
