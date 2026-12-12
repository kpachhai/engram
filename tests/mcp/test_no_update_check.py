"""engram's MCP server never asks pypi.org for a newer FastMCP."""

from __future__ import annotations

import fastmcp
from fastmcp.utilities.version_check import check_for_newer_version

import engram.mcp.server  # noqa: F401 - importing it is what switches the check off


def test_fastmcp_update_check_is_off() -> None:
    assert fastmcp.settings.check_for_updates == "off"


def test_banner_version_check_makes_no_request() -> None:
    # With the setting on, this is a GET to pypi.org; the offline guard would fail the test.
    assert check_for_newer_version() is None
