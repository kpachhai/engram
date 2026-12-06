"""Time-ordered UUIDs (RFC 9562 version 7) for thought and bundle ids.

A UUIDv7 starts with a 48-bit Unix timestamp in milliseconds, so ids sort by creation
time, and fills the rest with random bits around the version (``7``) and variant
(``10``) fields. Python 3.14 ships :func:`uuid.uuid7`, which is used when present;
earlier versions use the implementation below.

Within one millisecond the ids this process mints still increase: the 74 random bits
are read as one counter and the next id adds one to it (RFC 9562, section 6.2, method
2). A clock that steps backwards keeps the last timestamp rather than going back with
it, so the order holds across that too.
"""

from __future__ import annotations

import secrets
import threading
import time
import uuid
from collections.abc import Callable
from typing import Final

_RANDOM_BITS: Final[int] = 74
_RAND_B_BITS: Final[int] = 62
_RANDOM_MASK: Final[int] = (1 << _RANDOM_BITS) - 1
_RAND_B_MASK: Final[int] = (1 << _RAND_B_BITS) - 1
_TIMESTAMP_MASK: Final[int] = (1 << 48) - 1

#: The clock the fallback reads; a module attribute so tests can hold it still.
_clock_ns: Callable[[], int] = time.time_ns

_lock = threading.Lock()
_last_ms = -1
_last_random = 0


def _fallback_uuid7() -> uuid.UUID:
    global _last_ms, _last_random
    with _lock:
        now_ms = _clock_ns() // 1_000_000
        if now_ms > _last_ms:
            _last_ms, _last_random = now_ms, secrets.randbits(_RANDOM_BITS)
        elif _last_random < _RANDOM_MASK:
            _last_random += 1
        else:  # the counter ran out within one millisecond: borrow the next one
            _last_ms, _last_random = _last_ms + 1, secrets.randbits(_RANDOM_BITS)
        timestamp, counter = _last_ms & _TIMESTAMP_MASK, _last_random
    value = (
        (timestamp << 80)
        | (0x7 << 76)
        | ((counter >> _RAND_B_BITS) << 64)
        | (0b10 << 62)
        | (counter & _RAND_B_MASK)
    )
    return uuid.UUID(int=value)


_stdlib_uuid7: Callable[[], uuid.UUID] | None = getattr(uuid, "uuid7", None)


def uuid7() -> uuid.UUID:
    """Return a new UUIDv7, later in sort order than every earlier one from this process."""
    if _stdlib_uuid7 is not None:
        return _stdlib_uuid7()
    return _fallback_uuid7()


__all__ = ["uuid7"]
