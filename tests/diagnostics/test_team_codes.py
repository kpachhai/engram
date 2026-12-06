"""Tests for the team-vault check codes in engram.diagnostics.check_codes."""

from __future__ import annotations

import re

from engram.diagnostics.check_codes import (
    ALL_TEAM_CHECK_CODES,
    GIT_BRANCH_DRIFTED,
    MULTIPLE_TEAM_WRITE_VAULTS_OK,
    ROUTING_RULE_PRIORITY_COLLISION,
    SERVE_CONFIG_STALE,
    TEAM_MEMBER_NOT_ENROLLED,
    TEAM_MEMBERSHIP_REVOKED,
    TEAM_PENDING_PUSHES,
    TEAM_POLICY_VIOLATION_QUARANTINED,
    TEAM_VAULT_EMBEDDING_MISMATCH,
)

TEAM_CODES = (
    MULTIPLE_TEAM_WRITE_VAULTS_OK,
    TEAM_MEMBER_NOT_ENROLLED,
    TEAM_PENDING_PUSHES,
    TEAM_MEMBERSHIP_REVOKED,
    TEAM_POLICY_VIOLATION_QUARANTINED,
    SERVE_CONFIG_STALE,
    ROUTING_RULE_PRIORITY_COLLISION,
    TEAM_VAULT_EMBEDDING_MISMATCH,
    GIT_BRANCH_DRIFTED,
)


def test_the_team_group_holds_exactly_its_nine_codes() -> None:
    assert ALL_TEAM_CHECK_CODES == TEAM_CODES


def test_team_codes_are_unique() -> None:
    assert len(ALL_TEAM_CHECK_CODES) == len(set(ALL_TEAM_CHECK_CODES))


def test_team_codes_are_snake_case() -> None:
    snake_re = re.compile(r"^[a-z][a-z0-9_]*[a-z0-9]$")
    for code in ALL_TEAM_CHECK_CODES:
        assert snake_re.fullmatch(code), f"non-snake_case code: {code!r}"
