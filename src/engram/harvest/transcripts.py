"""Streaming transcript parsing, with the client formats supplied by reader adapters.

Each client writes its session transcripts in its own JSON-lines shape. A
:class:`TranscriptReader` knows one shape: it says whether a line identifies its format and
turns each line into turns and capture calls. Readers are found through the
``engram.transcript_readers`` entry-point group, so a client is added by installing an
adapter, with nothing here changed; the ones engram ships live in ``engram.adapters``.

Transcripts are untrusted user data. A line that is not JSON, a truncated last line, or a
line its reader calls malformed is skipped and counted; a line its reader does not use is
ignored without being counted. Files are read one line at a time and never loaded whole.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from importlib.metadata import entry_points
from itertools import islice
from pathlib import Path
from typing import Any, Final, Literal, Protocol, runtime_checkable

from engram.errors import HarvestError

#: The entry-point group a transcript reader adapter registers under.
READER_ENTRY_POINT_GROUP: Final[str] = "engram.transcript_readers"

_PEEK_LINES = 200


@dataclass(frozen=True)
class Turn:
    """One user or assistant message with its text content."""

    session_id: str
    message_id: str
    timestamp: datetime
    role: Literal["user", "assistant"]
    text: str
    is_sidechain: bool


@dataclass(frozen=True)
class CaptureCall:
    """A capture_thought tool call the agent already made in the session."""

    session_id: str
    message_id: str
    timestamp: datetime
    tool_name: str
    content: str
    metadata: dict[str, Any]


@dataclass
class ParsedTranscript:
    """Result of parsing one transcript file."""

    path: Path
    #: The name of the reader that recognised the file; None when none did.
    format: str | None
    session_id: str | None
    turns: list[Turn] = field(default_factory=list)
    capture_calls: list[CaptureCall] = field(default_factory=list)
    skipped_lines: int = 0


@runtime_checkable
class TranscriptReader(Protocol):
    """One client's transcript format: how to recognise it and how to read its lines."""

    #: The format's name, recorded as ``ParsedTranscript.format``; unique among readers.
    name: str

    def identifies(self, record: dict[str, Any]) -> bool:
        """Whether this line, a JSON object, shows the file is in this format."""
        ...

    def read(self, record: dict[str, Any], line_number: int, parsed: ParsedTranscript) -> bool:
        """Add what the line holds to ``parsed``; False when the line is malformed.

        A line the format defines but this reader does not use returns True.
        """
        ...


def _load_object(line: str) -> dict[str, Any] | None:
    """Parse one line into a JSON object, or None if it is not one.

    A line nested too deeply for the json module raises RecursionError rather than a
    decode error; it is not an object either.
    """
    stripped = line.strip()
    if not stripped:
        return None
    try:
        value = json.loads(stripped)
    except (json.JSONDecodeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def record_type(record: dict[str, Any]) -> str | None:
    """The line's ``type`` if it is a string; other values are unknown."""
    value = record.get("type")
    return value if isinstance(value, str) else None


def _open_lines(path: Path) -> Iterator[str]:
    with path.open(encoding="utf-8", errors="replace") as handle:
        yield from handle


def parse_timestamp(raw: object) -> datetime | None:
    """An ISO 8601 timestamp, ``Z`` accepted, as an aware datetime; None when it is not one."""
    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@cache
def transcript_readers() -> tuple[TranscriptReader, ...]:
    """Every installed reader, in the order of their entry-point names.

    Raises:
        HarvestError: when an installed reader cannot be loaded, is not a reader, or
            shares its name with another.
    """
    found = sorted(entry_points(group=READER_ENTRY_POINT_GROUP), key=lambda ep: ep.name)
    readers: list[TranscriptReader] = []
    for point in found:
        try:
            reader = point.load()
        except Exception as exc:  # an adapter is third-party code; name it in the error
            msg = f"transcript reader {point.name} ({point.value}) could not be loaded: {exc}"
            raise HarvestError(msg) from exc
        if not isinstance(reader, TranscriptReader):
            msg = f"transcript reader {point.name} ({point.value}) is not a TranscriptReader"
            raise HarvestError(msg)
        readers.append(reader)
    names = [reader.name for reader in readers]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        msg = f"more than one transcript reader is named {', '.join(repeated)}"
        raise HarvestError(msg)
    return tuple(readers)


def _detect(path: Path, readers: Sequence[TranscriptReader]) -> TranscriptReader | None:
    for line in islice(_open_lines(path), _PEEK_LINES):
        record = _load_object(line)
        if record is None:
            continue
        for reader in readers:
            if reader.identifies(record):
                return reader
    return None


def detect_format(path: Path, readers: Sequence[TranscriptReader] | None = None) -> str | None:
    """The name of the format of ``path``, from the first line a reader recognises.

    Reads at most ``_PEEK_LINES`` lines of any kind; readers are asked in order.
    """
    reader = _detect(path, transcript_readers() if readers is None else readers)
    return reader.name if reader is not None else None


def iter_transcript_files(paths: Sequence[Path]) -> Iterator[Path]:
    """Yield files as given; walk directories for ``*.jsonl``, sorted."""
    for path in paths:
        if path.is_dir():
            yield from sorted(path.rglob("*.jsonl"))
        else:
            yield path


def parse_transcript(
    path: Path, readers: Sequence[TranscriptReader] | None = None
) -> ParsedTranscript:
    """Parse a transcript file into turns and capture calls, with the reader that knows it."""
    reader = _detect(path, transcript_readers() if readers is None else readers)
    parsed = ParsedTranscript(path=path, format=None, session_id=None)
    if reader is None:
        parsed.skipped_lines = sum(1 for line in _open_lines(path) if line.strip())
        return parsed
    parsed.format = reader.name
    for line_number, line in enumerate(_open_lines(path)):
        if not line.strip():
            continue
        record = _load_object(line)
        if record is None or not reader.read(record, line_number, parsed):
            parsed.skipped_lines += 1
    return parsed


__all__ = [
    "READER_ENTRY_POINT_GROUP",
    "CaptureCall",
    "ParsedTranscript",
    "TranscriptReader",
    "Turn",
    "detect_format",
    "iter_transcript_files",
    "parse_timestamp",
    "parse_transcript",
    "record_type",
    "transcript_readers",
]
