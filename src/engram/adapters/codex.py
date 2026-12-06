"""Transcript reader for Codex session files.

A Codex line carries a known ``type``, a ``timestamp`` and a dict ``payload``. The
session id comes from ``session_meta``; turns come from ``event_msg`` user and agent
messages, and each turn's id is the session id and the line number, since the format
gives messages none of their own.
"""

from __future__ import annotations

from typing import Any, Final, Literal

from engram.harvest.transcripts import ParsedTranscript, Turn, parse_timestamp, record_type

_TYPES: Final = frozenset({"session_meta", "event_msg", "response_item", "turn_context"})
_ROLES: Final[dict[str, Literal["user", "assistant"]]] = {
    "user_message": "user",
    "agent_message": "assistant",
}


class CodexReader:
    """Reads Codex's JSON-lines session transcripts."""

    name = "codex"

    def identifies(self, record: dict[str, Any]) -> bool:
        """A line with a known ``type``, a ``timestamp`` and a dict ``payload``."""
        return (
            record_type(record) in _TYPES
            and isinstance(record.get("timestamp"), str)
            and isinstance(record.get("payload"), dict)
        )

    def read(self, record: dict[str, Any], line_number: int, parsed: ParsedTranscript) -> bool:
        """Add the line's turn and capture calls; False when a message line is malformed."""
        kind = record_type(record)
        if kind not in _TYPES:
            return True
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return False
        if kind == "session_meta":
            session_id = payload.get("id")
            if isinstance(session_id, str) and parsed.session_id is None:
                parsed.session_id = session_id
            return True
        if kind != "event_msg":
            return True
        role = _ROLES.get(str(payload.get("type")))
        if role is None:
            return True
        text = payload.get("message")
        timestamp = parse_timestamp(record.get("timestamp"))
        if not isinstance(text, str) or timestamp is None:
            return False
        if text.strip():
            if parsed.session_id is None:
                parsed.session_id = parsed.path.stem
            session_id = parsed.session_id
            parsed.turns.append(
                Turn(
                    session_id=session_id,
                    message_id=f"{session_id}:{line_number}",
                    timestamp=timestamp,
                    role=role,
                    text=text,
                    is_sidechain=False,
                )
            )
        return True


READER: Final = CodexReader()

__all__ = ["READER", "CodexReader"]
