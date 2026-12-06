"""``engram serve`` hands the ``brief:`` config block to the ``get_context`` tool.

The tool's own tests pass a ``BriefConfig`` to the server builder directly; this test goes
through the serve runtime, the path a real session takes, so a builder call that dropped the
config would ship a tool that ignores the user's ``brief:`` block.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastmcp import Client

from engram.cli.serve import _init_serve_runtime
from engram.config.loader import load_config
from engram.config.models import BriefConfig
from engram.harvest import HarvestReport, Proposal, new_report_id, write_report


@pytest.mark.usefixtures("user_config_home")
async def test_serve_passes_the_brief_config_block_to_get_context(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    config_file = vault / "engram.config.yaml"
    config_file.write_text("vault_name: primary\n", encoding="utf-8")
    loaded = load_config(explicit_vault_config=config_file)
    config = loaded.model_copy(update={"brief": BriefConfig(recent_max=0)})

    runtime = await _init_serve_runtime(
        config=config, force=False, skip_probes=True, install_signal_handlers=False
    )
    try:
        style = runtime.storage.capture(content="[Style] answer in short plain sentences")
        decision = runtime.storage.capture(content="[Decision] keep the index on local disk")
        async with Client(runtime.fastmcp_server) as client:
            result = await client.call_tool("get_context", {})
    finally:
        runtime.teardown()

    data = result.structured_content
    assert data is not None
    titles = [section["title"] for section in data["sections"]]
    # The default config would list the Decision under Recent; recent_max=0 leaves it out.
    assert titles == ["Core"]
    assert data["included_ids"] == [str(style.id)]
    assert str(decision.id) not in data["included_ids"]


@pytest.mark.usefixtures("user_config_home")
async def test_serve_points_get_context_at_the_vaults_harvest_reports(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    vault.mkdir()
    config_file = vault / "engram.config.yaml"
    config_file.write_text("vault_name: primary\n", encoding="utf-8")
    config = load_config(explicit_vault_config=config_file)
    created = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
    proposal = Proposal(
        proposal_id="0123456789abcdef",
        prefix="Lesson",
        content="[Lesson] harvested item",
        portability="sensitive",
        kind="marked",
        session_id="s-1",
        message_id="m-1",
        timestamp=None,
        transcript="session.jsonl",
    )
    write_report(
        HarvestReport(
            report_id=new_report_id(created),
            created_at=created,
            vault="primary",
            sources=["session.jsonl"],
            proposals=[proposal],
            skipped_lines=0,
        ),
        index_dir=config.index_dir,
    )

    runtime = await _init_serve_runtime(
        config=config, force=False, skip_probes=True, install_signal_handlers=False
    )
    try:
        runtime.storage.capture(content="[Style] answer in short plain sentences")
        async with Client(runtime.fastmcp_server) as client:
            result = await client.call_tool("get_context", {})
    finally:
        runtime.teardown()

    data = result.structured_content
    assert data is not None
    assert data["text"].splitlines()[1] == (
        "Pending harvest proposals: 1 (review with: engram harvest list)"
    )
