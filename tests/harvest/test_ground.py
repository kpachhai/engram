"""Grounded proposals: a client's items are kept only when their quote is in the transcript."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from engram.config.models import HarvestConfig
from engram.errors import HarvestError
from engram.harvest import ScanState, load_report, parse_transcript, scan_transcripts
from engram.harvest.ground import (
    MIN_QUOTE_CHARS,
    ClientProposal,
    collapsed,
    find_quote,
    ground,
    load_client_proposals,
    propose_from_client,
)
from engram.harvest.report import HarvestReport
from engram.models.provenance import MAX_QUOTE_CHARS

PASSAGE = "We measured it twice: the pump fails only when the gasket runs dry for a minute."
LESSON = "[Lesson] A pump fails when its gasket runs dry"
MARKED = "[Decision] Ship the gasket change with the next release"


def _line(uuid: str, text: str, *, sidechain: bool = False) -> str:
    record: dict[str, Any] = {
        "type": "assistant",
        "uuid": uuid,
        "sessionId": "sess-1",
        "isSidechain": sidechain,
        "timestamp": "2026-01-02T03:04:05.000Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }
    return json.dumps(record) + "\n"


def _transcript(path: Path, *texts: str, sidechain: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = "".join(_line(f"a-{i}", text, sidechain=sidechain) for i, text in enumerate(texts))
    path.write_text(lines, "utf-8")
    return path


def _item(content: str = LESSON, quote: str = PASSAGE, **extra: Any) -> ClientProposal:
    return ClientProposal(content=content, quote=quote, **extra)


@pytest.fixture
def index_dir(tmp_path: Path) -> Path:
    return tmp_path / "vault" / ".indexes"


def _propose(index_dir: Path, transcript: Path, items: list[ClientProposal], **kwargs: Any) -> Any:
    return propose_from_client(
        transcript,
        items,
        config=kwargs.pop("config", HarvestConfig()),
        index_dir=index_dir,
        vault="primary",
        find_duplicate=kwargs.pop("find_duplicate", None),
        lock_timeout=5.0,
        now=datetime(2026, 1, 2, tzinfo=UTC),
        **kwargs,
    )


def test_a_quote_copied_from_a_turn_grounds_the_item(tmp_path: Path) -> None:
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", "hello", PASSAGE))

    result = ground(parsed, [_item()], config=HarvestConfig())

    assert result.dropped == []
    [proposal] = result.proposals
    assert proposal.kind == "client"
    assert proposal.grounded is True
    assert proposal.quote == PASSAGE
    assert proposal.message_id == "a-1"
    assert proposal.session_id == "sess-1"
    assert proposal.prefix == "Lesson"
    assert proposal.transcript == "t.jsonl"


def test_whitespace_runs_count_as_one_space_on_both_sides(tmp_path: Path) -> None:
    spread = PASSAGE.replace(": ", ":\n\n   ").replace(" gasket", "\tgasket")
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", spread))

    result = ground(
        parsed, [_item(quote="  " + PASSAGE.replace(" ", "  ") + "\n")], config=HarvestConfig()
    )

    assert [p.grounded for p in result.proposals] == [True]
    assert result.proposals[0].quote == PASSAGE


def test_a_paraphrased_quote_is_dropped_with_its_reason(tmp_path: Path) -> None:
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", PASSAGE))
    paraphrase = "The pump fails whenever the gasket is dry for about a minute."

    result = ground(parsed, [_item(quote=paraphrase)], config=HarvestConfig())

    assert result.proposals == []
    assert [(d.index, d.reason) for d in result.dropped] == [
        (0, "quote not found in the transcript")
    ]


def test_case_matters_because_the_quote_must_be_verbatim(tmp_path: Path) -> None:
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", PASSAGE))

    result = ground(parsed, [_item(quote=PASSAGE.upper())], config=HarvestConfig())

    assert result.proposals == []


def test_a_short_quote_never_grounds_an_item(tmp_path: Path) -> None:
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", PASSAGE))
    short = PASSAGE[: MIN_QUOTE_CHARS - 1]

    result = ground(parsed, [_item(quote=short)], config=HarvestConfig())

    assert result.proposals == []
    assert result.dropped[0].reason == f"quote is shorter than {MIN_QUOTE_CHARS} characters"


def test_a_named_message_must_hold_the_quote_itself(tmp_path: Path) -> None:
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", "unrelated text here", PASSAGE))

    wrong = ground(parsed, [_item(message_id="a-0")], config=HarvestConfig())
    right = ground(parsed, [_item(message_id="a-1")], config=HarvestConfig())
    absent = ground(parsed, [_item(message_id="nope")], config=HarvestConfig())

    assert wrong.dropped[0].reason == "quote not found in message a-0"
    assert [p.message_id for p in right.proposals] == ["a-1"]
    assert absent.dropped[0].reason == "message nope is not in the transcript"


def test_a_quote_spanning_two_turns_is_not_grounded(tmp_path: Path) -> None:
    first, second = PASSAGE[:40], PASSAGE[40:]
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", first, second))

    result = ground(parsed, [_item()], config=HarvestConfig())

    assert result.proposals == []


def test_sidechain_turns_ground_nothing_unless_included(tmp_path: Path) -> None:
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", PASSAGE, sidechain=True))

    default = ground(parsed, [_item()], config=HarvestConfig())
    included = ground(parsed, [_item()], config=HarvestConfig(include_sidechains=True))

    assert default.proposals == []
    assert [p.grounded for p in included.proposals] == [True]


def test_keep_ungrounded_keeps_the_item_marked_and_flags_why(tmp_path: Path) -> None:
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", PASSAGE))

    result = ground(
        parsed,
        [_item(quote="a passage that is nowhere in the transcript")],
        config=HarvestConfig(),
        keep_ungrounded=True,
    )

    [proposal] = result.proposals
    assert proposal.grounded is False
    assert proposal.timestamp is None
    assert result.dropped == []
    assert [(f.index, f.reason) for f in result.flagged] == [
        (0, "quote not found in the transcript")
    ]


def test_secrets_are_redacted_in_content_and_quote_and_the_quote_still_grounds(
    tmp_path: Path,
) -> None:
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    said = f"Rotate the token {secret} before the gasket test runs again."
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", said))

    raw = ground(
        parsed,
        [_item(content=f"[Lesson] token {secret} rotates", quote=said)],
        config=HarvestConfig(),
    )

    [proposal] = raw.proposals
    assert secret not in proposal.content
    assert proposal.quote is not None
    assert secret not in proposal.quote
    assert proposal.redactions
    # A quote copied from the redacted copy grounds too.
    redacted = ground(parsed, [_item(quote=proposal.quote)], config=HarvestConfig())
    assert [p.grounded for p in redacted.proposals] == [True]


def test_tier_is_never_looser_than_sensitive_and_may_be_stricter(tmp_path: Path) -> None:
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", PASSAGE))

    loose = ground(parsed, [_item(portability="portable")], config=HarvestConfig())
    strict = ground(parsed, [_item(portability="block")], config=HarvestConfig())

    assert loose.proposals[0].portability == "sensitive"
    assert strict.proposals[0].portability == "block"


def test_empty_short_and_repeated_content_is_dropped(tmp_path: Path) -> None:
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", PASSAGE))
    items = [_item(content="   "), _item(content="[Lesson] x"), _item(), _item()]

    result = ground(parsed, items, config=HarvestConfig(min_chars=20))

    assert len(result.proposals) == 1
    assert [(d.index, d.reason) for d in result.dropped] == [
        (0, "content is empty"),
        (1, "content is shorter than 20 characters"),
        (3, "same content as an earlier item"),
    ]


def test_a_long_quote_is_kept_within_the_recorded_limit(tmp_path: Path) -> None:
    long_text = ("gasket " * 400).strip()
    parsed = parse_transcript(_transcript(tmp_path / "t.jsonl", long_text))
    quote = long_text[:MAX_QUOTE_CHARS]

    result = ground(parsed, [_item(quote=quote)], config=HarvestConfig())

    assert result.proposals[0].quote is not None
    assert len(result.proposals[0].quote) <= MAX_QUOTE_CHARS


def test_collapsed_makes_whitespace_runs_one_space() -> None:
    assert collapsed("  a\n\tb   c ") == "a b c"


def test_find_quote_reports_no_turn_for_an_empty_transcript() -> None:
    turn, why = find_quote(PASSAGE, [], message_id=None)
    assert turn is None
    assert why == "quote not found in the transcript"


def test_the_file_format_is_strict(tmp_path: Path) -> None:
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"proposals": [{"content": LESSON, "quote": PASSAGE}]}), "utf-8")
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps({"proposals": [{"content": LESSON, "quote": PASSAGE, "x": 1}]}), "utf-8"
    )
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", "utf-8")

    assert [item.content for item in load_client_proposals(good)] == [LESSON]
    with pytest.raises(HarvestError, match="not a proposals file"):
        load_client_proposals(bad)
    with pytest.raises(HarvestError, match="not a proposals file"):
        load_client_proposals(broken)
    with pytest.raises(HarvestError, match="could not read"):
        load_client_proposals(tmp_path / "missing.json")


def test_propose_writes_a_report_and_the_seen_ids_without_marking_the_file_scanned(
    tmp_path: Path, index_dir: Path
) -> None:
    transcript = _transcript(tmp_path / "t.jsonl", PASSAGE, MARKED)

    outcome = _propose(index_dir, transcript, [_item()])

    assert outcome.report is not None
    assert outcome.report_path is not None
    stored = load_report(outcome.report_path)
    assert isinstance(stored, HarvestReport)
    assert [p.kind for p in stored.proposals] == ["client"]
    assert stored.sources == ["t.jsonl"]
    state = ScanState.load(index_dir)
    assert stored.proposals[0].proposal_id in state.seen_proposal_ids()
    assert not state.already_scanned(transcript)
    # A scan afterwards still reads the transcript and finds the marked paragraph.
    scanned = scan_transcripts(
        [transcript],
        config=HarvestConfig(),
        index_dir=index_dir,
        vault="primary",
        find_duplicate=None,
        lock_timeout=5.0,
    )
    assert scanned.report is not None
    assert [p.content for p in scanned.report.proposals] == [MARKED]


def test_proposing_after_a_scan_keeps_the_file_scanned(tmp_path: Path, index_dir: Path) -> None:
    transcript = _transcript(tmp_path / "t.jsonl", PASSAGE, MARKED)
    scan_transcripts(
        [transcript],
        config=HarvestConfig(),
        index_dir=index_dir,
        vault="primary",
        find_duplicate=None,
        lock_timeout=5.0,
    )

    _propose(index_dir, transcript, [_item()])

    assert ScanState.load(index_dir).already_scanned(transcript)


def test_an_item_proposed_before_is_left_out_and_counted(tmp_path: Path, index_dir: Path) -> None:
    transcript = _transcript(tmp_path / "t.jsonl", PASSAGE)
    _propose(index_dir, transcript, [_item()])

    again = _propose(index_dir, transcript, [_item()])

    assert again.report is None
    assert again.already_proposed == 1


def test_propose_holds_to_the_cap_and_marks_duplicates(tmp_path: Path, index_dir: Path) -> None:
    transcript = _transcript(tmp_path / "t.jsonl", PASSAGE)
    items = [_item(content=f"[Lesson] gasket fact number {n}") for n in range(3)]
    found: list[str] = []

    def find(fingerprint: str) -> str | None:
        found.append(fingerprint)
        return "stored-1" if len(found) == 1 else None

    outcome = _propose(
        index_dir,
        transcript,
        items,
        config=HarvestConfig(max_proposals_per_scan=2),
        find_duplicate=find,
    )

    assert outcome.report is not None
    assert len(outcome.report.proposals) == 2
    assert outcome.over_cap == 1
    assert outcome.duplicates_checked is True
    assert [p.duplicate_of for p in outcome.report.proposals] == ["stored-1", None]


def test_an_unreadable_transcript_is_a_harvest_error(tmp_path: Path, index_dir: Path) -> None:
    with pytest.raises(HarvestError, match="could not read"):
        _propose(index_dir, tmp_path / "missing.jsonl", [_item()])
