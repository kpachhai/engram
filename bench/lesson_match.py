"""Measures whether past lessons could come up by themselves, before anything does it.

The idea under test: when a prompt is sent, show the one stored lesson that fits it, or stay
silent. ``bench.retrieval_eval`` asks whether the right thought is in the top 10 of a search
someone chose to run. This asks a harder question: over prompts nobody searched for, how often
is the top lesson worth an interruption, and is there a score above which it usually is?

``trial`` runs over synthetic thoughts and labelled prompts, most of which no lesson fits.
``real`` runs over your own vault and your own Claude Code prompts: it asks you, pair by pair,
whether the lesson would have helped, and scores your answers. It opens the index read-only,
calls no model but the on-device embedder, and keeps the review in one file outside the vault.

Usage::

    uv run python -m bench.lesson_match trial
    uv run python -m bench.lesson_match real [--vault NAME] [--restart]

The method and the rule for reading the result are in ``docs/LESSON_MATCH.md``.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import statistics
import sys
import tempfile
import textwrap
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import islice
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from bench.retrieval_eval import FIXTURES_DIR, _capture_corpus, _read_rows, load_fixtures
from engram.config.loader import load_config
from engram.embedding.fastembed import FastEmbedProvider
from engram.embedding.protocol import EmbeddingProvider
from engram.errors import EngramError
from engram.harvest.redact import redact
from engram.harvest.transcripts import iter_transcript_files, parse_transcript
from engram.models.frontmatter import Portability
from engram.models.mcp import Filter
from engram.models.thought import is_withheld
from engram.storage.facade import VaultStorage, row_to_thought
from engram.storage.sqlite import open_connection_readonly
from engram.storage.sqlite_queries import (
    ENGLISH_STOPWORDS,
    cosine_similarity_for_ids,
    search_thoughts_by_keyword,
    search_thoughts_by_vector,
)
from engram.utils.atomic_write import atomic_write_text

PROMPTS_PATH = FIXTURES_DIR / "lesson_match_prompts.jsonl"
DEFAULT_REVIEW_PATH = Path("~/.local/state/engram/lesson-match.json")
DEFAULT_TRANSCRIPTS = Path("~/.claude/projects")

#: The prefixes that hold something learned; open work and notes are not lessons.
LESSON_PREFIXES: Final[tuple[str, ...]] = (
    "Lesson",
    "Pattern",
    "Decision",
    "Friction",
    "Resolution",
    "Workflow",
)

#: How a lesson is picked and scored. ``meaning``: the nearest vector, by cosine similarity.
#: ``words``: the best keyword match, by BM25. ``both``: the nearest vector among the best
#: ``KEYWORD_DEPTH`` keyword matches, by cosine similarity.
Rule = Literal["meaning", "words", "both"]
RULES: tuple[Rule, ...] = ("meaning", "words", "both")
KEYWORD_DEPTH = 10

#: A rule is worth building when, at some cut, at least this many lessons were shown and at
#: least this share of them would have helped. Fixed before any result was read.
MIN_SHOWN = 20
MIN_FIT_SHARE = 0.75

MIN_PROMPT_WORDS = 4
MAX_PROMPT_CHARS = 2000
_REVIEW_PROMPT_CHARS = 700
_REVIEW_LESSON_CHARS = 900

#: Openings of ``user`` lines the client wrote, not the person.
_INJECTED_OPENINGS = (
    "<",
    "[Request interrupted",
    "This session is being continued",
    "Base directory for this skill:",
    "Caveat:",
    "Another Claude session sent a message:",
)
_SYSTEM_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_ENTRYPOINT_PEEK_LINES = 50


class PromptRow(BaseModel):
    """One synthetic prompt; ``fits`` lists the corpus keys worth raising, often none."""

    model_config = ConfigDict(extra="forbid")

    id: str
    prompt: str
    fits: list[str]


class Pair(BaseModel):
    """A prompt and the lesson that would have been shown with it."""

    model_config = ConfigDict(extra="forbid")

    prompt: str
    lesson: str
    lesson_id: str
    #: Whether the lesson would have helped; None until judged.
    fits: bool | None = None


class Shown(BaseModel):
    """One lesson a rule would show: the pair's id and the rule's score for it."""

    model_config = ConfigDict(extra="forbid")

    pair_id: str
    score: float


class Review(BaseModel):
    """What was collected, and the answers so far. The one file ``real`` writes."""

    model_config = ConfigDict(extra="forbid")

    created_at: datetime
    prompts: int = Field(ge=0)
    lessons: int = Field(ge=0)
    embedding_model: str
    #: Milliseconds: loading the model (left out when it was loaded already), then the median
    #: and 95th percentile for one prompt.
    timing_ms: dict[str, float]
    #: What each rule would show, best score first, cut to the depth asked for.
    shown: dict[Rule, list[Shown]]
    pairs: dict[str, Pair]


@dataclass(frozen=True)
class Prompt:
    """A prompt, the session it was sent in and when that session began."""

    id: str
    session: str
    session_start: datetime
    text: str


@dataclass(frozen=True)
class _Candidate:
    prompt: Prompt
    lesson_id: str
    lesson: str
    score: float

    @property
    def pair_id(self) -> str:
        return f"{self.prompt.id}:{self.lesson_id}"


def _is_automated(path: Path) -> bool:
    """Whether a program started the session (``claude -p`` and the SDKs), not a person."""
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in islice(handle, _ENTRYPOINT_PEEK_LINES):
            try:
                record = json.loads(line)
            except (json.JSONDecodeError, RecursionError):
                continue
            entrypoint = record.get("entrypoint") if isinstance(record, dict) else None
            if isinstance(entrypoint, str):
                return entrypoint.startswith("sdk")
    return False


def typed_prompt(text: str) -> str | None:
    """The person's words in a ``user`` turn, secrets redacted; None when there are too few."""
    words = _SYSTEM_REMINDER.sub("", text).strip()
    if words.startswith(_INJECTED_OPENINGS) or len(words.split()) < MIN_PROMPT_WORDS:
        return None
    return redact(words)[0][:MAX_PROMPT_CHARS]


