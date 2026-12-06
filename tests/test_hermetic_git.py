"""Git in this suite reads no config from the machine it runs on.

``tests/conftest.py`` sets the environment at import. These tests pin that it took
effect for a child git process, so a test that arranges a commit to fail, or signs one
with an ephemeral GPG key, cannot be overridden by a developer's global
``commit.gpgsign`` or ``gpg.format``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests.conftest import HERMETIC_GIT_ENV


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - test-only helper; args are static literals
        ["git", *args],  # noqa: S607 - git from $PATH, as the suite uses it
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_environment_names_no_global_or_system_config() -> None:
    for name, value in HERMETIC_GIT_ENV.items():
        assert os.environ.get(name) == value, name
    assert "GIT_CONFIG_PARAMETERS" not in os.environ
    assert "GIT_CONFIG_COUNT" not in os.environ


def test_git_outside_a_repository_sees_no_config_at_all(tmp_path: Path) -> None:
    """Outside a repository git can only read global, system or environment config."""
    shown = _git(["config", "--list", "--show-origin"], tmp_path)
    assert shown.stdout == "", shown.stdout


@pytest.mark.parametrize("key", ["commit.gpgsign", "gpg.format", "user.signingkey"])
def test_signing_config_is_unset_in_a_fresh_repository(tmp_path: Path, key: str) -> None:
    assert _git(["init", "--quiet", str(tmp_path)], tmp_path).returncode == 0
    shown = _git(["config", "--get", key], tmp_path)
    # Exit 1 means the key is set nowhere git looks.
    assert shown.returncode == 1, shown.stdout
