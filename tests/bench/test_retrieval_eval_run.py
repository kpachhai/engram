"""Hermetic tests for the retrieval-evaluation harness.

The harness runs against a deterministic stand-in embedder, never the FastEmbed model: every
corpus thought gets its own axis and each query points at its first labelled answer, so that
answer ranks first by construction and MRR@10 must be exactly 1.00. A lower score implicates
the harness itself (id to key mapping, search arguments, scoring) rather than retrieval quality.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from bench.retrieval_eval import MODES, format_table, load_fixtures, main, run_eval, select_modes

from engram.storage.facade import VaultStorage

REPO_ROOT = Path(__file__).resolve().parents[2]
#: Dotted target so tests can swap a harness function without importing the module object.
RUN_EVAL = "bench.retrieval_eval.run_eval"


class _OracleEmbedder:
    """One axis per corpus thought; a query embeds as the axis of its first labelled answer."""

    model_name = "oracle-test-embedder"

    def __init__(self) -> None:
        corpus, queries = load_fixtures()
        slot_by_key = {row.key: slot for slot, row in enumerate(corpus)}
        self.dimension = len(corpus)
        self._slot_by_text = {row.content: slot_by_key[row.key] for row in corpus}
        self._slot_by_text |= {query.query: slot_by_key[query.relevant[0]] for query in queries}

    def embed(self, text: str) -> list[float]:
        vector = [0.0] * self.dimension
        vector[self._slot_by_text[text]] = 1.0
        return vector

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


@pytest.fixture(scope="module")
def recorded_run() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A full run that records every search call and answers each with plain vector search.

    Answering every mode with vector search keeps the oracle's exact ranking, so a score
    below 1.00 points at the harness rather than at a search mode.
    """
    calls: list[dict[str, Any]] = []
    original = VaultStorage.search

    def search(self, *, query_embedding, k=10, filter_=None, query_text=None, mode="semantic"):
        calls.append({"k": k, "filter_": filter_, "query_text": query_text, "mode": mode})
        return original(self, query_embedding=query_embedding, k=k, filter_=filter_)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(VaultStorage, "search", search)
        result = run_eval(list(MODES), embedder=_OracleEmbedder())
    return result, calls


def test_every_mode_scores_a_perfect_mrr_when_ranking_is_exact(recorded_run) -> None:
    result, _ = recorded_run
    corpus, queries = load_fixtures()
    assert result["modes"] == list(MODES)
    assert "skipped_modes" not in result
    assert result["corpus_size"] == len(corpus)
    assert result["query_count"] == len(queries)
    for mode in MODES:
        assert result["per_mode"][mode]["queries"] == len(queries)
        assert result["per_mode"][mode]["mrr@10"] == 1.0
        for by_mode in result["per_category"].values():
            assert by_mode[mode]["mrr@10"] == 1.0


def test_search_receives_each_querys_text_filter_and_depth(recorded_run) -> None:
    _, calls = recorded_run
    _, queries = load_fixtures()
    by_text = {query.query: query for query in queries}
    assert {(call["mode"], call["query_text"]) for call in calls} == {
        (mode, query.query) for query in queries for mode in MODES
    }
    assert len(calls) == len(queries) * len(MODES)
    for call in calls:
        assert call["k"] == 10
        assert call["filter_"] == by_text[call["query_text"]].filter


def test_real_search_runs_every_mode() -> None:
    """Unpatched, every mode accepts the arguments the harness passes and scores in range."""
    result = run_eval(list(MODES), embedder=_OracleEmbedder())
    assert result["modes"] == list(MODES)
    # The oracle embeds each query as its first answer, so vector search ranks it first.
    assert result["per_mode"]["semantic"]["mrr@10"] == 1.0
    for mode in MODES:
        for metric in ("recall@5", "recall@10", "mrr@10"):
            assert 0.0 <= result["per_mode"][mode][metric] <= 1.0


def test_select_modes_keeps_report_order_and_drops_repeats() -> None:
    assert select_modes(["hybrid", "semantic", "hybrid"]) == ["semantic", "hybrid"]


def test_the_eval_measures_auto_the_mcp_default() -> None:
    assert MODES == ("semantic", "keyword", "hybrid", "auto")


@pytest.mark.parametrize(
    ("requested", "message"),
    [(["fuzzy"], "unknown search mode"), ([], "no search modes")],
)
def test_select_modes_rejects_unusable_requests(requested: list[str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        select_modes(requested)


def test_format_table_has_a_row_per_mode_and_category_plus_overall(recorded_run) -> None:
    result, _ = recorded_run
    _, queries = load_fixtures()
    lines = format_table(result).splitlines()
    categories = {query.category for query in queries}
    assert lines[0].startswith("| mode | category |")
    assert len(lines) == 2 + len(MODES) * (len(categories) + 1)
    assert lines[-1].startswith(f"| {MODES[-1]} | overall | {len(queries)} |")
    assert lines[-1].endswith("| 1.00 |")


def test_main_prints_the_table_and_writes_json(
    monkeypatch, capsys, tmp_path: Path, recorded_run
) -> None:
    result, _ = recorded_run
    monkeypatch.setattr(RUN_EVAL, lambda modes, *, embedder=None: result)
    target = tmp_path / "nested" / "baseline.json"

    assert main(["--json", str(target)]) == 0

    captured = capsys.readouterr()
    for mode in MODES:
        assert f"| {mode} | overall |" in captured.out
    assert captured.err == ""
    assert json.loads(target.read_text(encoding="utf-8")) == result


def _run_cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed interpreter and module, test-only arguments
        [sys.executable, "-m", "bench.retrieval_eval", *arguments],
        capture_output=True,
        text=True,
        timeout=120,
        cwd=REPO_ROOT,
        check=False,
    )


def test_cli_help_lists_its_flags_under_a_one_line_summary() -> None:
    completed = _run_cli("--help")
    assert completed.returncode == 0
    assert "--modes" in completed.stdout
    assert "--json" in completed.stdout
    assert "Retrieval-quality evaluation over a fixed synthetic vault." in completed.stdout
    # The module docstring is reStructuredText; reflowed into --help it is one run-on paragraph.
    assert "``" not in completed.stdout
    assert "::" not in completed.stdout


def test_cli_rejects_an_unknown_mode_before_loading_any_model() -> None:
    completed = _run_cli("--modes", "fuzzy")
    assert completed.returncode == 2
    assert "unknown search mode" in completed.stderr
