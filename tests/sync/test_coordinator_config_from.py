import re
from dataclasses import fields
from pathlib import Path

from engram.config.models import SyncConfig
from engram.sync.coordinator import CoordinatorConfig, coordinator_config_from

_NOT_FROM_SYNC = {"user_email", "user_name", "trusted_keys_path"}
_SRC = Path(__file__).resolve().parents[2] / "src" / "engram"


def test_carries_every_sync_field_including_signed_pull() -> None:
    sync = SyncConfig(
        debounce_window_seconds=5.0,
        max_deferral_seconds=20.0,
        push_retry_count=7,
        push_retry_backoff_seconds=0.5,
        push_timeout_seconds=9.0,
        git_remote="upstream",
        git_branch="trunk",
        role="read-only",
        auto_commit_on_capture=False,
        auto_push_on_capture=True,
        use_no_verify=False,
        signed_pull_required=True,
    )
    built = coordinator_config_from(sync)
    for name in {f.name for f in fields(CoordinatorConfig)} - _NOT_FROM_SYNC:
        assert getattr(built, name) == getattr(sync, name), name


def test_force_push_overrides_the_configured_auto_push() -> None:
    built = coordinator_config_from(
        SyncConfig(auto_push_on_capture=False, signed_pull_required=True), force_push=True
    )
    assert built.auto_push_on_capture is True
    assert built.signed_pull_required is True


def test_defaults_match_the_coordinator_defaults() -> None:
    assert coordinator_config_from(SyncConfig()) == CoordinatorConfig()


def test_every_coordinator_tunable_has_a_sync_source() -> None:
    """A field added to CoordinatorConfig without a SyncConfig source.

    That is the bug class this builder closes.
    """
    missing = (
        {f.name for f in fields(CoordinatorConfig)} - _NOT_FROM_SYNC - set(SyncConfig.model_fields)
    )
    assert missing == set()


def test_src_constructs_coordinator_config_in_one_place() -> None:
    sites = [
        f"{path.relative_to(_SRC)}:{number}"
        for path in sorted(_SRC.rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if re.search(r"\bCoordinatorConfig\(", line)
    ]
    assert len(sites) == 1, sites
    assert sites[0].startswith("sync/coordinator.py:")
