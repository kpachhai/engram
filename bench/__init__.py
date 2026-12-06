"""Benchmarks for engram: performance and retrieval quality.

Each performance benchmark targets one of engram's latency budgets:

* Capture: <200ms p95 for typical thoughts (<2KB), warm model.
* Search top-10 over 10K thoughts: <100ms p95, warm model.
* Reindex 10K thoughts: <5 minutes on a 2024-era laptop.

Run with ``python -m bench.search_10k`` (or ``uv run python -m bench.search_10k``).
The benchmarks intentionally stay in pure stdlib + engram so they run in CI
without a heavyweight pytest harness.

``python -m bench.retrieval_eval`` measures ranking quality, not speed: recall@5, recall@10 and
MRR@10 for each search mode over the fixtures in ``bench/fixtures/``. It loads the real
embedding model. See ``docs/RETRIEVAL_EVAL.md``.
"""
