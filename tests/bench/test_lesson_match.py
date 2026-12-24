"""Hermetic tests for the lesson-match measurement.

They run against a stand-in embedder that hashes words into a vector, never the FastEmbed
model, so they check what is collected, asked and counted, not how well matches fit.
"""

from __future__ import annotations

import hashlib
import json
import re
import stat
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from bench.lesson_match import (
    RULES,
    Pair,
    Prompt,
    Review,
    Shown,
    _Candidate,
    _indent,
    _once_per_session,
    format_report,
    judge,
    load_prompts,
    main,
    read_prompts,
    run_trial,
    score,
    typed_prompt,
    verdict,
)

from engram.storage.facade import VaultStorage

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
LOCK_PROMPT = "the nightly import says database is locked again"


class _WordEmbedder:
    """A unit vector of hashed words: texts that share words are near each other."""

    model_name = "word-hash-test-embedder"
    dimension = 256

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimension
        for word in re.findall(r"[a-z]+", text.lower()):
            slot = int.from_bytes(hashlib.sha256(word.encode()).digest()[:2]) % self.dimension
            vector[slot] += 1.0
        length = sum(value * value for value in vector) ** 0.5
        return [value / length for value in vector] if length else [1.0, *vector[1:]]

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


def _vault(root: Path) -> Path:
    """A vault of lessons around ``NOW``; returns its config path."""
    embedder = _WordEmbedder()
    config = root / "engram.config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("vault_name: primary\n", encoding="utf-8")
    storage = VaultStorage(
        thoughts_dir=root / "thoughts",
        index_db_path=root / ".indexes" / "engram.db",
        embedding_dim=embedder.dimension,
        embedding_model_name=embedder.model_name,
    )
    old, later = NOW - timedelta(days=30), NOW + timedelta(minutes=5)
    rows: list[tuple[str, str, datetime]] = [
        ("[Lesson] A locked database import needs a busy timeout", "portable", old),
        ("[Lesson] Compress pictures before the upload", "portable", old),
        ("[Lesson] BLOCKED nightly import database is locked again", "block", old),
        ("[Lesson] PRIVATE nightly import database is locked again", "sensitive", old),
        ("[Lesson] FUTURE nightly import database is locked again", "portable", later),
        ("[Note] UNLEARNED nightly import database is locked again", "portable", old),
    ]
    for content, portability, created_at in rows:
        storage.capture(
            content=content,
            source="test",
            tags=[],
            created_at=created_at,
            portability=portability,  # type: ignore[arg-type]
            embedding=embedder.embed(content),
        )
    storage.close()
    return config


def _line(text: str, *, number: int, session: str = "s1", **extra: Any) -> str:
    record = {
        "type": "user",
        "sessionId": session,
        "uuid": f"{session}-{number}",
        "timestamp": (NOW + timedelta(minutes=number)).isoformat(),
        "message": {"role": "user", "content": text},
        **extra,
    }
    return json.dumps(record) + "\n"


def _transcripts(folder: Path) -> Path:
    folder.mkdir()
    (folder / "typed.jsonl").write_text(
        _line(LOCK_PROMPT, number=0, entrypoint="cli")
        + _line("resize the pictures before we upload them", number=10)
        + _line("yes", number=11)
        + _line("<command-name>/clear</command-name> and some more words", number=12)
        + _line("text the client added by itself here", number=13, isMeta=True)
        + _line("what a subagent was told to do", number=14, isSidechain=True)
        + _line(LOCK_PROMPT, number=15),
        encoding="utf-8",
    )
    (folder / "program.jsonl").write_text(
        _line(
            "review this change for database problems", number=0, session="s2", entrypoint="sdk-cli"
        ),
        encoding="utf-8",
    )
    return folder


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.name.endswith(("-shm", "-wal"))
    }


def _review(answers: Sequence[bool | None], *, prompts: int = 100) -> Review:
    ids = [f"p{number}:lesson{number % 4}" for number in range(len(answers))]
    shown = [Shown(pair_id=i, score=1 - n / 100) for n, i in enumerate(ids)]
    return Review(
        created_at=NOW,
        prompts=prompts,
        lessons=4,
        embedding_model="test",
        timing_ms={"load": 1.0, "median": 1.0, "p95": 1.0},
        shown={"meaning": shown, "words": [], "both": []},
        pairs={
            i: Pair(prompt="PROMPT TEXT", lesson="LESSON TEXT", lesson_id=i[-7:], fits=answer)
            for i, answer in zip(ids, answers, strict=True)
        },
    )


def test_the_synthetic_prompts_mostly_have_no_lesson_to_raise() -> None:
    rows = load_prompts()
    assert len(rows) == 60
    assert 0 < sum(bool(row.fits) for row in rows) < len(rows) / 2


def test_the_trial_answers_every_pair_from_the_labels() -> None:
    review = run_trial(_WordEmbedder())
    assert review.prompts == len(load_prompts())
    assert set(review.shown) == set(RULES)
    assert all(pair.fits is not None for pair in review.pairs.values())
    # Every prompt is its own session, so the nearest lesson of each one is kept.
    assert len(review.shown["meaning"]) == review.prompts
    assert 0 < sum(pair.fits is True for pair in review.pairs.values()) < len(review.pairs)


