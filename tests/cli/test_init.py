"""Regression tests for ``engram init`` artifacts."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest
from ruamel.yaml import YAML
from typer.testing import CliRunner

from engram.cli import app
from engram.config.models import UserConfig

pytestmark = pytest.mark.usefixtures("user_config_home")

runner = CliRunner()


def test_init_creates_skeleton(tmp_path: Path) -> None:
    """``engram init`` writes thoughts/, .indexes/, engram.config.yaml,
    .gitignore, README.md."""
    target = tmp_path / "vault"
    result = runner.invoke(app, ["init", str(target)])
    assert result.exit_code == 0, result.stdout
    assert (target / "thoughts").is_dir()
    assert (target / ".indexes").is_dir()
    assert (target / "engram.config.yaml").is_file()
    assert (target / ".gitignore").is_file()
    assert (target / "README.md").is_file()


def test_init_gitignore_includes_the_sync_required_patterns(tmp_path: Path) -> None:
    """Regression: the ``engram doctor`` ``gitignore_indexes`` probe
    requires both ``.indexes/`` AND ``*.sqlite`` substrings. The init
    template MUST include them so a freshly initialized vault doctor-passes."""
    target = tmp_path / "vault"
    result = runner.invoke(app, ["init", str(target)])
    assert result.exit_code == 0
    body = (target / ".gitignore").read_text()
    assert ".indexes/" in body
    assert "*.sqlite" in body
    assert "*.sqlite-wal" in body
    assert "*.sqlite-shm" in body
    # Identity file is machine-local; must never get pushed.
    assert ".engram/identity.local" in body


def test_init_refuses_to_overwrite_existing_vault(tmp_path: Path) -> None:
    target = tmp_path / "vault"
    runner.invoke(app, ["init", str(target)])
    second = runner.invoke(app, ["init", str(target)])
    assert second.exit_code == 2


def test_init_with_explicit_vault_name(tmp_path: Path) -> None:
    target = tmp_path / "vault"
    result = runner.invoke(app, ["init", str(target), "--vault-name", "personal"])
    assert result.exit_code == 0
    body = (target / "engram.config.yaml").read_text()
    assert "vault_name: personal" in body


def _load_user_config(config_file: Path) -> UserConfig:
    return UserConfig.model_validate(YAML(typ="safe", pure=True).load(config_file.read_text()))


def test_init_writes_the_user_config_when_absent(tmp_path: Path, user_config_home: Path) -> None:
    target = tmp_path / "vault"
    result = runner.invoke(app, ["init", str(target)])
    assert result.exit_code == 0, result.stdout
    config_file = user_config_home / ".config" / "engram" / "config.yaml"
    loaded = _load_user_config(config_file)
    assert [(v.name, v.path, v.role) for v in loaded.vaults] == [
        ("vault", target.resolve(), "primary")
    ]
    assert loaded.default_user is None
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_file.parent.stat().st_mode) == 0o700
    assert f"Wrote {config_file} mounting this vault as primary." in result.stdout
    assert "Next: run `engram doctor --download-model`." in result.stdout


def test_init_leaves_an_existing_user_config_byte_for_byte(
    tmp_path: Path, user_config_home: Path
) -> None:
    config_file = user_config_home / ".config" / "engram" / "config.yaml"
    config_file.parent.mkdir(parents=True)
    config_file.write_bytes(b"default_user: someone\nvaults: []\n# keep me\n")
    result = runner.invoke(app, ["init", str(tmp_path / "vault")])
    assert result.exit_code == 0
    assert config_file.read_bytes() == b"default_user: someone\nvaults: []\n# keep me\n"
    assert "already exists and was left unchanged" in result.stdout
    assert "role: primary" in result.stdout


def test_init_with_an_explicit_vault_name_mounts_that_name(
    tmp_path: Path, user_config_home: Path
) -> None:
    result = runner.invoke(app, ["init", str(tmp_path / "vault"), "--vault-name", "personal"])
    assert result.exit_code == 0, result.stdout
    loaded = _load_user_config(user_config_home / ".config" / "engram" / "config.yaml")
    assert loaded.vaults[0].name == "personal"


def test_a_path_with_yaml_characters_round_trips(tmp_path: Path, user_config_home: Path) -> None:
    target = tmp_path / "a #b: c" / "vault"
    result = runner.invoke(app, ["init", str(target)])
    assert result.exit_code == 0, result.stdout
    loaded = _load_user_config(user_config_home / ".config" / "engram" / "config.yaml")
    assert loaded.vaults[0].path == target.resolve()


def test_no_user_config_writes_nothing_outside_the_vault(
    tmp_path: Path, user_config_home: Path
) -> None:
    result = runner.invoke(app, ["init", "--no-user-config", str(tmp_path / "vault")])
    assert result.exit_code == 0, result.stdout
    assert not (user_config_home / ".config" / "engram" / "config.yaml").exists()
    assert (
        "Next: configure ~/.config/engram/config.yaml to mount it, then run `engram doctor`."
        in result.stdout
    )


def test_an_unwritable_config_dir_keeps_the_vault_and_exits_1(
    tmp_path: Path, user_config_home: Path
) -> None:
    (user_config_home / ".config").mkdir(parents=True)
    (user_config_home / ".config" / "engram").write_text("not a directory")
    target = tmp_path / "vault"
    result = runner.invoke(app, ["init", str(target)])
    assert result.exit_code == 1
    assert (target / "thoughts").is_dir()
    assert "could not be written" in result.stderr
    assert "role: primary" in result.stderr


@pytest.mark.skipif(os.geteuid() == 0, reason="root searches a mode-000 directory anyway")
def test_an_unsearchable_config_dir_keeps_the_vault_and_exits_1(
    tmp_path: Path, user_config_home: Path
) -> None:
    config_dir = user_config_home / ".config" / "engram"
    config_dir.mkdir(parents=True)
    config_dir.chmod(0o000)
    target = tmp_path / "vault"
    try:
        result = runner.invoke(app, ["init", str(target)])
    finally:
        config_dir.chmod(0o700)
    assert result.exit_code == 1
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert (target / "thoughts").is_dir()
    assert "could not be written" in result.stderr
    assert "role: primary" in result.stderr


def test_a_vault_name_with_yaml_characters_is_the_same_in_both_files(
    tmp_path: Path, user_config_home: Path
) -> None:
    target = tmp_path / "My Vault #1"
    result = runner.invoke(app, ["init", str(target)])
    assert result.exit_code == 0, result.stdout
    per_vault = YAML(typ="safe", pure=True).load((target / "engram.config.yaml").read_text())
    loaded = _load_user_config(user_config_home / ".config" / "engram" / "config.yaml")
    assert per_vault["vault_name"] == "My Vault #1"
    assert loaded.vaults[0].name == "My Vault #1"


def test_the_printed_entry_can_be_added_under_an_existing_vaults_list(
    tmp_path: Path, user_config_home: Path
) -> None:
    config_file = user_config_home / ".config" / "engram" / "config.yaml"
    config_file.parent.mkdir(parents=True)
    other = tmp_path / "other"
    config_file.write_text(f"vaults:\n  - name: other\n    path: {other}\n    role: read-only\n")
    result = runner.invoke(app, ["init", str(tmp_path / "vault")])
    assert result.exit_code == 0, result.stdout
    printed = result.stdout.split("left unchanged", 1)[1].split("\n", 1)[1]
    config_file.write_text(config_file.read_text() + printed)
    loaded = _load_user_config(config_file)
    assert [(v.name, v.role) for v in loaded.vaults] == [
        ("other", "read-only"),
        ("vault", "primary"),
    ]
