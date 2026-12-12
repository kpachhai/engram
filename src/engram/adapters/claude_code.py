"""Transcript reader for Claude Code session files.

Every Claude Code line carries a string ``type`` and ``sessionId``, including the
non-message lines that can open a file. Only ``user`` and ``assistant`` lines hold
turns; the rest are ignored. A ``tool_use`` block calling a tool whose name ends in
``capture_thought`` is read as a capture the agent already made.
"""

from __future__ import annotations

from typing import Any, Final, Literal

from engram.harvest.transcripts import (
    CaptureCall,
    ParsedTranscript,
    Turn,
    parse_timestamp,
    record_type,
)

_MESSAGE_TYPES: Final = frozenset({"user", "assistant"})


def _text_and_calls(
    content: object,
) -> tuple[str, list[tuple[str, str, dict[str, Any]]]]:
    """Split message content into its text and its capture tool calls."""
    if isinstance(content, str):
        return content, []
    texts: list[str] = []
    calls: list[tuple[str, str, dict[str, Any]]] = []
    if not isinstance(content, list):
        return "", calls
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif block_type == "tool_use":
            name = block.get("name")
            tool_input = block.get("input")
            if (
                isinstance(name, str)
                and name.endswith("capture_thought")
                and isinstance(tool_input, dict)
                and isinstance(tool_input.get("content"), str)
            ):
                metadata = tool_input.get("metadata")
                calls.append(
                    (name, tool_input["content"], metadata if isinstance(metadata, dict) else {})
                )
    return "\n".join(texts), calls


class ClaudeCodeReader:
    """Reads Claude Code's JSON-lines session transcripts."""

    name = "claude-code"

    def identifies(self, record: dict[str, Any]) -> bool:
        """A line with a string ``type`` and ``sessionId``."""
        return record_type(record) is not None and isinstance(record.get("sessionId"), str)

    def read(self, record: dict[str, Any], line_number: int, parsed: ParsedTranscript) -> bool:
        """Add the line's turn and capture calls; False when a message line is malformed."""
        kind = record_type(record)
        if kind not in _MESSAGE_TYPES:
            return True
        if kind == "user" and record.get("isMeta") is True:
            return True  # injected by the client, not the user's words
        message = record.get("message")
        timestamp = parse_timestamp(record.get("timestamp"))
        message_id = record.get("uuid")
        session_id = record.get("sessionId")
        if (
            not isinstance(message, dict)
            or timestamp is None
            or not isinstance(message_id, str)
            or not isinstance(session_id, str)
        ):
            return False
        if parsed.session_id is None:
            parsed.session_id = session_id
        text, calls = _text_and_calls(message.get("content"))
        role: Literal["user", "assistant"] = "user" if kind == "user" else "assistant"
        if text.strip():
            parsed.turns.append(
                Turn(
                    session_id=session_id,
                    message_id=message_id,
                    timestamp=timestamp,
                    role=role,
                    text=text,
                    is_sidechain=record.get("isSidechain") is True,
                )
            )
        for tool_name, content, metadata in calls:
            parsed.capture_calls.append(
                CaptureCall(
                    session_id=session_id,
                    message_id=message_id,
                    timestamp=timestamp,
                    tool_name=tool_name,
                    content=content,
                    metadata=metadata,
                )
            )
        return True


READER: Final = ClaudeCodeReader()

__all__ = ["READER", "ClaudeCodeReader"]
