"""Retrieval-quality evaluation over a fixed synthetic vault.

Builds a throwaway vault from ``bench/fixtures/retrieval_corpus.jsonl`` using the real
FastEmbed model, runs every query in ``bench/fixtures/retrieval_queries.jsonl`` through
:meth:`VaultStorage.search`, and scores the ranked results against the labelled answers.

Per query: ``recall@5`` and ``recall@10`` (share of the labelled thoughts found in the top 5
or 10) and ``mrr@10`` (reciprocal rank of the first labelled thought in the top 10). Scores
are averaged per search mode and per query category:

* ``paraphrase``: shares no rare word with its answer, so only meaning can find it.
* ``identifier``: carries an exact token (error code, flag, ticket id) found in one or two
  thoughts.
* ``filtered``: carries a metadata filter whose answers are not among the global nearest
  neighbours of the query.
* ``mixed``: natural language plus one identifier.

Each query runs once per requested search mode, passing the mode and the query's text.

Usage::

    uv run python -m bench.retrieval_eval [--modes semantic,keyword,hybrid,auto] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, TypeVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from engram.embedding.fastembed import FastEmbedProvider
from engram.embedding.protocol import EmbeddingProvider
from engram.models.frontmatter import Portability
from engram.models.mcp import Filter, SearchMode
from engram.storage.facade import VaultStorage
from engram.utils.atomic_write import atomic_write_text

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
CORPUS_PATH = FIXTURES_DIR / "retrieval_corpus.jsonl"
QUERIES_PATH = FIXTURES_DIR / "retrieval_queries.jsonl"

#: Result-list depth requested from the search under test.
TOP_K = 10
#: Every search mode the report knows about, in report order.
MODES: tuple[SearchMode, ...] = ("semantic", "keyword", "hybrid", "auto")
Category = Literal["paraphrase", "identifier", "filtered", "mixed"]
CATEGORIES: tuple[Category, ...] = ("paraphrase", "identifier", "filtered", "mixed")
METRICS = ("recall@5", "recall@10", "mrr@10")

_RowT = TypeVar("_RowT", bound=BaseModel)


class CorpusRow(BaseModel):
    """One synthetic thought captured into the evaluation vault."""

    model_config = ConfigDict(extra="forbid")

    key: str
    content: str
    tags: list[str]
    created_at: AwareDatetime
    portability: Portability


class QueryRow(BaseModel):
    """One labelled query; ``relevant`` lists the corpus keys that answer it."""

    model_config = ConfigDict(extra="forbid")

    id: str
    query: str
    category: Category
    relevant: list[str] = Field(min_length=1)
    filter: Filter | None


def recall_at_k(ranked: list[str], relevant: set[str], k: int) -> float:
    """Share of ``relevant`` found in the first ``k`` entries of ``ranked``."""
    if not relevant:
        return 0.0
    return len(set(ranked[:k]) & relevant) / len(relevant)


def reciprocal_rank(ranked: list[str], relevant: set[str], k: int) -> float:
    """``1 / position`` of the first relevant entry within the first ``k``, else 0."""
    for position, key in enumerate(ranked[:k], start=1):
        if key in relevant:
            return 1.0 / position
    return 0.0


def _read_rows(path: Path, model: type[_RowT]) -> list[_RowT]:
    rows: list[_RowT] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            rows.append(model.model_validate_json(line))
        except ValueError as exc:
            msg = f"{path.name}:{number}: {exc}"
            raise ValueError(msg) from exc
    return rows


def load_fixtures() -> tuple[list[CorpusRow], list[QueryRow]]:
    """Read and cross-check the corpus and query fixtures; raise on any inconsistency."""
    corpus = _read_rows(CORPUS_PATH, CorpusRow)
    queries = _read_rows(QUERIES_PATH, QueryRow)
    corpus_keys = [row.key for row in corpus]
    if len(set(corpus_keys)) != len(corpus_keys):
        msg = f"{CORPUS_PATH.name}: duplicate keys"
        raise ValueError(msg)
    query_ids = [row.id for row in queries]
    if len(set(query_ids)) != len(query_ids):
        msg = f"{QUERIES_PATH.name}: duplicate ids"
        raise ValueError(msg)
    for query in queries:
        unknown = sorted(set(query.relevant) - set(corpus_keys))
        if unknown:
            msg = f"{QUERIES_PATH.name}: {query.id} names unknown corpus keys {unknown}"
            raise ValueError(msg)
    return corpus, queries


def select_modes(requested: Sequence[str]) -> list[SearchMode]:
    """The requested modes in report order, each once; raise on an unknown or empty request."""
    unknown = sorted(set(requested) - set(MODES))
    if unknown:
        msg = f"unknown search mode(s): {', '.join(unknown)}; choose from {', '.join(MODES)}"
        raise ValueError(msg)
    ordered = [mode for mode in MODES if mode in requested]
    if not ordered:
        msg = "no search modes requested"
        raise ValueError(msg)
    return ordered


def _capture_corpus(
    storage: VaultStorage, corpus: list[CorpusRow], embedder: EmbeddingProvider
) -> dict[str, str]:
    """Capture every corpus row with its embedding; return ``{thought id: corpus key}``."""
    key_by_id: dict[str, str] = {}
    for row in corpus:
        thought = storage.capture(
            content=row.content,
            source="bench",
            tags=row.tags,
            created_at=row.created_at,
            portability=row.portability,
            embedding=embedder.embed(row.content),
        )
        key_by_id[str(thought.id)] = row.key
    indexed = storage.stats().total_count
    if indexed != len(corpus):
        msg = f"index holds {indexed} of {len(corpus)} captured thoughts; results would be skewed"
        raise RuntimeError(msg)
    return key_by_id


def _ranked_keys(
    storage: VaultStorage,
    mode: SearchMode,
    row: QueryRow,
    embedding: list[float],
    key_by_id: dict[str, str],
) -> list[str]:
    thoughts, _total_found = storage.search(
        query_embedding=embedding,
        k=TOP_K,
        filter_=row.filter,
        query_text=row.query,
        mode=mode,
    )
    return [key_by_id[str(thought.id)] for thought in thoughts]


def _score(ranked: list[str], relevant: set[str]) -> dict[str, float]:
    return {
        "recall@5": recall_at_k(ranked, relevant, 5),
        "recall@10": recall_at_k(ranked, relevant, 10),
        "mrr@10": reciprocal_rank(ranked, relevant, 10),
    }


def _average(scores: Sequence[dict[str, float]]) -> dict[str, float]:
    summary: dict[str, float] = {"queries": len(scores)}
    for metric in METRICS:
        summary[metric] = sum(score[metric] for score in scores) / len(scores)
    return summary


def run_eval(modes: Sequence[str], *, embedder: EmbeddingProvider | None = None) -> dict[str, Any]:
    """Evaluate ``modes`` over the fixtures and return the scores.

    The result holds ``corpus_size``, ``query_count``, the modes run, and the averaged
    scores: ``per_mode[mode]`` over all queries and ``per_category[category][mode]``
    per query category. ``embedder`` defaults to the real FastEmbed model; tests inject a
    deterministic stand-in so they never load it.
    """
    corpus, queries = load_fixtures()
    runnable = select_modes(modes)
    provider = embedder if embedder is not None else FastEmbedProvider()

    scores: dict[SearchMode, list[tuple[Category, dict[str, float]]]] = {
        mode: [] for mode in runnable
    }
    with tempfile.TemporaryDirectory(prefix="engram-retrieval-eval-") as workdir:
        root = Path(workdir)
        storage = VaultStorage(
            thoughts_dir=root / "thoughts",
            index_db_path=root / ".indexes" / "engram.db",
            embedding_dim=provider.dimension,
            embedding_model_name=provider.model_name,
        )
        try:
            key_by_id = _capture_corpus(storage, corpus, provider)
            for row in queries:
                embedding = provider.embed(row.query)
                for mode in runnable:
                    ranked = _ranked_keys(storage, mode, row, embedding, key_by_id)
                    scores[mode].append((row.category, _score(ranked, set(row.relevant))))
        finally:
            storage.close()

    return {
        "corpus_size": len(corpus),
        "query_count": len(queries),
        "k": TOP_K,
        "embedding_model": provider.model_name,
        "modes": runnable,
        "per_mode": {mode: _average([score for _, score in scores[mode]]) for mode in runnable},
        "per_category": {
            category: {
                mode: _average([score for scored, score in scores[mode] if scored == category])
                for mode in runnable
            }
            for category in CATEGORIES
            if any(row.category == category for row in queries)
        },
    }


def _table_row(mode: str, category: str, summary: dict[str, float]) -> str:
    return (
        f"| {mode} | {category} | {summary['queries']:.0f} | {summary['recall@5']:.2f} "
        f"| {summary['recall@10']:.2f} | {summary['mrr@10']:.2f} |"
    )


def format_table(result: dict[str, Any]) -> str:
    """Markdown table with a row per mode and category, plus an overall row per mode."""
    lines = [
        "| mode | category | queries | recall@5 | recall@10 | MRR@10 |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for mode in result["modes"]:
        for category, by_mode in result["per_category"].items():
            lines.append(_table_row(mode, category, by_mode[mode]))
        lines.append(_table_row(mode, "overall", result["per_mode"][mode]))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None, *, embedder: EmbeddingProvider | None = None) -> int:
    """Entrypoint for ``python -m bench.retrieval_eval``."""
    parser = argparse.ArgumentParser(
        prog="python -m bench.retrieval_eval",
        # The module docstring is reStructuredText; only its summary line reads well in --help.
        description=(__doc__ or "").split("\n", 1)[0],
    )
    parser.add_argument(
        "--modes",
        default=",".join(MODES),
        help="comma-separated search modes to evaluate (default: %(default)s)",
    )
    parser.add_argument(
        "--json", type=Path, metavar="PATH", help="also write the full result to PATH as JSON"
    )
    args = parser.parse_args(argv)

    requested = [mode.strip() for mode in args.modes.split(",") if mode.strip()]
    try:
        select_modes(requested)
    except ValueError as exc:
        parser.error(str(exc))
    result = run_eval(requested, embedder=embedder)

    print(
        f"{result['corpus_size']} thoughts, {result['query_count']} queries, "
        f"top {result['k']}, embedding model {result['embedding_model']}\n"
    )
    print(format_table(result))
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(args.json, json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