def read_prompts(paths: Sequence[Path]) -> Iterator[Prompt]:
    """Every distinct prompt a person typed in the transcripts under ``paths``."""
    seen: set[str] = set()
    for path in iter_transcript_files(paths):
        if _is_automated(path):
            continue
        turns = [turn for turn in parse_transcript(path).turns if not turn.is_sidechain]
        if not turns:
            continue
        start = min(turn.timestamp for turn in turns)
        for turn in turns:
            text = typed_prompt(turn.text) if turn.role == "user" else None
            if text is None or text in seen:
                continue
            seen.add(text)
            yield Prompt(turn.message_id, turn.session_id, start, text)


def _best_per_rule(
    conn: sqlite3.Connection, prompt: Prompt, vector: Sequence[float], lessons: Filter
) -> dict[Rule, tuple[dict[str, Any], float]]:
    """The one lesson each rule would show for ``prompt``, with its score.

    Only lessons older than the prompt's session count: one written during it is already in
    the conversation, and a later one did not exist.
    """
    known = lessons.model_copy(update={"created_before": prompt.session_start})
    near, _ = search_thoughts_by_vector(conn, query_vector=vector, k=1, filter_=known)
    if not near:
        return {}
    best: dict[Rule, tuple[dict[str, Any], float]] = {"meaning": near[0]}
    worded, _ = search_thoughts_by_keyword(
        conn,
        query_text=prompt.text,
        k=KEYWORD_DEPTH,
        filter_=known,
        stopwords=ENGLISH_STOPWORDS,
        with_count=False,
    )
    if worded:
        best["words"] = worded[0]
        near_by_id = cosine_similarity_for_ids(conn, [row["id"] for row, _ in worded], vector)
        best["both"] = max(
            ((row, near_by_id[row["id"]]) for row, _ in worded if row["id"] in near_by_id),
            key=lambda hit: hit[1],
        )
    return best


def _once_per_session(candidates: Iterable[_Candidate], depth: int) -> list[_Candidate]:
    """The ``depth`` best-scored, counting each lesson once per session.

    A lesson raised in a session is not raised in it again, so under any gate it is shown
    there at most once; it stands for its best-scored prompt.
    """
    ranked = sorted(candidates, key=lambda c: (-c.score, c.pair_id))
    taken: set[tuple[str, str]] = set()
    kept: list[_Candidate] = []
    for candidate in ranked:
        key = (candidate.prompt.session, candidate.lesson_id)
        if key not in taken:
            taken.add(key)
            kept.append(candidate)
    return kept[:depth]