def test_only_what_a_person_typed_is_read(tmp_path: Path) -> None:
    prompts = list(read_prompts([_transcripts(tmp_path / "projects")]))
    assert [prompt.text for prompt in prompts] == [
        LOCK_PROMPT,
        "resize the pictures before we upload them",
    ]
    assert {prompt.session_start for prompt in prompts} == {NOW}


def test_typed_prompt_drops_reminders_and_redacts_secrets() -> None:
    text = (
        "<system-reminder>be brief</system-reminder>use password=hunter2hunter2 for the test login"
    )
    cleaned = typed_prompt(text)
    assert cleaned is not None
    assert cleaned.startswith("use password=[REDACTED")
    assert "hunter2" not in cleaned
    assert "brief" not in cleaned


def test_typed_prompt_drops_messages_from_other_sessions() -> None:
    text = "Another Claude session sent a message:\n<agent-message>all done</agent-message>"
    assert typed_prompt(text) is None
    assert typed_prompt("Another Claude session is open, close it") is not None


def test_a_lesson_counts_once_per_session_at_its_best_score() -> None:
    def candidate(prompt_id: str, session: str, lesson: str, value: float) -> _Candidate:
        return _Candidate(Prompt(prompt_id, session, NOW, "text"), lesson, "body", value)

    kept = _once_per_session(
        [
            candidate("a", "s1", "x", 0.5),
            candidate("b", "s1", "x", 0.9),
            candidate("c", "s2", "x", 0.7),
            candidate("d", "s1", "y", 0.6),
        ],
        depth=3,
    )
    assert [item.pair_id for item in kept] == ["b:x", "c:x", "d:y"]


def test_score_counts_what_helped_at_each_cut() -> None:
    cuts = score(_review([True] * 15 + [False] * 5), step=10)
    assert [(cut.shown, cut.fit, cut.lessons) for cut in cuts] == [(10, 10, 4), (20, 15, 4)]
    assert cuts[1].gate == pytest.approx(0.81)
    assert cuts[1].passes
    # Ten out of ten is not enough evidence on its own.
    assert not cuts[0].passes


def test_score_refuses_a_half_judged_review() -> None:
    with pytest.raises(ValueError, match="every pair must be judged"):
        score(_review([True, None]), step=1)


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        ([True] * 15 + [False] * 5, "Worth building"),
        ([True] * 14 + [False] * 6, "Not worth building"),
        ([True] * 10, "Too little data"),
    ],
)
def test_the_verdict_follows_the_rule_fixed_in_advance(answers: list[bool], expected: str) -> None:
    assert verdict(score(_review(answers), step=10)).startswith(expected)


def test_the_report_holds_no_prompt_or_lesson_text() -> None:
    review = _review([True] * 10)
    report = format_report(review, score(review, step=10))
    assert "| meaning | 10 | 10 | 1.00 |" in report
    assert "TEXT" not in report


def test_judge_saves_each_answer_and_can_undo_and_stop(capsys: pytest.CaptureFixture[str]) -> None:
    review = _review([None, None])
    saves: list[int] = []
    replies = iter(["y", "u", "maybe", "n", "q"])

    finished = judge(
        review,
        lambda: saves.append(sum(p.fits is not None for p in review.pairs.values())),
        lambda _question: next(replies),
    )

    assert not finished
    assert saves == [1, 0, 1]
    assert sorted(str(pair.fits) for pair in review.pairs.values()) == ["False", "None"]
    assert "meaning" not in capsys.readouterr().out


def test_review_text_cannot_send_escape_sequences_to_the_terminal() -> None:
    assert "\x1b" not in _indent("plain \x1b[2J text", 100)


def test_real_reads_the_vault_and_asks_only_about_eligible_lessons(
    tmp_path: Path,
    user_config_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = _vault(tmp_path / "vault")
    before = _tree(config.parent)
    review_path = tmp_path / "state" / "review.json"
    command = [
        "real",
        "--config",
        str(config),
        "--transcripts",
        str(_transcripts(tmp_path / "projects")),
        "--review",
        str(review_path),
    ]

    monkeypatch.setattr("builtins.input", lambda _question: "q")
    assert main(command, embedder=_WordEmbedder()) == 0
    assert "Stopped." in capsys.readouterr().out
    review = Review.model_validate_json(review_path.read_text(encoding="utf-8"))
    assert stat.S_IMODE(review_path.stat().st_mode) == 0o600
    assert (review.prompts, review.lessons) == (2, 3)
    lesson_for = {pair.prompt: pair.lesson for pair in review.pairs.values()}
    assert "busy timeout" in lesson_for[LOCK_PROMPT]
    text = review_path.read_text(encoding="utf-8")
    for absent in ("BLOCKED", "PRIVATE", "FUTURE", "UNLEARNED"):
        assert absent not in text

    monkeypatch.setattr("builtins.input", lambda _question: "y")
    assert main(command) == 0  # a second run goes on from the file and needs no embedder
    assert "Too little data" in capsys.readouterr().out
    assert _tree(config.parent) == before


def test_real_reports_a_missing_index_in_one_line(
    tmp_path: Path, user_config_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "engram.config.yaml"
    config.write_text("vault_name: primary\n", encoding="utf-8")
    code = main(["real", "--config", str(config), "--review", str(tmp_path / "review.json")])
    assert code == 2
    assert capsys.readouterr().err.startswith("lesson_match: ")
