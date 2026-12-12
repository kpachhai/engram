"""Tests for engram.diagnostics.check_codes retrieval additions."""

from __future__ import annotations

import re

from engram.diagnostics import check_codes
from engram.diagnostics.check_codes import (
    ALL_CONSOLIDATE_CHECK_CODES,
    ALL_DAEMON_CHECK_CODES,
    ALL_MULTIVAULT_CHECK_CODES,
    ALL_RETRIEVAL_CHECK_CODES,
    ALL_SYNC_CHECK_CODES,
    ALL_TEAM_CHECK_CODES,
    FTS_INDEX_CONSISTENCY,
    LINK_INDEX_CONSISTENCY,
)


def test_retrieval_tuple_contents() -> None:
    assert ALL_RETRIEVAL_CHECK_CODES == (FTS_INDEX_CONSISTENCY, LINK_INDEX_CONSISTENCY)


def test_fts_index_consistency_code_is_stable() -> None:
    """The string appears in doctor output and wrappers match on it."""
    assert FTS_INDEX_CONSISTENCY == "fts_index_consistency"


def test_link_index_consistency_code_is_stable() -> None:
    assert LINK_INDEX_CONSISTENCY == "link_index_consistency"


def test_retrieval_codes_are_unique_snake_case() -> None:
    assert len(ALL_RETRIEVAL_CHECK_CODES) == len(set(ALL_RETRIEVAL_CHECK_CODES))
    snake_re = re.compile(r"^[a-z][a-z0-9_]*[a-z0-9]$")
    for code in ALL_RETRIEVAL_CHECK_CODES:
        assert snake_re.fullmatch(code), f"non-snake_case code: {code!r}"


def test_retrieval_codes_do_not_collide_with_existing() -> None:
    existing = {
        *ALL_SYNC_CHECK_CODES,
        *ALL_MULTIVAULT_CHECK_CODES,
        *ALL_TEAM_CHECK_CODES,
        *ALL_CONSOLIDATE_CHECK_CODES,
        *ALL_DAEMON_CHECK_CODES,
    }
    assert not set(ALL_RETRIEVAL_CHECK_CODES) & existing


def test_retrieval_codes_are_exported() -> None:
    assert {
        "ALL_RETRIEVAL_CHECK_CODES",
        "FTS_INDEX_CONSISTENCY",
        "LINK_INDEX_CONSISTENCY",
    } <= set(check_codes.__all__)