def collect(
    conn: sqlite3.Connection,
    thoughts_dir: Path,
    prompts: Sequence[Prompt],
    embedder: EmbeddingProvider,
    *,
    tiers: list[Portability],
    depth: int,
) -> Review:
    """Pick what each rule would show for ``prompts`` and gather the pairs to judge."""
    lessons = Filter(prefix=list(LESSON_PREFIXES), portability=tiers)
    started = time.perf_counter()
    probe = embedder.embed("warm up")
    load_ms = (time.perf_counter() - started) * 1000
    _, lesson_count = search_thoughts_by_vector(conn, query_vector=probe, k=1, filter_=lessons)

    found: dict[Rule, list[_Candidate]] = {rule: [] for rule in RULES}
    elapsed: list[float] = []
    for prompt in prompts:
        started = time.perf_counter()
        best = _best_per_rule(conn, prompt, embedder.embed(prompt.text), lessons)
        elapsed.append((time.perf_counter() - started) * 1000)
        for rule, (row, score) in best.items():
            lesson = row_to_thought(row, thoughts_dir).content
            if lesson.strip():
                found[rule].append(_Candidate(prompt, str(row["id"]), lesson, score))

    shown = {rule: _once_per_session(found[rule], depth) for rule in RULES}
    return Review(
        created_at=datetime.now(UTC),
        prompts=len(prompts),
        lessons=lesson_count,
        embedding_model=embedder.model_name,
        timing_ms={
            "load": load_ms,
            "median": statistics.median(elapsed) if elapsed else 0.0,
            "p95": sorted(elapsed)[int(len(elapsed) * 0.95)] if elapsed else 0.0,
        },
        shown={
            rule: [Shown(pair_id=c.pair_id, score=c.score) for c in shown[rule]] for rule in RULES
        },
        pairs={
            c.pair_id: Pair(prompt=c.prompt.text, lesson=c.lesson, lesson_id=c.lesson_id)
            for rule in RULES
            for c in shown[rule]
        },
    )


@dataclass(frozen=True)
class Cut:
    """A rule showing only its ``shown`` best-scored lessons, and how many would have helped."""

    rule: Rule
    shown: int
    fit: int
    lessons: int
    gate: float

    @property
    def share(self) -> float:
        """The share of the shown lessons that would have helped."""
        return self.fit / self.shown

    @property
    def passes(self) -> bool:
        """Whether this cut meets the rule fixed in advance."""
        return self.shown >= MIN_SHOWN and self.share >= MIN_FIT_SHARE


def score(review: Review, step: int) -> list[Cut]:
    """Score every rule at each multiple of ``step`` lessons shown.

    Raises:
        ValueError: when a pair has not been judged.
    """
    if any(pair.fits is None for pair in review.pairs.values()):
        msg = "every pair must be judged before the review is scored"
        raise ValueError(msg)
    cuts: list[Cut] = []
    for rule in RULES:
        shown = review.shown[rule]
        for size in range(step, len(shown) + 1, step):
            pairs = [review.pairs[item.pair_id] for item in shown[:size]]
            cuts.append(
                Cut(
                    rule=rule,
                    shown=size,
                    fit=sum(pair.fits is True for pair in pairs),
                    lessons=len({pair.lesson_id for pair in pairs}),
                    gate=shown[size - 1].score,
                )
            )
    return cuts


def format_report(review: Review, cuts: Sequence[Cut]) -> str:
    """The result as text: counts, scores and times only, never a prompt or a lesson."""
    timing = review.timing_ms
    load = f"{timing['load']:.0f} ms to load the model, then " if "load" in timing else ""
    lines = [
        f"{review.prompts} prompts, {review.lessons} lessons, {len(review.pairs)} pairs judged, "
        f"embedding model {review.embedding_model}",
        f"time: {load}{timing['median']:.0f} ms per prompt "
        f"(95th percentile {timing['p95']:.0f} ms)",
        "",
        "| rule | shown | helped | share | different lessons | helped per 100 prompts "
        "| lowest score shown |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    lines.extend(
        f"| {cut.rule} | {cut.shown} | {cut.fit} | {cut.share:.2f} | {cut.lessons} "
        f"| {100 * cut.fit / review.prompts:.1f} | {cut.gate:.3f} |"
        for cut in cuts
    )
    return "\n".join(lines)


