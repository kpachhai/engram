"""Keyword search over ``thought_fts``: the query builder and the storage-level search.

User text reaches FTS5 ``MATCH`` only through ``build_fts_query``, so every operator,
column filter and prefix marker in it must arrive as literal text.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Generator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from engram.models.frontmatter import Portability
from engram.models.mcp import Filter
from engram.storage import sqlite_queries
from engram.storage.sqlite import open_connection
from engram.storage.sqlite_queries import (
    ENGLISH_STOPWORDS,
    build_fts_query,
    insert_thought,
    search_thoughts_by_keyword,
)

_DIM = 384
_FP = "0" * 64
_QUERIES_LOGGER = "engram.storage.sqlite_queries"

_SYNTAX_TEXTS = ['"', "*", "a:b", "(x", "NEAR(a b)", "AND", "-flag", 'say "hi"', "col:term*"]

# Text with no searchable term: build_fts_query returns None for each.
_NO_TERM_TEXTS = ["", "   ", "!!!", "😀", "--", '"', "*"]

# The syntax strings that carry a real word (a lone quote or star is in the no-term
# list), plus FTS5 syntax stuck to words. Derived so the two lists cannot drift.
_QUOTABLE_SYNTAX_TEXTS = [text for text in _SYNTAX_TEXTS if text not in _NO_TERM_TEXTS] + [
    '"quoted',
    "pre*",
]

# Characters that are not valid FTS5 query text on their own: NUL ends the C string
# SQLite reads the MATCH text as, so the builder treats it as a space; whitespace
# separates terms; other control characters stay inside a quoted term and FTS5's
# tokenizer splits on them; a lone surrogate cannot be encoded as UTF-8 at all.
_CONTROL_CHAR_TEXTS = [
    "a\x00b",
    "abc\x00",
    "\x00abc",
    "caching\x00 def",
    "ab\x01cd",
    "line\none",
    "tab\tseparated",
    "a\ud800b",
]


@pytest.fixture
def conn(tmp_path: Path) -> Generator[sqlite3.Connection, None, None]:
    connection = open_connection(tmp_path / "engram.db")
    yield connection
    connection.close()


def _add(
    conn: sqlite3.Connection,
    body: str,
    *,
    prefix: str = "Lesson",
    tags: Sequence[str] | None = None,
    embedded: bool = True,
    created_at: datetime | None = None,
    portability: Portability = "portable",
    source: str = "engram-user",
    vault_name: str = "default",
) -> str:
    """Insert a thought with its keyword-index row and return its id."""
    thought_id = str(uuid4())
    stamp = created_at or datetime.now(UTC)
    insert_thought(
        conn,
        thought_id=thought_id,
        prefix=prefix,
        portability=portability,
        source=source,
        created_at=stamp,
        updated_at=stamp,
        fingerprint=_FP,
        file_path=f"{prefix.lower()}/{thought_id[:8]}.md",
        vault_name=vault_name,
        tags=tags,
        embedding=[0.0] * _DIM if embedded else None,
        body=body,
    )
    return thought_id


def _add_decoys(conn: sqlite3.Connection, count: int = 12) -> None:
    """Add rows no test query matches, so a query term's document frequency stays low.

    BM25 weights a term by how rare it is; in a corpus where a term appears in about half
    the rows or more its weight is clamped, and scores stop meaning anything.
    """
    for index in range(count):
        _add(conn, f"Unrelated note {index} about breakfast and gardening.")


def _ids(results: list[tuple[dict[str, object], float]]) -> list[object]:
    return [row["id"] for row, _score in results]


# === build_fts_query ===


@pytest.mark.parametrize("text", _QUOTABLE_SYNTAX_TEXTS)
def test_build_fts_query_quotes_every_term(text: str) -> None:
    query = build_fts_query(text)
    assert query is not None
    for part in query.split(" OR "):
        assert part.startswith('"')
        assert part.endswith('"')


@pytest.mark.parametrize("text", _NO_TERM_TEXTS)
def test_build_fts_query_returns_none_without_searchable_text(text: str) -> None:
    assert build_fts_query(text) is None


def test_build_fts_query_caps_terms() -> None:
    query = build_fts_query(" ".join(f"t{i}" for i in range(100)), max_terms=5)
    assert query is not None
    assert query.count(" OR ") == 4


def test_build_fts_query_doubles_embedded_quotes() -> None:
    assert build_fts_query('say "hi"') == '"say" OR """hi"""'


def test_build_fts_query_ors_terms_in_order() -> None:
    assert build_fts_query("retry backoff") == '"retry" OR "backoff"'


def test_build_fts_query_keeps_stopwords_by_default() -> None:
    assert build_fts_query("is the lock held") == '"is" OR "the" OR "lock" OR "held"'


def test_build_fts_query_drops_listed_stopwords_whatever_their_case_or_punctuation() -> None:
    query = build_fts_query(
        "Is the HTTP timeout a problem for it; (or) not?", stopwords=ENGLISH_STOPWORDS
    )
    assert query == '"HTTP" OR "timeout" OR "problem"'


def test_build_fts_query_returns_none_when_only_stopwords_remain() -> None:
    assert build_fts_query("Is it in there?", stopwords=ENGLISH_STOPWORDS) is None


def test_build_fts_query_does_not_count_dropped_stopwords_toward_the_cap() -> None:
    query = build_fts_query("the a an alpha beta", max_terms=2, stopwords=ENGLISH_STOPWORDS)
    assert query == '"alpha" OR "beta"'


def test_english_stopwords_are_the_short_lowercase_function_word_list() -> None:
    assert len(ENGLISH_STOPWORDS) == 33
    assert all(word.isalpha() and word.islower() for word in ENGLISH_STOPWORDS)
    assert {"a", "an", "the", "is", "to", "of", "and", "that", "it"} <= ENGLISH_STOPWORDS
    # Question words and words that can name a thing stay searchable.
    assert not {"why", "what", "how", "one", "lock", "http"} & ENGLISH_STOPWORDS


# === search_thoughts_by_keyword ===


def test_stopwords_argument_stops_function_words_matching(conn: sqlite3.Connection) -> None:
    wanted = _add(conn, "The deadline moved.")
    _add(conn, "Read the manual first.")
    _add_decoys(conn)

    every_term, every_total = search_thoughts_by_keyword(conn, query_text="the deadline", k=10)
    content_terms, content_total = search_thoughts_by_keyword(
        conn, query_text="the deadline", k=10, stopwords=ENGLISH_STOPWORDS
    )

    assert every_total == 2
    assert _ids(content_terms) == [wanted]
    assert content_total == 1
    assert wanted in _ids(every_term)


def test_only_stopwords_with_the_list_returns_nothing(conn: sqlite3.Connection) -> None:
    _add(conn, "The deadline moved.")
    assert search_thoughts_by_keyword(
        conn, query_text="the", k=10, stopwords=ENGLISH_STOPWORDS
    ) == ([], 0)


def test_identifier_query_returns_the_thought_containing_it_first(
    conn: sqlite3.Connection,
) -> None:
    wanted = _add(conn, "Writers hit SQLITE_BUSY when two processes share the index.")
    _add(conn, "The sqlite file lives under the indexes directory.")
    _add(conn, "A busy week; nothing about the database.")

    results, total = search_thoughts_by_keyword(conn, query_text="SQLITE_BUSY", k=10)

    assert _ids(results) == [wanted]
    assert total == 1


def test_thought_matching_more_terms_ranks_higher(conn: sqlite3.Connection) -> None:
    both = _add(conn, "Retry with exponential backoff after a failed write.")
    one = _add(conn, "Retry the request once.")
    _add_decoys(conn)

    results, total = search_thoughts_by_keyword(conn, query_text="retry backoff", k=10)

    assert _ids(results) == [both, one]
    assert total == 2
    scores = [score for _row, score in results]
    assert scores[0] > scores[1] > 0


def test_scores_are_best_first(conn: sqlite3.Connection) -> None:
    for repeats in (1, 3, 6):
        _add(conn, "latency " * repeats + "filler words to pad the note out")
    _add_decoys(conn)

    results, _total = search_thoughts_by_keyword(conn, query_text="latency", k=10)

    scores = [score for _row, score in results]
    assert len(scores) == 3
    assert scores[0] > scores[1] > scores[2] > 0


def test_stemming_matches_inflected_forms(conn: sqlite3.Connection) -> None:
    wanted = _add(conn, "The client keeps retrying the upload.")

    results, _total = search_thoughts_by_keyword(conn, query_text="retry", k=10)

    assert _ids(results) == [wanted]


@pytest.mark.parametrize("text", _SYNTAX_TEXTS)
def test_fts_syntax_in_query_never_raises_or_logs(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture, text: str
) -> None:
    _add(conn, "Plain note mentioning col term flag hi a b x near and.")

    with caplog.at_level(logging.WARNING, logger=_QUERIES_LOGGER):
        results, total = search_thoughts_by_keyword(conn, query_text=text, k=10)

    # No warning means the query was valid FTS5, not that the error was caught.
    assert caplog.records == []
    assert total == len(results)


def test_build_fts_query_treats_nul_as_a_separator() -> None:
    assert build_fts_query("a\x00b") == '"a" OR "b"'
    assert build_fts_query("abc\x00") == '"abc"'
    assert build_fts_query("\x00abc") == '"abc"'


def test_build_fts_query_drops_characters_that_cannot_be_encoded() -> None:
    assert build_fts_query("a\ud800b") == '"ab"'
    assert build_fts_query("\ud800") is None


@pytest.mark.parametrize("text", _CONTROL_CHAR_TEXTS)
def test_build_fts_query_quotes_every_term_with_control_characters(text: str) -> None:
    query = build_fts_query(text)
    assert query is not None
    for part in query.split(" OR "):
        assert part.startswith('"')
        assert part.endswith('"')
        assert "\x00" not in part
    query.encode("utf-8")  # raises if a lone surrogate survived


@pytest.mark.parametrize("text", _CONTROL_CHAR_TEXTS)
def test_control_characters_in_query_never_raise_or_log(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture, text: str
) -> None:
    _add(conn, "caching abc ab cd a b line one tab separated def notes")

    with caplog.at_level(logging.WARNING, logger=_QUERIES_LOGGER):
        results, total = search_thoughts_by_keyword(conn, query_text=text, k=10)

    assert caplog.records == []
    assert total == len(results)


def test_text_around_a_nul_still_matches(conn: sqlite3.Connection) -> None:
    wanted = _add(conn, "Caching keeps reads cheap.")
    _add_decoys(conn)

    results, total = search_thoughts_by_keyword(conn, query_text="caching\x00 def", k=10)

    assert _ids(results) == [wanted]
    assert total == 1


@pytest.mark.parametrize(
    ("text", "body"),
    [
        ("col:term*", "The col:term setting"),
        ("-flag", "Pass the flag to the tool"),
        ("NEAR(a b)", "near a b together"),
    ],
)
def test_fts_syntax_is_matched_as_literal_text(
    conn: sqlite3.Connection, text: str, body: str
) -> None:
    wanted = _add(conn, body)
    _add(conn, "Nothing relevant here.")

    results, _total = search_thoughts_by_keyword(conn, query_text=text, k=10)

    assert wanted in _ids(results)


@pytest.mark.parametrize("text", _NO_TERM_TEXTS)
def test_query_without_searchable_text_returns_nothing(
    conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture, text: str
) -> None:
    _add(conn, "A note that exists.")

    with caplog.at_level(logging.WARNING, logger=_QUERIES_LOGGER):
        assert search_thoughts_by_keyword(conn, query_text=text, k=10) == ([], 0)

    assert caplog.records == []


def test_non_positive_k_returns_nothing(conn: sqlite3.Connection) -> None:
    _add(conn, "A note about caching.")

    assert search_thoughts_by_keyword(conn, query_text="caching", k=0) == ([], 0)
    assert search_thoughts_by_keyword(conn, query_text="caching", k=-1) == ([], 0)


def test_total_counts_every_match_beyond_k(conn: sqlite3.Connection) -> None:
    for index in range(5):
        _add(conn, f"cache invalidation note {index}")

    results, total = search_thoughts_by_keyword(conn, query_text="cache", k=2)

    assert len(results) == 2
    assert total == 5


def test_without_a_count_the_total_is_zero_and_no_count_query_runs(
    conn: sqlite3.Connection,
) -> None:
    for index in range(5):
        _add(conn, f"cache invalidation note {index}")
    counted, counted_total = search_thoughts_by_keyword(conn, query_text="cache", k=2)
    statements: list[str] = []
    conn.set_trace_callback(statements.append)
    try:
        results, total = search_thoughts_by_keyword(conn, query_text="cache", k=2, with_count=False)
    finally:
        conn.set_trace_callback(None)

    assert [row["id"] for row, _score in results] == [row["id"] for row, _score in counted]
    assert (counted_total, total) == (5, 0)
    assert [s for s in statements if "COUNT(" in s.upper()] == []


def test_result_rows_carry_the_thought_columns(conn: sqlite3.Connection) -> None:
    thought_id = _add(conn, "Row shape check.", tags=["alpha", "beta"])

    results, _total = search_thoughts_by_keyword(conn, query_text="shape", k=10)

    row, _score = results[0]
    assert row["id"] == thought_id
    assert row["prefix"] == "Lesson"
    assert row["tags"] == ["alpha", "beta"]
    assert row["embedding_status"] == "ok"
    assert {"file_path", "fingerprint", "portability", "vault_name", "captured_by"} <= set(row)


def test_prefix_filter_limits_results_and_count(conn: sqlite3.Connection) -> None:
    lesson = _add(conn, "Pagination uses a cursor.", prefix="Lesson")
    _add(conn, "Pagination decision: offset limit.", prefix="Decision")
    _add(conn, "Pagination pattern for lists.", prefix="Pattern")

    results, total = search_thoughts_by_keyword(
        conn, query_text="pagination", k=10, filter_=Filter(prefix="Lesson")
    )

    assert _ids(results) == [lesson]
    assert total == 1


def test_prefix_filter_accepts_a_list(conn: sqlite3.Connection) -> None:
    lesson = _add(conn, "Pagination uses a cursor.", prefix="Lesson")
    decision = _add(conn, "Pagination decision: offset limit.", prefix="Decision")
    _add(conn, "Pagination pattern for lists.", prefix="Pattern")

    results, total = search_thoughts_by_keyword(
        conn, query_text="pagination", k=10, filter_=Filter(prefix=["Lesson", "Decision"])
    )

    assert set(_ids(results)) == {lesson, decision}
    assert total == 2


def test_tag_filter_limits_results(conn: sqlite3.Connection) -> None:
    tagged = _add(conn, "Index rebuild takes a while.", tags=["ops"])
    _add(conn, "Index rebuild also runs on upgrade.", tags=["docs"])

    results, total = search_thoughts_by_keyword(
        conn, query_text="rebuild", k=10, filter_=Filter(tags=["ops"])
    )

    assert _ids(results) == [tagged]
    assert total == 1


def test_date_filter_limits_results(conn: sqlite3.Connection) -> None:
    now = datetime.now(UTC)
    recent = _add(conn, "Rotation schedule note.", created_at=now)
    _add(conn, "Rotation schedule from long ago.", created_at=now - timedelta(days=90))

    results, total = search_thoughts_by_keyword(
        conn,
        query_text="rotation",
        k=10,
        filter_=Filter(created_after=now - timedelta(days=1)),
    )

    assert _ids(results) == [recent]
    assert total == 1


def test_filter_still_returns_k_rows_when_they_rank_below_the_top_k(
    conn: sqlite3.Connection,
) -> None:
    strong = [_add(conn, "caching caching caching", prefix="Lesson") for _ in range(3)]
    weak = [
        _add(
            conn,
            "A long decision record that mentions caching once among many other unrelated "
            "words about databases, queues, deployment windows and review checklists.",
            prefix="Decision",
        )
        for _ in range(3)
    ]
    _add_decoys(conn)

    unfiltered, _ = search_thoughts_by_keyword(conn, query_text="caching", k=3)
    assert set(_ids(unfiltered)) == set(strong)  # the premise: Decision rows rank lower

    filtered, total = search_thoughts_by_keyword(
        conn, query_text="caching", k=3, filter_=Filter(prefix="Decision")
    )

    assert set(_ids(filtered)) == set(weak)
    assert total == 3


def test_filter_dimensions_combine_with_and(conn: sqlite3.Connection) -> None:
    now = datetime.now(UTC)
    base: dict[str, Any] = {
        "prefix": "Decision",
        "tags": ["ops"],
        "portability": "portable",
        "source": "engram-user",
        "vault_name": "work",
        "created_at": now,
    }
    body = "Rotation schedule note."
    wanted = _add(conn, body, **base)
    for override in (
        {"prefix": "Pattern"},
        {"tags": ["docs"]},
        {"portability": "sensitive"},
        {"source": "bundle-import"},
        {"vault_name": "personal"},
        {"created_at": now - timedelta(days=90)},
        {"created_at": now + timedelta(days=2)},
    ):
        _add(conn, body, **{**base, **override})

    results, total = search_thoughts_by_keyword(
        conn,
        query_text="rotation",
        k=10,
        filter_=Filter(
            prefix=["Lesson", "Decision"],
            tags=["ops", "infra"],
            portability="portable",
            source="engram-user",
            vault="work",
            created_after=now - timedelta(days=1),
            created_before=now + timedelta(days=1),
        ),
    )

    assert _ids(results) == [wanted]
    assert total == 1


def test_filter_matching_nothing_returns_nothing(conn: sqlite3.Connection) -> None:
    _add(conn, "Pagination uses a cursor.", prefix="Lesson")

    results, total = search_thoughts_by_keyword(
        conn, query_text="pagination", k=10, filter_=Filter(prefix="Decision")
    )

    assert (results, total) == ([], 0)


def test_pending_embedding_row_is_excluded(conn: sqlite3.Connection) -> None:
    ready = _add(conn, "Checkpoint compaction note.", embedded=True)
    _add(conn, "Checkpoint compaction note, still pending.", embedded=False)

    results, total = search_thoughts_by_keyword(conn, query_text="checkpoint", k=10)

    assert _ids(results) == [ready]
    assert total == 1


# === only the expected failures are absorbed ===


class _ConnectionFailingOnMatch:
    """Stand-in connection whose keyword-search statements raise a chosen error."""

    def __init__(self, real: sqlite3.Connection, message: str) -> None:
        self._real = real
        self._message = message

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        if "MATCH" in sql:
            raise sqlite3.OperationalError(self._message)
        return self._real.execute(sql, params)


@pytest.mark.parametrize(
    "message",
    [
        "database is locked",
        "disk I/O error",
        "no such table: thoughts",
        "no such column: bogus",
    ],
)
def test_unexpected_operational_error_propagates(conn: sqlite3.Connection, message: str) -> None:
    _add(conn, "A note that would match.")
    failing = cast(sqlite3.Connection, _ConnectionFailingOnMatch(conn, message))

    with pytest.raises(sqlite3.OperationalError, match=message):
        search_thoughts_by_keyword(failing, query_text="match", k=10)


def test_fts5_query_error_returns_nothing_and_warns_without_query_text(
    conn: sqlite3.Connection,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # build_fts_query never emits an unbalanced query; force one to reach the
    # defence-in-depth path. FTS5 reports it as `fts5: syntax error near "..."`, a
    # message that can echo part of the query, so the log line must not carry it.
    _add(conn, "A note that would match.")
    monkeypatch.setattr(
        sqlite_queries, "build_fts_query", lambda *_args, **_kwargs: "secretterm AND"
    )

    with caplog.at_level(logging.WARNING, logger=_QUERIES_LOGGER):
        outcome = search_thoughts_by_keyword(conn, query_text="match", k=10)

    assert outcome == ([], 0)
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "FTS5 rejected the query" in message
    assert "secretterm" not in message
