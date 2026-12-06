"""Redaction of secret-shaped strings before text is stored or sent anywhere.

Patterns run in a fixed order: the multi-line private key block first, then
the specific token shapes, then an ``Authorization`` header's credentials, then
the generic ``key = value`` assignment last so a value that an earlier pattern
already replaced is not matched twice.
"""

from __future__ import annotations

import re

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)
# A truncated block (header with no END line) redacts to the end of the text.
_PRIVATE_KEY_UNTERMINATED = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*")

_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("anthropic", re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")),
    (
        "openai",
        re.compile(r"sk-(?:proj|svcacct|admin)-[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9]{20,}"),
    ),
    (
        "github",
        re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,}"),
    ),
    ("aws", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("slack", re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}")),
    (
        "jwt",
        re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ),
)

# Keeps the header name, the scheme and any quotes, and redacts the credentials:
# the run after ``Bearer`` or ``Basic`` up to whitespace, a quote or a backslash.
# The name, its separator and the value may each be quoted, plainly or with a
# backslash as inside a JSON string. ``Bearer`` alone, with no header, is prose.
_AUTHORIZATION = re.compile(
    r"(?i)(?P<head>(?<![A-Za-z0-9])authorization(?:\\?[\"'])?\s*[:=]\s*"
    r"(?:\\?[\"'])?\s*(?:bearer|basic)\s+)"
    r"(?!\[REDACTED:)[^\s\"'\\]+"
)

# Keeps the key name, separator and any quotes, and redacts the value. The
# lookbehind lets ``DB_PASSWORD=`` and ``GITHUB_TOKEN=`` match while a key name
# that is the tail of a longer word (``mytoken=``) does not. A value that opens
# with a quote is the run up to the matching closing quote, or to the end of
# its line when there is none; a backslash-escaped character is part of the
# run, and the closing quote stays outside the marker. A value that opens with
# a backslash-escaped quote, as in a JSON object printed inside a JSON string,
# runs up to the same escaped quote. An unquoted value is ``\S{8,}``. Each
# skips a value an earlier pattern has already replaced.
_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"(?P<key>(?:api[_-]?key|secret|token|password|passwd)(?:\\?[\"'])?\s*[:=]\s*)"
    r"(?:(?P<escaped>\\(?P<equote>[\"']))(?!\[REDACTED:)(?:(?!\\(?P=equote))[^\n]){8,}"
    r"|(?P<quote>[\"'])(?!\[REDACTED:)(?:\\.|(?!(?P=quote))[^\n\\]){8,}"
    r"|(?![\"']|\\[\"'])(?!\[REDACTED:)\S{8,})"
)


def _redact_authorization(match: re.Match[str]) -> str:
    return match.group("head") + _marker("authorization")


def _redact_assignment(match: re.Match[str]) -> str:
    opening = match.group("escaped") or match.group("quote") or ""
    return match.group("key") + opening + _marker("assignment")


def _marker(kind: str) -> str:
    return f"[REDACTED:{kind}]"


def redact(text: str) -> tuple[str, list[str]]:
    """Return ``text`` with secrets replaced and the kinds found.

    Each kind appears once, ordered by where its first match sits in the
    original ``text``.
    """
    first_offsets: dict[str, int] = {}

    def note(kind: str, pattern: re.Pattern[str]) -> None:
        # A pattern can match only after an earlier replacement, for example
        # a key name glued to a token that became a marker; with no match in
        # the input, that kind sorts last.
        match = pattern.search(text)
        first_offsets.setdefault(kind, match.start() if match else len(text))

    def apply(kind: str, pattern: re.Pattern[str], current: str) -> str:
        result, count = pattern.subn(_marker(kind), current)
        if count:
            note(kind, pattern)
        return result

    redacted = apply("private-key", _PRIVATE_KEY, text)
    redacted = apply("private-key", _PRIVATE_KEY_UNTERMINATED, redacted)
    for kind, pattern in _TOKEN_PATTERNS:
        redacted = apply(kind, pattern, redacted)

    redacted, count = _AUTHORIZATION.subn(_redact_authorization, redacted)
    if count:
        note("authorization", _AUTHORIZATION)
    redacted, count = _ASSIGNMENT.subn(_redact_assignment, redacted)
    if count:
        note("assignment", _ASSIGNMENT)

    return redacted, sorted(first_offsets, key=lambda kind: first_offsets[kind])
