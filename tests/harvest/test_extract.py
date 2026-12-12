"""Deterministic extractors: marked paragraphs and capture calls become proposals."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from engram.config.models import HarvestConfig
from engram.harvest import (
    CaptureCall,
    Proposal,
    Turn,
    extract_capture_calls,
    extract_marked,
    parse_transcript,
    propose,
)
from engram.utils.fingerprint import compute_fingerprint

FILLER = "A" * 30
STAMP = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
LESSON = "[Lesson] Widgets need gaskets before the pressure test"
DECISION = "[Decision] Ship the gasket change with the next release"


def _turn(
    text: str,
    *,
    role: str = "assistant",
    sidechain: bool = False,
    message_id: str = "m-1",
    session_id: str = "s-1",
) -> Turn:
    return Turn(
        session_id=session_id,
        message_id=message_id,
        timestamp=STAMP,
        role="user" if role == "user" else "assistant",
        text=text,
        is_sidechain=sidechain,
    )


def _call(content: str, metadata: dict[str, Any] | None = None) -> CaptureCall:
    return CaptureCall(
        session_id="s-1",
        message_id="a-9",
        timestamp=STAMP,
        tool_name="mcp__engram__capture_thought",
        content=content,
        metadata=metadata if metadata is not None else {},
    )


def _contents(proposals: list[Proposal]) -> list[str]:
    return [proposal.content for proposal in proposals]


# === marked paragraphs ===


def test_marked_paragraphs_are_found_in_user_and_assistant_text() -> None:
    turns = [_turn(LESSON, role="user"), _turn(f"Some intro.\n\n{DECISION}", role="assistant")]
    proposals = extract_marked(turns, config=HarvestConfig())
    assert _contents(proposals) == [LESSON, DECISION]
    assert [proposal.prefix for proposal in proposals] == ["Lesson", "Decision"]
    assert all(proposal.kind == "marked" for proposal in proposals)


def test_a_paragraph_ends_at_a_blank_line() -> None:
    text = f"{LESSON}\nand the seals too\n   \nAn unrelated paragraph that follows."
    proposals = extract_marked([_turn(text)], config=HarvestConfig())
    assert _contents(proposals) == [f"{LESSON}\nand the seals too"]


def test_only_a_marker_that_opens_the_paragraph_counts() -> None:
    text = (
        f"Mid-sentence {LESSON} is not a marker.\n\n"
        f"First line of a paragraph\n{DECISION} on its second line"
    )
    assert extract_marked([_turn(text)], config=HarvestConfig()) == []


def test_a_non_canonical_bracket_is_ignored() -> None:
    text = "[TODO] remember to check the gasket supplier list\n\n[x] a checkbox item here"
    assert extract_marked([_turn(text)], config=HarvestConfig()) == []


def test_marker_case_is_folded_to_the_canonical_prefix() -> None:
    text = "  [lesson] widgets need gaskets before testing\n\n[action item] order more gaskets now"
    proposals = extract_marked([_turn(text)], config=HarvestConfig())
    assert [proposal.prefix for proposal in proposals] == ["Lesson", "Action Item"]
    assert _contents(proposals) == [
        "[Lesson] widgets need gaskets before testing",
        "[Action Item] order more gaskets now",
    ]


def test_sidechain_turns_are_ignored_unless_included() -> None:
    turns = [_turn(LESSON, sidechain=True), _turn(DECISION)]
    assert _contents(extract_marked(turns, config=HarvestConfig())) == [DECISION]
    included = extract_marked(turns, config=HarvestConfig(include_sidechains=True))
    assert _contents(included) == [LESSON, DECISION]


def test_paragraphs_shorter_than_min_chars_are_dropped() -> None:
    short = "[Note] too short"
    config = HarvestConfig(min_chars=len(short) + 1)
    assert extract_marked([_turn(short)], config=config) == []
    assert _contents(
        extract_marked([_turn(short)], config=HarvestConfig(min_chars=len(short)))
    ) == [short]


def test_paragraphs_longer_than_max_chars_are_trimmed() -> None:
    long_text = "[Lesson] " + "gasket " * 40
    proposals = extract_marked([_turn(long_text)], config=HarvestConfig(max_chars=100))
    (content,) = _contents(proposals)
    assert len(content) <= 100
    assert content.endswith(" [...]")
    assert content.startswith("[Lesson] gasket")
    exact = "[Lesson] " + "x" * 91
    assert _contents(extract_marked([_turn(exact)], config=HarvestConfig(max_chars=100))) == [exact]


def test_a_secret_cut_by_the_trim_is_redacted_first() -> None:
    # The token starts at offset 79 and the trim keeps 94 characters: trimming
    # first would keep "sk-ant-" plus 8 characters, too short for the token
    # pattern, so that fragment would leak.
    text = "[Lesson] " + "y" * 69 + f" sk-ant-{FILLER}"
    proposals = extract_marked([_turn(text)], config=HarvestConfig(max_chars=100))
    (proposal,) = proposals
    assert "sk-ant" not in proposal.content
    assert proposal.redactions == ["anthropic"]


def test_marked_proposals_are_never_more_portable_than_sensitive() -> None:
    proposals = extract_marked(
        [_turn(LESSON), _turn("[Domain] gasket suppliers we trust for the pump line")],
        config=HarvestConfig(),
    )
    assert [proposal.portability for proposal in proposals] == ["sensitive", "sensitive"]


# === fenced code ===


def _marked_in(text: str) -> list[str]:
    return _contents(extract_marked([_turn(text)], config=HarvestConfig()))


@pytest.mark.parametrize("fence", ["```", "~~~"])
def test_a_marker_inside_a_fence_proposes_nothing(fence: str) -> None:
    text = f"Two examples:\n\n{fence}text\n{LESSON}\n\n{DECISION}\n{fence}\n\nThat is all."
    assert _marked_in(text) == []


def test_a_marked_paragraph_before_a_fence_stops_at_the_fence() -> None:
    text = f"{LESSON}\n```py\nx = 1\n\ny = 2\n```"
    assert _marked_in(text) == [LESSON]


def test_an_unclosed_fence_runs_to_the_end_of_the_text() -> None:
    text = f"```\ncode\n\n{LESSON}\n\n{DECISION}"
    assert _marked_in(text) == []


def test_a_fence_closes_only_on_the_same_character_and_at_least_its_length() -> None:
    longer = f"````md\n```\n\n{LESSON}\n```\n````\n\n{DECISION}"
    assert _marked_in(longer) == [DECISION]
    mixed = f"~~~\n```\n\n{LESSON}\n~~~\n\n{DECISION}"
    assert _marked_in(mixed) == [DECISION]


def test_a_marked_paragraph_after_a_closed_fence_is_found() -> None:
    assert _marked_in(f"```\nx = 1\n```\n{DECISION}") == [DECISION]
    assert _marked_in(f"~~~\nx = 1\n   ~~~  \n\n{LESSON}") == [LESSON]


def test_a_closer_indented_four_spaces_does_not_close_the_fence() -> None:
    # CommonMark: four spaces of indent make the line fence content, not a closer.
    text = f"```\ncode\n    ```\n\n{LESSON}\n```\n\n{DECISION}"
    assert _marked_in(text) == [DECISION]


def test_an_opener_indented_four_spaces_does_not_open_a_fence() -> None:
    assert _marked_in(f"    ```\n\n{LESSON}") == [LESSON]
    assert _marked_in(f"   ```\n\n{LESSON}") == []


def test_a_backtick_run_with_a_backtick_after_it_is_inline_code() -> None:
    assert _marked_in(f"```x```\n\n{LESSON}") == [LESSON]
    # A tilde fence may hold backticks in its info string.
    assert _marked_in(f"~~~ with `code`\n{LESSON}\n~~~\n\n{DECISION}") == [DECISION]


def test_capture_calls_are_not_fence_aware() -> None:
    content = f"{LESSON}\n```\nexample\n```"
    (proposal,) = extract_capture_calls([_call(content)], config=HarvestConfig())
    assert proposal.content == content


def test_marked_proposals_carry_the_turn_metadata() -> None:
    turn = _turn(LESSON, message_id="u-7", session_id="sess-9")
    (proposal,) = extract_marked([turn], config=HarvestConfig(), transcript="session.jsonl")
    assert proposal.session_id == "sess-9"
    assert proposal.message_id == "u-7"
    assert proposal.timestamp == STAMP
    assert proposal.transcript == "session.jsonl"
    assert proposal.status == "pending"
    assert proposal.duplicate_of is None
    assert proposal.applied_id is None
    assert proposal.error is None
    assert proposal.redactions == []


# === capture calls ===


def test_capture_calls_keep_the_portability_the_call_chose() -> None:
    calls = [
        _call("[Lesson] Widgets need gaskets", {"portability": "portable"}),
        _call("[Decision] Keep gaskets in stock", {"portability": "block"}),
    ]
    proposals = extract_capture_calls(calls, config=HarvestConfig())
    assert [proposal.portability for proposal in proposals] == ["portable", "block"]
    assert [proposal.kind for proposal in proposals] == ["capture-call", "capture-call"]
    assert _contents(proposals) == [
        "[Lesson] Widgets need gaskets",
        "[Decision] Keep gaskets in stock",
    ]


@pytest.mark.parametrize("metadata", [{}, {"portability": "public"}, {"portability": 3}])
def test_capture_calls_without_a_valid_tier_default_to_sensitive(
    metadata: dict[str, Any],
) -> None:
    (proposal,) = extract_capture_calls(
        [_call("[Lesson] Widgets need gaskets", metadata)], config=HarvestConfig()
    )
    assert proposal.portability == "sensitive"


def test_capture_call_prefix_comes_from_metadata_then_the_marker() -> None:
    proposals = extract_capture_calls(
        [
            _call("Gaskets wear out after a year", {"prefix": "Lesson"}),
            _call("[Decision] Replace gaskets yearly"),
            _call("No marker and no prefix given"),
        ],
        config=HarvestConfig(),
    )
    assert [proposal.prefix for proposal in proposals] == ["Lesson", "Decision", "Note"]


def test_capture_calls_are_kept_verbatim_whatever_their_length() -> None:
    short = "[Note] ok"
    long_text = "[Lesson] " + "z" * 300
    proposals = extract_capture_calls(
        [_call(short), _call(long_text), _call("   ")],
        config=HarvestConfig(min_chars=50, max_chars=100),
    )
    assert _contents(proposals) == [short, long_text]


def test_capture_call_proposals_carry_the_call_metadata() -> None:
    (proposal,) = extract_capture_calls(
        [_call("[Lesson] Widgets need gaskets")], config=HarvestConfig(), transcript="s.jsonl"
    )
    assert (proposal.session_id, proposal.message_id, proposal.timestamp) == ("s-1", "a-9", STAMP)
    assert proposal.transcript == "s.jsonl"


# === redaction and identity ===


def test_secrets_are_redacted_and_listed_in_both_extractors() -> None:
    marked = f"[Lesson] the deploy key is sk-ant-{FILLER} and ghp_{FILLER} too"
    (from_turn,) = extract_marked([_turn(marked)], config=HarvestConfig())
    (from_call,) = extract_capture_calls(
        [_call(f"[Note] AKIA{'B' * 16} for the bucket")], config=HarvestConfig()
    )
    assert from_turn.content == (
        "[Lesson] the deploy key is [REDACTED:anthropic] and [REDACTED:github] too"
    )
    assert from_turn.redactions == ["anthropic", "github"]
    assert from_call.content == "[Note] [REDACTED:aws] for the bucket"
    assert from_call.redactions == ["aws"]
    for proposal in (from_turn, from_call):
        dumped = proposal.model_dump_json()
        assert FILLER not in dumped
        assert "B" * 16 not in dumped


def test_proposal_id_is_the_fingerprint_prefix_of_the_content() -> None:
    first = extract_marked([_turn(LESSON, message_id="a")], config=HarvestConfig())
    again = extract_marked(
        [_turn(LESSON, message_id="b", session_id="other")], config=HarvestConfig()
    )
    (call,) = extract_capture_calls([_call(LESSON)], config=HarvestConfig())
    assert first[0].proposal_id == again[0].proposal_id == call.proposal_id
    assert first[0].proposal_id == compute_fingerprint(LESSON)[:16]
    assert len(first[0].proposal_id) == 16
    (other,) = extract_marked([_turn(DECISION)], config=HarvestConfig())
    assert other.proposal_id != first[0].proposal_id


def test_proposal_refuses_unknown_fields() -> None:
    (proposal,) = extract_marked([_turn(LESSON)], config=HarvestConfig())
    with pytest.raises(ValidationError):
        Proposal.model_validate({**proposal.model_dump(), "surprise": 1})


# === through the parser ===


def _write_claude(path: Path, records: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


def _assistant(uuid: str, content: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "assistant",
        "uuid": uuid,
        "sessionId": "sess-x",
        "timestamp": "2026-01-02T03:04:05.000Z",
        "message": {"role": "assistant", "content": content},
    }


def test_thinking_and_tool_results_never_become_proposals(tmp_path: Path) -> None:
    (tmp_path / "project").mkdir()
    transcript = _write_claude(
        tmp_path / "project" / "session-a.jsonl",
        [
            _assistant(
                "a-1",
                [
                    {"type": "thinking", "thinking": "[Lesson] a private reasoning step here"},
                    {"type": "text", "text": DECISION},
                ],
            ),
            {
                "type": "user",
                "uuid": "u-1",
                "sessionId": "sess-x",
                "timestamp": "2026-01-02T03:04:06.000Z",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "t-1",
                            "content": "[Lesson] text that a tool printed back",
                        }
                    ],
                },
            },
        ],
    )
    proposals = propose(parse_transcript(transcript), config=HarvestConfig())
    assert _contents(proposals) == [DECISION]
    assert proposals[0].transcript == "session-a.jsonl"


def test_propose_keeps_one_proposal_per_content_and_prefers_the_capture_call(
    tmp_path: Path,
) -> None:
    transcript = _write_claude(
        tmp_path / "session-b.jsonl",
        [
            _assistant("a-1", [{"type": "text", "text": f"{LESSON}\n\n{LESSON}"}]),
            _assistant(
                "a-2",
                [
                    {"type": "text", "text": LESSON},
                    {
                        "type": "tool_use",
                        "id": "t-1",
                        "name": "mcp__engram__capture_thought",
                        "input": {"content": LESSON, "metadata": {"portability": "portable"}},
                    },
                ],
            ),
        ],
    )
    proposals = propose(parse_transcript(transcript), config=HarvestConfig())
    assert len(proposals) == 1
    assert proposals[0].kind == "capture-call"
    assert proposals[0].portability == "portable"
