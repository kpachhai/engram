"""The transcript-reader seam: how harvest finds the readers, and what it does with a bad one."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from engram.adapters.claude_code import READER as CLAUDE_CODE
from engram.adapters.codex import READER as CODEX
from engram.errors import HarvestError
from engram.harvest import transcripts
from engram.harvest.transcripts import (
    READER_ENTRY_POINT_GROUP,
    ParsedTranscript,
    TranscriptReader,
    Turn,
    detect_format,
    parse_timestamp,
    parse_transcript,
    transcript_readers,
)

SRC = Path(__file__).resolve().parents[2] / "src" / "engram"


@pytest.fixture(autouse=True)
def _fresh_readers() -> Iterator[None]:
    transcript_readers.cache_clear()
    yield
    transcript_readers.cache_clear()


class _NoteReader:
    """A reader for a made-up format: every line has a ``note`` string."""

    name = "notes"

    def identifies(self, record: dict[str, Any]) -> bool:
        return isinstance(record.get("note"), str)

    def read(self, record: dict[str, Any], line_number: int, parsed: ParsedTranscript) -> bool:
        note = record.get("note")
        if not isinstance(note, str) or not note:
            return False
        parsed.session_id = parsed.session_id or "notes"
        parsed.turns.append(
            Turn(
                session_id="notes",
                message_id=f"n{line_number}",
                timestamp=datetime(2026, 1, 1, tzinfo=UTC),
                role="user",
                text=note,
                is_sidechain=False,
            )
        )
        return True


class _FakePoint:
    def __init__(self, name: str, value: object) -> None:
        self.name = name
        self.value = f"fake.module:{name}"
        self._value = value

    def load(self) -> object:
        if isinstance(self._value, Exception):
            raise self._value
        return self._value


def _install(monkeypatch: pytest.MonkeyPatch, *points: _FakePoint) -> None:
    def fake_entry_points(*, group: str) -> list[_FakePoint]:
        assert group == READER_ENTRY_POINT_GROUP
        return list(points)

    monkeypatch.setattr(transcripts, "entry_points", fake_entry_points)


def test_the_shipped_readers_are_registered_and_claude_code_is_asked_first() -> None:
    names = [reader.name for reader in transcript_readers()]
    assert names == ["claude-code", "codex"]
    assert transcript_readers() == (CLAUDE_CODE, CODEX)
    for reader in transcript_readers():
        assert isinstance(reader, TranscriptReader)


def test_a_reader_passed_in_parses_a_format_the_shipped_ones_do_not_know(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text(
        json.dumps({"note": "first"}) + "\n" + json.dumps({"note": ""}) + "\nnot json\n",
        encoding="utf-8",
    )

    assert detect_format(path) is None
    assert detect_format(path, readers=[_NoteReader()]) == "notes"
    parsed = parse_transcript(path, readers=[_NoteReader()])

    assert parsed.format == "notes"
    assert [turn.text for turn in parsed.turns] == ["first"]
    assert parsed.skipped_lines == 2


def test_an_installed_reader_is_found_through_the_entry_point_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, _FakePoint("notes", _NoteReader()))
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"note": "hello"}) + "\n", encoding="utf-8")

    assert parse_transcript(path).format == "notes"


def test_a_file_no_reader_recognises_has_no_format_and_every_line_skipped(
    tmp_path: Path,
) -> None:
    path = tmp_path / "s.jsonl"
    path.write_text('{"a": 1}\n\n[1, 2]\n', encoding="utf-8")

    parsed = parse_transcript(path)

    assert parsed.format is None
    assert parsed.turns == []
    assert parsed.skipped_lines == 2


@pytest.mark.parametrize(
    ("value", "words"),
    [
        (ImportError("no module named fake"), "could not be loaded: no module named fake"),
        (object(), "is not a TranscriptReader"),
    ],
)
def test_a_broken_reader_is_named_rather_than_skipped(
    monkeypatch: pytest.MonkeyPatch, value: object, words: str
) -> None:
    _install(monkeypatch, _FakePoint("notes", _NoteReader()), _FakePoint("broken", value))

    with pytest.raises(
        HarvestError, match=re.escape(f"transcript reader broken (fake.module:broken) {words}")
    ):
        transcript_readers()


def test_two_readers_with_one_name_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _FakePoint("a", _NoteReader()), _FakePoint("b", _NoteReader()))

    with pytest.raises(HarvestError, match="more than one transcript reader is named notes"):
        transcript_readers()


def test_parse_timestamp_accepts_z_and_naive_and_refuses_the_rest() -> None:
    assert parse_timestamp("2026-01-02T03:04:05Z") == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert parse_timestamp("2026-01-02T03:04:05") == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert parse_timestamp("yesterday") is None
    assert parse_timestamp(1767323045) is None


def _core_files() -> list[Path]:
    return [
        path
        for path in SRC.rglob("*.py")
        if path.relative_to(SRC).parts[0] not in {"adapters", "cli"}
    ]


def test_no_core_module_names_a_client() -> None:
    # The CLI composes the adapters and may name them; nothing under it may. The secret
    # patterns in harvest/redact.py name the key's issuer, not a client, and use neither word.
    named = [
        f"{path.relative_to(SRC)}:{number}"
        for path in _core_files()
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1)
        if re.search(r"\b(claude|codex)\b", line, re.IGNORECASE)
    ]
    assert len(_core_files()) > 50
    assert named == []


def test_no_core_module_imports_an_adapter() -> None:
    importers = [
        str(path.relative_to(SRC))
        for path in _core_files()
        if re.search(r"^\s*(from|import) engram\.adapters", path.read_text(encoding="utf-8"), re.M)
    ]
    assert importers == []
