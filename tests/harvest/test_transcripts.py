"""Transcript parsing for Claude Code and Codex session files."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import pytest

from engram.harvest import (
    detect_format,
    iter_transcript_files,
    parse_transcript,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "harvest"
CLAUDE_FIXTURE = FIXTURES / "claude_code_session.jsonl"
CODEX_FIXTURE = FIXTURES / "codex_rollout.jsonl"


def test_detect_format_claude_code() -> None:
    assert detect_format(CLAUDE_FIXTURE) == "claude-code"


def test_detect_format_codex() -> None:
    assert detect_format(CODEX_FIXTURE) == "codex"


def test_detect_format_plain_text_is_none(tmp_path: Path) -> None:
    plain = tmp_path / "notes.txt"
    plain.write_text("just some words\nand more words\n", encoding="utf-8")
    assert detect_format(plain) is None


def test_claude_code_turns_keep_text_and_drop_thinking_and_tool_results() -> None:
    parsed = parse_transcript(CLAUDE_FIXTURE)
    assert parsed.format == "claude-code"
    assert parsed.session_id == "sess-cc-1"
    texts = [(turn.message_id, turn.role, turn.text) for turn in parsed.turns]
    assert texts == [
        ("u-1", "user", "Plain string question about widgets"),
        ("a-1", "assistant", "First text block.\nSecond text block."),
        ("u-2", "user", "Follow-up with a block"),
        ("a-2", "assistant", "Saving a lesson."),
        ("a-3", "assistant", "Sidechain note."),
    ]
    assert "Injected skill body" not in " ".join(turn.text for turn in parsed.turns)
    joined = " ".join(turn.text for turn in parsed.turns)
    assert "private reasoning" not in joined
    assert "tool output" not in joined


def test_claude_code_turn_metadata() -> None:
    parsed = parse_transcript(CLAUDE_FIXTURE)
    first = parsed.turns[0]
    assert first.session_id == "sess-cc-1"
    assert first.timestamp == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert [turn.is_sidechain for turn in parsed.turns] == [
        False,
        False,
        False,
        False,
        True,
    ]


def test_claude_code_capture_call_extracted() -> None:
    parsed = parse_transcript(CLAUDE_FIXTURE)
    assert len(parsed.capture_calls) == 1
    call = parsed.capture_calls[0]
    assert call.tool_name == "mcp__engram__capture_thought"
    assert call.content == "[Lesson] Widgets need gaskets"
    assert call.metadata == {"portability": "sensitive"}
    assert call.message_id == "a-2"
    assert call.session_id == "sess-cc-1"
    assert call.timestamp == datetime(2026, 1, 2, 3, 4, 30, tzinfo=UTC)


def test_claude_code_skips_bad_lines_and_counts_them() -> None:
    parsed = parse_transcript(CLAUDE_FIXTURE)
    # One non-JSON line plus one truncated final line; unknown types are
    # ignored without being counted.
    assert parsed.skipped_lines == 2


def test_codex_turns_use_event_messages_only() -> None:
    parsed = parse_transcript(CODEX_FIXTURE)
    assert parsed.format == "codex"
    assert parsed.session_id == "codex-sess-1"
    assert [(turn.role, turn.text) for turn in parsed.turns] == [
        ("user", "Codex user question"),
        ("assistant", "Codex agent answer"),
    ]
    assert parsed.capture_calls == []
    assert parsed.skipped_lines == 0
    joined = " ".join(turn.text for turn in parsed.turns)
    assert "duplicate" not in joined


def test_codex_message_id_is_session_and_line_number() -> None:
    parsed = parse_transcript(CODEX_FIXTURE)
    assert [turn.message_id for turn in parsed.turns] == [
        "codex-sess-1:2",
        "codex-sess-1:5",
    ]
    assert all(turn.session_id == "codex-sess-1" for turn in parsed.turns)
    assert all(not turn.is_sidechain for turn in parsed.turns)


def test_parse_is_stable_across_calls() -> None:
    first = parse_transcript(CLAUDE_FIXTURE)
    second = parse_transcript(CLAUDE_FIXTURE)
    assert first.turns == second.turns
    assert first.capture_calls == second.capture_calls


def test_iter_transcript_files_walks_directories_sorted(tmp_path: Path) -> None:
    nested = tmp_path / "root" / "sub"
    nested.mkdir(parents=True)
    (tmp_path / "root" / "b.jsonl").write_text("{}\n", encoding="utf-8")
    (nested / "a.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "root" / "ignore.txt").write_text("x", encoding="utf-8")
    direct = tmp_path / "direct.jsonl"
    direct.write_text("{}\n", encoding="utf-8")

    found = list(iter_transcript_files([direct, tmp_path / "root"]))
    assert found == [direct, tmp_path / "root" / "b.jsonl", nested / "a.jsonl"]


def _write_lines(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _claude_line(**overrides: Any) -> str:
    record: dict[str, Any] = {
        "type": "assistant",
        "uuid": "u",
        "sessionId": "s",
        "isSidechain": False,
        "timestamp": "2026-01-02T03:04:05Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]},
    }
    record.update(overrides)
    return json.dumps({k: v for k, v in record.items() if v is not None})


def _codex_meta(session_id: str = "cx-1") -> str:
    return json.dumps(
        {
            "type": "session_meta",
            "timestamp": "2026-02-03T10:00:00Z",
            "payload": {"id": session_id},
        }
    )


def _codex_message(text: object = "hello", timestamp: str = "2026-02-03T10:00:02Z") -> str:
    return json.dumps(
        {
            "type": "event_msg",
            "timestamp": timestamp,
            "payload": {"type": "user_message", "message": text},
        }
    )


# --- Codex ---------------------------------------------------------------


def test_codex_unknown_line_type_is_ignored_not_skipped(tmp_path: Path) -> None:
    path = _write_lines(tmp_path / "r.jsonl", [_codex_meta(), '{"type":"weird"}', _codex_message()])
    parsed = parse_transcript(path)
    assert parsed.skipped_lines == 0
    assert len(parsed.turns) == 1


def test_codex_session_id_from_meta_when_meta_comes_first(tmp_path: Path) -> None:
    parsed = parse_transcript(
        _write_lines(tmp_path / "r.jsonl", [_codex_meta("cx-9"), _codex_message()])
    )
    assert parsed.session_id == "cx-9"
    assert parsed.turns[0].session_id == "cx-9"


def test_codex_session_id_falls_back_to_file_stem_without_meta(tmp_path: Path) -> None:
    parsed = parse_transcript(_write_lines(tmp_path / "rollout-x.jsonl", [_codex_message()]))
    assert parsed.session_id == "rollout-x"
    assert parsed.turns[0].session_id == parsed.session_id
    assert parsed.turns[0].message_id == "rollout-x:0"


def test_codex_meta_after_first_message_keeps_the_file_stem_for_both(
    tmp_path: Path,
) -> None:
    lines = [_codex_message("first"), _codex_meta("cx-late"), _codex_message("second")]
    parsed = parse_transcript(_write_lines(tmp_path / "rollout-y.jsonl", lines))
    assert parsed.session_id == "rollout-y"
    assert [turn.session_id for turn in parsed.turns] == ["rollout-y", "rollout-y"]


def test_codex_truncated_final_line_is_skipped(tmp_path: Path) -> None:
    path = tmp_path / "r.jsonl"
    truncated = '{"type":"event_msg","timestamp":"2026-02-03T10:00:09Z","payload":{"type":"agent'
    path.write_text(f"{_codex_meta()}\n{_codex_message('kept')}\n{truncated}", encoding="utf-8")
    parsed = parse_transcript(path)
    assert parsed.skipped_lines == 1
    assert [turn.text for turn in parsed.turns] == ["kept"]


@pytest.mark.parametrize("odd_type", [["event_msg"], {"k": "v"}, 3, None])
def test_codex_non_string_type_is_ignored_without_crashing(
    tmp_path: Path, odd_type: object
) -> None:
    odd = json.dumps({"type": odd_type, "timestamp": "2026-02-03T10:00:01Z", "payload": {}})
    path = _write_lines(tmp_path / "r.jsonl", [_codex_meta(), odd, _codex_message()])
    parsed = parse_transcript(path)
    assert parsed.skipped_lines == 0
    assert [turn.text for turn in parsed.turns] == ["hello"]


@pytest.mark.parametrize(
    "bad_line",
    [
        json.dumps({"type": "event_msg", "timestamp": "2026-02-03T10:00:00Z", "payload": "x"}),
        _codex_message(text=42),
        _codex_message(timestamp="not a time"),
        '{"type":"event_msg","timestamp":"2026-02-03T10:00:00Z","payload":{"type":"user_mess',
    ],
)
def test_codex_malformed_lines_count_once_and_parsing_continues(
    tmp_path: Path, bad_line: str
) -> None:
    path = _write_lines(
        tmp_path / "r.jsonl",
        [_codex_meta(), _codex_message("first"), bad_line, _codex_message("second")],
    )
    parsed = parse_transcript(path)
    assert parsed.skipped_lines == 1
    assert [turn.text for turn in parsed.turns] == ["first", "second"]


# --- Claude Code wrong shapes -------------------------------------------


@pytest.mark.parametrize(
    "bad_line",
    [
        _claude_line(uuid=None),
        _claude_line(sessionId=None),
        _claude_line(timestamp="not a time"),
        _claude_line(message="a string, not an object"),
    ],
)
def test_claude_wrong_shape_line_is_skipped_and_counted(tmp_path: Path, bad_line: str) -> None:
    path = _write_lines(tmp_path / "s.jsonl", [_claude_line(uuid="ok"), bad_line])
    parsed = parse_transcript(path)
    assert parsed.skipped_lines == 1
    assert [turn.message_id for turn in parsed.turns] == ["ok"]


def test_claude_meta_message_is_ignored_without_counting(tmp_path: Path) -> None:
    meta = _claude_line(uuid="meta", isMeta=True, type="user")
    parsed = parse_transcript(_write_lines(tmp_path / "s.jsonl", [_claude_line(), meta]))
    assert parsed.skipped_lines == 0
    assert [turn.message_id for turn in parsed.turns] == ["u"]


@pytest.mark.parametrize(
    ("flag", "expected"),
    [(True, True), (False, False), (None, False), ("true", False), ("false", False), (1, False)],
)
def test_only_json_true_marks_a_sidechain(tmp_path: Path, flag: object, expected: bool) -> None:
    # None drops the key, so that case is a line with no isSidechain at all.
    line = _claude_line(isSidechain=flag)
    parsed = parse_transcript(_write_lines(tmp_path / "s.jsonl", [line]))
    assert [turn.is_sidechain for turn in parsed.turns] == [expected]


def test_claude_meta_flag_on_an_assistant_line_keeps_the_turn(tmp_path: Path) -> None:
    # Only user lines are client-injected; the flag does not drop agent text.
    line = _claude_line(uuid="a-meta", isMeta=True)
    parsed = parse_transcript(_write_lines(tmp_path / "s.jsonl", [line]))
    assert [turn.message_id for turn in parsed.turns] == ["a-meta"]


@pytest.mark.parametrize("odd_type", [["user"], {"k": "v"}, 3])
def test_claude_non_string_type_is_ignored_without_crashing(
    tmp_path: Path, odd_type: object
) -> None:
    odd = json.dumps({"type": odd_type, "sessionId": "s", "uuid": "x"})
    path = _write_lines(tmp_path / "s.jsonl", [odd, _claude_line(), odd])
    assert detect_format(path) == "claude-code"
    parsed = parse_transcript(path)
    assert parsed.skipped_lines == 0
    assert [turn.message_id for turn in parsed.turns] == ["u"]


def _capture_line(tool_input: object, name: str = "mcp__engram__capture_thought") -> str:
    return _claude_line(
        message={
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "t", "name": name, "input": tool_input}],
        }
    )


@pytest.mark.parametrize("metadata", [None, "not a dict", 7])
def test_capture_call_without_dict_metadata_gets_empty_metadata(
    tmp_path: Path, metadata: object
) -> None:
    payload: dict[str, Any] = {"content": "[Lesson] x"}
    if metadata is not None:
        payload["metadata"] = metadata
    parsed = parse_transcript(_write_lines(tmp_path / "s.jsonl", [_capture_line(payload)]))
    assert [call.metadata for call in parsed.capture_calls] == [{}]


def test_capture_call_with_non_string_content_is_ignored(tmp_path: Path) -> None:
    parsed = parse_transcript(_write_lines(tmp_path / "s.jsonl", [_capture_line({"content": 5})]))
    assert parsed.capture_calls == []


def test_tool_use_with_another_name_is_not_a_capture_call(tmp_path: Path) -> None:
    line = _capture_line({"content": "x"}, name="mcp__engram__search_thoughts")
    parsed = parse_transcript(_write_lines(tmp_path / "s.jsonl", [line]))
    assert parsed.capture_calls == []


def test_capture_call_on_a_line_with_no_text_still_yields_the_call(
    tmp_path: Path,
) -> None:
    parsed = parse_transcript(
        _write_lines(tmp_path / "s.jsonl", [_capture_line({"content": "[Lesson] y"})])
    )
    assert parsed.turns == []
    assert [call.content for call in parsed.capture_calls] == ["[Lesson] y"]


@pytest.mark.parametrize(
    "content",
    [
        [{"type": "thinking", "thinking": "only thoughts"}],
        [{"type": "tool_result", "tool_use_id": "t", "content": "only output"}],
        [{"type": "tool_use", "id": "t", "name": "Bash", "input": {}}],
        [{"type": "text", "text": "   "}],
        "",
    ],
)
@pytest.mark.parametrize("line_type", ["user", "assistant"])
def test_message_with_no_text_yields_no_turn(
    tmp_path: Path, content: object, line_type: str
) -> None:
    line = _claude_line(type=line_type, message={"role": line_type, "content": content})
    parsed = parse_transcript(_write_lines(tmp_path / "s.jsonl", [line]))
    assert parsed.turns == []
    assert parsed.skipped_lines == 0


# --- Timestamps, detection, streaming -----------------------------------


def test_naive_timestamp_is_read_as_utc(tmp_path: Path) -> None:
    line = _claude_line(timestamp="2026-01-02T03:04:05")
    parsed = parse_transcript(_write_lines(tmp_path / "s.jsonl", [line]))
    assert parsed.turns[0].timestamp == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def test_detect_format_skips_leading_non_json_lines(tmp_path: Path) -> None:
    path = _write_lines(tmp_path / "s.jsonl", ["garbage", "{broken", _claude_line()])
    assert detect_format(path) == "claude-code"


def test_detect_format_finds_claude_after_many_non_message_lines(
    tmp_path: Path,
) -> None:
    filler = json.dumps({"type": "file-history-snapshot", "sessionId": "s"})
    path = _write_lines(tmp_path / "s.jsonl", [filler] * 25 + [_claude_line()])
    assert detect_format(path) == "claude-code"


def test_detect_format_identifies_claude_from_a_non_message_line(
    tmp_path: Path,
) -> None:
    summary = json.dumps({"type": "summary", "sessionId": "s", "summary": "x"})
    assert detect_format(_write_lines(tmp_path / "s.jsonl", [summary])) == "claude-code"


def test_detect_format_gives_up_after_200_lines(tmp_path: Path) -> None:
    unknown = json.dumps({"hello": "world"})
    path = _write_lines(tmp_path / "s.jsonl", [unknown] * 200 + [_claude_line()])
    assert detect_format(path) is None


def test_detect_format_still_reads_the_200th_line(tmp_path: Path) -> None:
    unknown = json.dumps({"hello": "world"})
    path = _write_lines(tmp_path / "s.jsonl", [unknown] * 199 + [_claude_line()])
    assert detect_format(path) == "claude-code"


def test_detect_format_counts_blank_and_non_json_lines_toward_the_limit(
    tmp_path: Path,
) -> None:
    path = _write_lines(tmp_path / "s.jsonl", ["", "not json"] * 100 + [_claude_line()])
    assert detect_format(path) is None


def test_detect_format_unrecognised_objects_give_none(tmp_path: Path) -> None:
    path = _write_lines(tmp_path / "s.jsonl", [json.dumps({"a": 1}), json.dumps([1, 2])])
    assert detect_format(path) is None


def test_unrecognised_file_counts_every_non_blank_line_as_skipped(
    tmp_path: Path,
) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("one\n\ntwo\nthree\n", encoding="utf-8")
    parsed = parse_transcript(path)
    assert parsed.skipped_lines == 3
    assert parsed.turns == []


class _StreamOnlyHandle:
    """File handle proxy that allows iteration and refuses whole-file reads."""

    def __init__(self, handle: IO[str]) -> None:
        self._handle = handle

    def __enter__(self) -> _StreamOnlyHandle:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._handle.close()

    def __iter__(self) -> Iterator[str]:
        return iter(self._handle)

    def read(self, *_args: object) -> str:
        raise AssertionError("whole-file read")

    readlines = read


def test_parse_streams_and_never_reads_the_whole_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("whole-file read")

    real_open = Path.open

    def stream_only(self: Path, *args: Any, **kwargs: Any) -> _StreamOnlyHandle:
        return _StreamOnlyHandle(real_open(self, *args, **kwargs))

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", refuse)
        patch.setattr(Path, "read_bytes", refuse)
        patch.setattr(Path, "open", stream_only)
        parsed = parse_transcript(CLAUDE_FIXTURE)
    assert len(parsed.turns) == 5


def test_invalid_utf8_byte_does_not_raise(tmp_path: Path) -> None:
    path = tmp_path / "s.jsonl"
    good = _claude_line(message={"role": "assistant", "content": "ok"})
    bad_text = _claude_line(uuid="b", message={"role": "assistant", "content": "cafXok"})
    path.write_bytes(good.encode() + b"\n" + bad_text.encode().replace(b"X", b"\xff") + b"\n")
    parsed = parse_transcript(path)
    assert parsed.format == "claude-code"
    assert [turn.text for turn in parsed.turns] == ["ok", "caf�ok"]


def test_iter_transcript_files_order_is_sorted_not_filesystem_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    names = ["c.jsonl", "a.jsonl", "b.jsonl"]
    for name in names:
        (root / name).write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(Path, "rglob", lambda self, pattern: iter([root / n for n in names]))
    assert [path.name for path in iter_transcript_files([root])] == [
        "a.jsonl",
        "b.jsonl",
        "c.jsonl",
    ]


def test_a_deeply_nested_line_is_skipped_and_the_rest_is_parsed(tmp_path: Path) -> None:
    # Too deep for the json module: it raises RecursionError, not a decode error. It comes
    # first, so format detection reads past it as well.
    nested = "[" * 50_000 + "]" * 50_000
    good = _claude_line(message={"role": "assistant", "content": "still here"})
    path = _write_lines(tmp_path / "s.jsonl", [nested, good])
    parsed = parse_transcript(path)
    assert parsed.format == "claude-code"
    assert parsed.skipped_lines == 1
    assert [turn.text for turn in parsed.turns] == ["still here"]