def verdict(cuts: Sequence[Cut]) -> str:
    """What the rule fixed in advance says about ``cuts``."""
    bar = f"at least {MIN_FIT_SHARE:.0%} of {MIN_SHOWN} or more lessons shown would have helped"
    passing = [cut for cut in cuts if cut.passes]
    if passing:
        best = max(passing, key=lambda cut: (cut.fit, cut.share))
        return (
            f"Worth building: {bar}. Best cut: {best.rule}, showing a lesson only at a score "
            f"of {best.gate:.3f} or more."
        )
    if not any(cut.shown >= MIN_SHOWN for cut in cuts):
        return f"Too little data: no rule had {MIN_SHOWN} lessons to show."
    return f"Not worth building as measured: no cut where {bar}."


def judge(
    review: Review, save: Callable[[], None], ask: Callable[[str], str] | None = None
) -> bool:
    """Ask about every unjudged pair, saving each answer; False when stopped early.

    Pairs come in a shuffled order that does not say which rule picked them or how it scored.
    """
    order = sorted(review.pairs)
    random.Random(0).shuffle(order)  # noqa: S311 - presentation order, not a secret
    answered: list[str] = []
    while todo := [pair_id for pair_id in order if review.pairs[pair_id].fits is None]:
        pair = review.pairs[todo[0]]
        print(f"\n--- {len(order) - len(todo) + 1} of {len(order)} ---")
        print("PROMPT\n" + _indent(pair.prompt, _REVIEW_PROMPT_CHARS))
        print("LESSON\n" + _indent(pair.lesson, _REVIEW_LESSON_CHARS))
        try:
            answer = (ask or input)("Would seeing this lesson have helped? y/n, u undo, q stop: ")
        except EOFError:
            return False
        match answer.strip().lower():
            case "y" | "n" as choice:
                pair.fits = choice == "y"
                answered.append(todo[0])
            case "u" if answered:
                review.pairs[answered.pop()].fits = None
            case "q":
                return False
            case _:
                continue
        save()
    return True


def _indent(text: str, limit: int) -> str:
    cut = text if len(text) <= limit else text[:limit] + " [...]"
    # Escape sequences in a prompt or a lesson must not reach the terminal.
    printable = "".join(ch for ch in cut if ch.isprintable() or ch == "\n")
    return "\n".join(
        textwrap.fill(line, 96, initial_indent="  ", subsequent_indent="  ")
        for line in printable.splitlines()
        if line.strip()
    )


def load_prompts() -> list[PromptRow]:
    """Read the synthetic prompts and check them against the corpus."""
    rows = _read_rows(PROMPTS_PATH, PromptRow)
    keys = {row.key for row in load_fixtures()[0]}
    if len({row.id for row in rows}) != len(rows):
        msg = f"{PROMPTS_PATH.name}: duplicate ids"
        raise ValueError(msg)
    for row in rows:
        if unknown := sorted(set(row.fits) - keys):
            msg = f"{PROMPTS_PATH.name}: {row.id} names unknown corpus keys {unknown}"
            raise ValueError(msg)
    return rows


def run_trial(embedder: EmbeddingProvider) -> Review:
    """Collect over the synthetic vault and answer every pair from the labels."""
    rows = load_prompts()
    corpus, _ = load_fixtures()
    now = datetime.now(UTC)
    prompts = [Prompt(row.id, row.id, now, row.prompt) for row in rows]
    with tempfile.TemporaryDirectory(prefix="engram-lesson-match-") as workdir:
        root = Path(workdir)
        index = root / ".indexes" / "engram.db"
        storage = VaultStorage(
            thoughts_dir=root / "thoughts",
            index_db_path=index,
            embedding_dim=embedder.dimension,
            embedding_model_name=embedder.model_name,
        )
        try:
            key_by_id = _capture_corpus(storage, corpus, embedder)
            review = collect(
                storage.conn,
                root / "thoughts",
                prompts,
                embedder,
                tiers=["portable"],
                depth=len(prompts),
            )
        finally:
            storage.close()
    del review.timing_ms["load"]  # capturing the corpus had loaded the model
    fits = {row.id: set(row.fits) for row in rows}
    for pair_id, pair in review.pairs.items():
        pair.fits = key_by_id[pair.lesson_id] in fits[pair_id.split(":", 1)[0]]
    return review


