"""Refuse and record every network connection made while the test suite runs.

engram must never reach a remote server on its own, so the suite runs with every
internet-family socket refused: ``connect``, ``connect_ex`` and ``sendto`` on an
``AF_INET``/``AF_INET6`` socket, and name resolution through ``getaddrinfo``. Unix domain
sockets, which the daemon and its proxy use, are untouched. Loopback is refused too: a
local LLM endpoint is still a model engram would be calling by itself.

Refusing is not enough on its own, because some callers swallow the error (fastmcp's
update check "fails silently"). So every attempt is also recorded, in-process and, for
child processes, as a line appended to the file named by :data:`LOG_ENV`. The conftest
fails the test that made the attempt, whether or not anything noticed the refusal.

Child processes pick the guard up through ``sitecustomize.py`` in this directory, which
the conftest prepends to ``PYTHONPATH``.
"""

from __future__ import annotations

import os
import socket
import traceback
from typing import Any

#: Environment variable naming the file child processes append attempts to.
LOG_ENV = "ENGRAM_OFFLINE_GUARD_LOG"

_INET_FAMILIES = {socket.AF_INET, socket.AF_INET6}

#: Attempts recorded in this process, oldest first.
attempts: list[str] = []

#: Cleared for tests that are allowed the network (the ``integration`` marker).
enabled = True

_installed = False


class NetworkBlockedError(ConnectionRefusedError):
    """Raised in place of a network connection while the offline guard is active."""


def _record(what: str) -> None:
    stack = "".join(traceback.format_stack(limit=12)[:-2])
    entry = f"{what}\n{stack}"
    attempts.append(entry)
    log_path = os.environ.get(LOG_ENV)
    if log_path:
        # One line per attempt; the stack stays in-process where it is readable.
        with open(log_path, "a", encoding="utf-8") as fh:  # noqa: PTH123 - no engram import here
            fh.write(f"pid={os.getpid()} {what}\n")


def _refuse(what: str) -> NetworkBlockedError:
    _record(what)
    return NetworkBlockedError(f"engram offline guard: network access refused: {what}")


def install() -> None:
    """Patch the socket module. Idempotent."""
    global _installed
    if _installed:
        return
    _installed = True

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_sendto = socket.socket.sendto
    real_getaddrinfo = socket.getaddrinfo

    def connect(self: socket.socket, address: Any) -> None:
        if enabled and self.family in _INET_FAMILIES:
            raise _refuse(f"connect {address!r}")
        real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        if enabled and self.family in _INET_FAMILIES:
            _record(f"connect_ex {address!r}")
            return 111  # ECONNREFUSED
        return real_connect_ex(self, address)

    def sendto(self: socket.socket, *args: Any) -> int:
        if enabled and self.family in _INET_FAMILIES:
            raise _refuse(f"sendto {args[-1]!r}")
        return real_sendto(self, *args)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if enabled and host is not None:
            raise _refuse(f"getaddrinfo {host!r}")
        return real_getaddrinfo(host, *args, **kwargs)

    socket.socket.connect = connect  # type: ignore[method-assign,assignment]
    socket.socket.connect_ex = connect_ex  # type: ignore[method-assign,assignment]
    socket.socket.sendto = sendto  # type: ignore[method-assign,assignment]
    socket.getaddrinfo = getaddrinfo
