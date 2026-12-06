"""Multi-vault doctor check-code constants.

Asserts the six multi-vault codes exist, are unique non-empty snake_case strings, and
share no code with any other group.
"""

from __future__ import annotations

import re

import pytest

from engram.diagnostics.check_codes import (
    AGGREGATOR_MODE,
    ALL_COLLECTION_CHECK_CODES,
    ALL_CONSOLIDATE_CHECK_CODES,
    ALL_DAEMON_CHECK_CODES,
    ALL_MULTIVAULT_CHECK_CODES,
    ALL_RETRIEVAL_CHECK_CODES,
    ALL_SYNC_CHECK_CODES,
    ALL_TEAM_CHECK_CODES,
    EMBEDDING_MODEL_MISMATCH_ACROSS_VAULTS,
    FRIEND_VAULT_BLOCK_THOUGHT_PRESENT,
    MULTIPLE_PRIMARY_VAULTS,
    USER_CONFIG_VAULT_NAME_MISMATCH,
    VAULT_PATH_COLLISION,
)

_MULTIVAULT_CODES = (
    MULTIPLE_PRIMARY_VAULTS,
    VAULT_PATH_COLLISION,
    EMBEDDING_MODEL_MISMATCH_ACROSS_VAULTS,
    AGGREGATOR_MODE,
    FRIEND_VAULT_BLOCK_THOUGHT_PRESENT,
    USER_CONFIG_VAULT_NAME_MISMATCH,
)

_GROUPS = {
    "sync": ALL_SYNC_CHECK_CODES,
    "multivault": ALL_MULTIVAULT_CHECK_CODES,
    "team": ALL_TEAM_CHECK_CODES,
    "daemon": ALL_DAEMON_CHECK_CODES,
    "consolidate": ALL_CONSOLIDATE_CHECK_CODES,
    "retrieval": ALL_RETRIEVAL_CHECK_CODES,
    "collection": ALL_COLLECTION_CHECK_CODES,
}

_SNAKE_CASE = re.compile(r"^[a-z][a-z0-9_]*$")


@pytest.mark.parametrize("code", _MULTIVAULT_CODES)
def test_multivault_code_is_non_empty_snake_case_string(code: str) -> None:
    assert isinstance(code, str)
    assert code, "code must be non-empty"
    assert _SNAKE_CASE.fullmatch(code), f"{code!r} is not snake_case"


def test_the_multivault_group_holds_exactly_its_codes() -> None:
    assert ALL_MULTIVAULT_CHECK_CODES == _MULTIVAULT_CODES


def test_no_code_appears_in_two_groups() -> None:
    every = [code for codes in _GROUPS.values() for code in codes]
    assert len(every) == len(set(every))
