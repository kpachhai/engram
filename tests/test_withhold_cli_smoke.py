"""Hermetic CLI smoke for the per-user ``mcp:`` block against the installed binary.

Every run sets HOME to a short temporary directory, writes the per-user config there, and
passes ``--config`` for a temporary vault, so no run can read a real vault or per-user config.
No run starts a daemon: an invalid block stops ``engram serve --no-daemon`` while it loads its
config, before it takes the vault lock.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from engram.storage.facade import VaultStorage

_DIM = 384


def _engram_bin() -> str:
    binary = shutil.which("engram")
    if binary is None:
        pytest.skip("engram binary not on PATH; run `uv sync` then `uv pip install -e .`")
    return binary


def _run(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # GIT_* variables (set when the suite runs inside a git hook) would point git at this repo.
    inherited = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env = {**inherited, "HOME": str(home), "COLUMNS": "200", "NO_COLOR": "1", "TERM": "dumb"}
    # stdin is always a pipe, so a run never waits on the terminal.
    return subprocess.run(  # noqa: S603 - test-only, controlled args
        [_engram_bin(), *args],
        input="",
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
        env=env,
    )


@pytest.fixture
def home() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="eng-mcp-", dir="/tmp") as root:
        yield Path(root)


def _vault(home: Path, user_config: str) -> Path:
    """A vault with one portable Style thought, and a per-user config holding ``user_config``."""
    return _vault_with_id(home, user_config)[0]


def _vault_with_id(home: Path, user_config: str) -> tuple[Path, str]:
    """:func:`_vault`, and the id of its one thought."""
    root = home / "vault"
    (root / "thoughts").mkdir(parents=True)
    config = root / "engram.config.yaml"
    config.write_text("vault_name: primary\n", encoding="utf-8")
    storage = VaultStorage(
        thoughts_dir=root / "thoughts",
        index_db_path=root / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="primary",
    )
    try:
        thought = storage.capture(
            content="[Style] answer in short plain sentences", portability="portable"
        )
    finally:
        storage.close()
    user_dir = home / ".config" / "engram"
    user_dir.mkdir(parents=True)
    (user_dir / "config.yaml").write_text(user_config, encoding="utf-8")
    return config, str(thought.id)


def _no_serve_left_for(config: Path) -> bool:
    found = subprocess.run(  # noqa: S603 - test-only, controlled args
        ["pgrep", "-f", str(config)],  # noqa: S607 - pgrep from PATH
        capture_output=True,
        text=True,
        check=False,
    )
    return found.returncode == 1


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(["brief", "--format", "text"], id="brief"),
        pytest.param(["serve", "--no-daemon"], id="serve"),
    ],
)
def test_an_unknown_tier_in_the_mcp_block_exits_2_naming_the_field(
    home: Path, command: list[str]
) -> None:
    config = _vault(home, "mcp:\n  withhold_bodies_for: [secret]\n")
    result = _run(home, *command, "--config", str(config))
    assert result.returncode == 2
    assert result.stdout == ""
    assert "per-user config" in result.stderr
    assert "mcp.withhold_bodies_for" in result.stderr
    assert _no_serve_left_for(config)


def test_a_valid_mcp_block_loads(home: Path) -> None:
    config = _vault(home, "mcp:\n  withhold_bodies_for: [block, sensitive]\n")
    result = _run(home, "brief", "--format", "text", "--config", str(config))
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("Memory brief from engram: 1 thought")
