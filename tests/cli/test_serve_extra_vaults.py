"""Which vaults make `engram serve` build the multi-vault server.

`engram serve` picks the multi-vault server, whose search spans every mounted
vault, when `extra_vaults_for` returns any vault. ARCHITECTURE describes this
condition, so it is pinned here: a change to it fails a test before the doc can
drift from it.
"""

from __future__ import annotations

from pathlib import Path

from engram.cli.serve import extra_vaults_for
from engram.config.models import EffectiveConfig, SyncConfig, VaultMount


def _config(root: Path, vaults: list[VaultMount], served: str = "personal") -> EffectiveConfig:
    return EffectiveConfig(
        default_user="extra-vaults-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name=served,
        sync=SyncConfig(),
        vaults=vaults,
    )


def test_no_vaults_list_gives_no_extra_vault(tmp_path: Path) -> None:
    assert extra_vaults_for(_config(tmp_path, [])) == []


def test_a_list_holding_only_the_primary_gives_no_extra_vault(tmp_path: Path) -> None:
    primary = VaultMount(name="personal", path=tmp_path, role="primary")
    assert extra_vaults_for(_config(tmp_path, [primary])) == []


def test_the_primary_plus_one_more_gives_that_one(tmp_path: Path) -> None:
    primary = VaultMount(name="personal", path=tmp_path, role="primary")
    other = VaultMount(name="friend", path=tmp_path / "friend", role="read-only")
    assert extra_vaults_for(_config(tmp_path, [primary, other])) == [other]


def test_the_entries_are_compared_by_name_not_role(tmp_path: Path) -> None:
    """Serving the read-only entry makes the primary the extra vault."""
    primary = VaultMount(name="personal", path=tmp_path, role="primary")
    work = VaultMount(name="work", path=tmp_path / "work", role="read-only")
    assert extra_vaults_for(_config(tmp_path, [primary, work], served="work")) == [primary]
