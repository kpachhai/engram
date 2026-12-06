"""Tests for engram.utils.uuid7: RFC 9562 version-7 UUIDs."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable

import pytest

from engram.utils import uuid7 as uuid7_module
from engram.utils.uuid7 import _fallback_uuid7, uuid7

_MINTERS = [pytest.param(uuid7, id="uuid7"), pytest.param(_fallback_uuid7, id="fallback")]


def _timestamp_ms(value: uuid.UUID) -> int:
    return value.int >> 80


@pytest.mark.parametrize("mint", _MINTERS)
def test_version_and_variant(mint: Callable[[], uuid.UUID]) -> None:
    value = mint()
    assert value.version == 7
    assert value.variant == uuid.RFC_4122  # the "10" variant bits
    assert (value.int >> 62) & 0b11 == 0b10


@pytest.mark.parametrize("mint", _MINTERS)
def test_the_timestamp_is_the_current_unix_time_in_milliseconds(
    mint: Callable[[], uuid.UUID],
) -> None:
    before = time.time_ns() // 1_000_000
    value = mint()
    after = time.time_ns() // 1_000_000
    # The fallback may borrow a millisecond when its counter runs out; allow one.
    assert before <= _timestamp_ms(value) <= after + 1


@pytest.mark.parametrize("mint", _MINTERS)
def test_ids_minted_in_a_row_sort_in_mint_order_and_are_unique(
    mint: Callable[[], uuid.UUID],
) -> None:
    values = [mint() for _ in range(5000)]
    assert values == sorted(values)
    assert [str(v) for v in values] == sorted(str(v) for v in values)
    assert len(set(values)) == len(values)


def test_the_fallback_stays_ordered_within_one_millisecond(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frozen = 1_800_000_000_000 * 1_000_000
    monkeypatch.setattr(uuid7_module, "_clock_ns", lambda: frozen)
    values = [_fallback_uuid7() for _ in range(100)]
    assert values == sorted(values)
    assert len(set(values)) == len(values)
    assert {_timestamp_ms(v) for v in values} <= {frozen // 1_000_000}


def test_the_fallback_does_not_go_back_when_the_clock_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1_800_000_000_500 * 1_000_000]
    monkeypatch.setattr(uuid7_module, "_clock_ns", lambda: now[0])
    first = _fallback_uuid7()
    now[0] -= 400 * 1_000_000  # the clock steps back 400 ms
    second = _fallback_uuid7()
    assert second > first
    assert _timestamp_ms(second) == _timestamp_ms(first)


def test_the_fallback_borrows_the_next_millisecond_when_the_counter_runs_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frozen = 1_800_000_001_000 * 1_000_000
    monkeypatch.setattr(uuid7_module, "_clock_ns", lambda: frozen)
    first = _fallback_uuid7()
    monkeypatch.setattr(uuid7_module, "_last_random", uuid7_module._RANDOM_MASK)
    second = _fallback_uuid7()
    assert second > first
    assert _timestamp_ms(second) == frozen // 1_000_000 + 1