def _collect_real(args: argparse.Namespace, embedder: EmbeddingProvider | None) -> Review:
    config = load_config(explicit_vault_config=args.config, vault_name=args.vault)
    allowed: list[Portability] = (
        ["portable", "sensitive"] if args.include_sensitive else ["portable"]
    )
    tiers = [tier for tier in allowed if not is_withheld(tier, config.mcp.withhold_bodies_for)]
    if not tiers:
        msg = "mcp.withhold_bodies_for withholds every tier this would read"
        raise ValueError(msg)
    conn = open_connection_readonly(config.index_dir / "engram.db")
    try:
        prompts = list(read_prompts([path.expanduser() for path in args.transcripts]))
        print(f"Found {len(prompts)} prompts you typed.", file=sys.stderr)
        if len(prompts) > args.prompts:
            prompts = random.Random(args.seed).sample(prompts, args.prompts)  # noqa: S311
        return collect(
            conn,
            config.thoughts_dir,
            prompts,
            embedder or FastEmbedProvider(model_name=config.embedding_model),
            tiers=tiers,
            depth=args.depth,
        )
    finally:
        conn.close()


def _run_real(args: argparse.Namespace, embedder: EmbeddingProvider | None) -> int:
    path = args.review.expanduser()
    if path.exists() and not args.restart:
        review = Review.model_validate_json(path.read_text(encoding="utf-8"))
        print(f"Continuing the review in {path}; --restart starts over.", file=sys.stderr)
    else:
        review = _collect_real(args, embedder)
        path.parent.mkdir(parents=True, exist_ok=True)

    def save() -> None:
        atomic_write_text(path, review.model_dump_json(indent=1) + "\n")

    save()
    if not judge(review, save):
        print(f"\nStopped. Your answers are in {path}; run the same command to go on.")
        return 0
    cuts = score(review, step=10)
    print("\n" + format_report(review, cuts) + "\n\n" + verdict(cuts))
    print(f"\nThe lines above hold no text of yours. {path} does; delete it when done.")
    return 0


def _positive(raw: str) -> int:
    value = int(raw)
    if value < 1:
        msg = f"must be 1 or more, got {value}"
        raise argparse.ArgumentTypeError(msg)
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bench.lesson_match",
        description=(__doc__ or "").split("\n", 1)[0],
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("trial", help="measure over the synthetic thoughts and prompts")
    real = commands.add_parser("real", help="measure over your vault and your prompts")
    real.add_argument("--vault", help="which vault from the per-user vaults: list to read")
    real.add_argument("--config", type=Path, help="path to a vault's engram.config.yaml")
    real.add_argument(
        "--transcripts",
        type=Path,
        nargs="+",
        default=[DEFAULT_TRANSCRIPTS],
        help="session transcripts, files or folders (default: ~/.claude/projects)",
    )
    real.add_argument(
        "--prompts",
        type=_positive,
        default=300,
        help="how many prompts to draw at random (default: %(default)s)",
    )
    real.add_argument(
        "--depth",
        type=_positive,
        default=30,
        help="how many of each rule's best lessons you judge (default: %(default)s)",
    )
    real.add_argument("--seed", type=int, default=0, help="seed of the draw (default: 0)")
    real.add_argument(
        "--include-sensitive",
        action="store_true",
        help="also match sensitive thoughts; block thoughts never are",
    )
    real.add_argument(
        "--review",
        type=Path,
        default=DEFAULT_REVIEW_PATH,
        help="where the pairs and your answers are kept (default: %(default)s)",
    )
    real.add_argument("--restart", action="store_true", help="discard the review and start over")
    return parser


def main(argv: Sequence[str] | None = None, *, embedder: EmbeddingProvider | None = None) -> int:
    """Entrypoint for ``python -m bench.lesson_match``."""
    args = _parser().parse_args(argv)
    try:
        if args.command == "real":
            return _run_real(args, embedder)
        review = run_trial(embedder or FastEmbedProvider())
        print(format_report(review, score(review, step=5)))
    except (EngramError, ValueError) as exc:
        print(f"lesson_match: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
