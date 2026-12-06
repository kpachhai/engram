"""Vector search ranks only the rows a filter admits, and reports true cosine similarity.

A filter used to be applied after the nearest-neighbour cut, so ``k`` close rows that failed
the filter pushed every match out of the result. These tests keep the matching rows far from
the query on purpose: the nearest rows overall are never the ones the filter wants.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Generator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from engram.models.frontmatter import Portability
from engram.models.mcp import Filter
from engram.storage.sqlite import open_connection
from engram.storage.sqlite_queries import (
    cosine_similarity_for_ids,
    insert_thought,
    mark_embedding_status,
    search_thoughts_by_vector,
)

_DIM = 384
_FP = "0" * 64
_K = 5

# More rows than the filtered search's first pass looks at (100 or more), so a test that
# needs a filter to outlast that pass has to seed at least this many close rows.
_PAST_FIRST_PASS = 150

_OLD = datetime(2025, 3, 1, tzinfo=UTC)
_RECENT = datetime(2026, 6, 1, tzinfo=UTC)
_CUTOFF = datetime(2026, 1, 1, tzinfo=UTC)


# The smallest embedding dimension the other storage fixtures use; it keeps a vault of
# several thousand rows quick to build.
_SMALL_DIM = 4


@pytest.fixture
def conn(tmp_path: Path) -> Generator[sqlite3.Connection, None, None]:
    connection = open_connection(tmp_path / "engram.db")
    yield connection
    connection.close()


@pytest.fixture
def small_conn(tmp_path: Path) -> Generator[sqlite3.Connection, None, None]:
    connection = open_connection(tmp_path / "small.db", embedding_dim=_SMALL_DIM)
    yield connection
    connection.close()


def _unit(components: dict[int, float]) -> list[float]:
    """A unit-length vector with the given ``{dimension: weight}`` components."""
    vector = [0.0] * _DIM
    for dimension, weight in components.items():
        vector[dimension] = weight
    length = math.sqrt(sum(value * value for value in vector))
    return [value / length for value in vector]


_QUERY = _unit({0: 1.0})


def _near_copy(rank: int) -> list[float]:
    """Close to the query; a higher rank leans further away, so cosine falls with rank."""
    return _unit({0: 1.0, 1 + rank: 0.002 * (rank + 1)})


def _far(rank: int) -> list[float]:
    """Loosely related to the query (cosine about 0.29, falling with rank)."""
    return _unit({0: 0.3 - 0.05 * rank, 200 + rank: 1.0})


def _angled(angle: float) -> list[float]:
    """A unit vector for a ``_SMALL_DIM`` vault, ``angle`` radians off the first axis."""
    return [math.cos(angle), math.sin(angle), 0.0, 0.0]


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=True))
    return dot / (math.hypot(*left) * math.hypot(*right))


def _capture(
    conn: sqlite3.Connection,
    vector: Sequence[float] | None,
    *,
    thought_id: str | None = None,
    prefix: str = "Lesson",
    created_at: datetime = _RECENT,
    tags: Sequence[str] | None = None,
    vault_name: str = "default",
    source: str = "engram-user",
    portability: Portability = "portable",
) -> str:
    """Insert a thought (embedded when ``vector`` is given) and return its id."""
    new_id = thought_id or str(uuid4())
    insert_thought(
        conn,
        thought_id=new_id,
        prefix=prefix,
        portability=portability,
        source=source,
        created_at=created_at,
        updated_at=created_at,
        fingerprint=_FP,
        file_path=f"{prefix.lower()}/{new_id}.md",
        vault_name=vault_name,
        tags=tags,
        embedding=vector,
    )
    return new_id


def _seed_ranked(
    conn: sqlite3.Connection,
    count: int,
    *,
    start_rank: int = 0,
    **attributes: Any,
) -> list[str]:
    """Insert near copies of the query, nearest first; return their ids in that order."""
    return [
        _capture(conn, _near_copy(start_rank + offset), **attributes) for offset in range(count)
    ]


def _seed_far(conn: sqlite3.Connection, count: int, **attributes: Any) -> list[str]:
    """Insert loosely related rows, nearest first; return their ids in that order."""
    return [_capture(conn, _far(rank), **attributes) for rank in range(count)]


def _ids(results: Sequence[tuple[dict[str, Any], float]]) -> list[str]:
    return [row["id"] for row, _similarity in results]


def _scan_statements(statements: Sequence[str]) -> list[str]:
    """The traced statements that computed cosine distances without a nearest-neighbour cut."""
    return [text for text in statements if "vec_distance_cosine" in text and "MATCH" not in text]


# === true cosine similarity ===


def test_vector_search_reports_true_cosine_similarity(conn: sqlite3.Connection) -> None:
    _capture(conn, _unit({0: 0.9, 1: math.sqrt(1 - 0.9**2)}))

    results, _ = search_thoughts_by_vector(conn, query_vector=_QUERY, k=_K)

    assert results[0][1] == pytest.approx(0.9, abs=1e-3)


def test_similarity_does_not_depend_on_stored_vector_length(conn: sqlite3.Connection) -> None:
    stretched = [3.0 * value for value in _unit({0: 0.9, 1: math.sqrt(1 - 0.9**2)})]
    _capture(conn, stretched)

    results, _ = search_thoughts_by_vector(conn, query_vector=_QUERY, k=_K)

    assert results[0][1] == pytest.approx(0.9, abs=1e-3)


def test_opposite_vector_scores_zero(conn: sqlite3.Connection) -> None:
    _capture(conn, _unit({0: -1.0}))

    results, _ = search_thoughts_by_vector(conn, query_vector=_QUERY, k=_K)

    assert results[0][1] == 0.0


def test_zero_vector_row_ranks_last_with_zero_similarity(conn: sqlite3.Connection) -> None:
    empty_id = _capture(conn, [0.0] * _DIM)
    match_id = _capture(conn, _near_copy(0))

    results, total_found = search_thoughts_by_vector(conn, query_vector=_QUERY, k=_K)

    assert total_found == 2
    assert _ids(results) == [match_id, empty_id]
    assert results[1][1] == 0.0


def test_zero_query_vector_returns_rows_with_zero_similarity(conn: sqlite3.Connection) -> None:
    _seed_ranked(conn, 3)

    results, _ = search_thoughts_by_vector(conn, query_vector=[0.0] * _DIM, k=_K)

    assert len(results) == 3
    assert {similarity for _row, similarity in results} == {0.0}


@pytest.mark.parametrize("filter_", [None, Filter(prefix="Lesson")])
def test_equal_similarity_ties_break_by_id(
    conn: sqlite3.Connection, filter_: Filter | None
) -> None:
    tied_ids = [f"00000000-0000-0000-0000-00000000000{digit}" for digit in (4, 2, 3, 1)]
    for tied_id in tied_ids:
        _capture(conn, _near_copy(0), thought_id=tied_id)

    results, _ = search_thoughts_by_vector(conn, query_vector=_QUERY, k=10, filter_=filter_)

    assert _ids(results) == sorted(tied_ids)


@pytest.mark.parametrize("filter_", [None, Filter(prefix="Lesson")])
@pytest.mark.parametrize("insertion_order", ["ascending", "descending"])
def test_ties_at_the_cut_keep_the_smallest_ids(
    conn: sqlite3.Connection, filter_: Filter | None, insertion_order: str
) -> None:
    tied_ids = [f"00000000-0000-0000-0000-00000000000{digit}" for digit in range(1, 9)]
    insertion = tied_ids if insertion_order == "ascending" else list(reversed(tied_ids))
    for tied_id in insertion:
        _capture(conn, _near_copy(0), thought_id=tied_id)

    results, total_found = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=3, filter_=filter_
    )

    assert _ids(results) == tied_ids[:3]
    assert total_found == 8


# === a filter keeps k matches that are not among the nearest neighbours ===


@pytest.mark.parametrize("near_count", [30, _PAST_FIRST_PASS])
def test_prefix_filter_returns_k_when_matches_exist(
    conn: sqlite3.Connection, near_count: int
) -> None:
    _seed_ranked(conn, near_count, prefix="Lesson")
    decision_ids = _seed_far(conn, _K, prefix="Decision")

    results, total_found = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=_K, filter_=Filter(prefix="Decision")
    )

    assert _ids(results) == decision_ids
    assert {row["prefix"] for row, _similarity in results} == {"Decision"}
    assert total_found == _K


@pytest.mark.parametrize("near_count", [30, _PAST_FIRST_PASS])
def test_date_filter_returns_k_when_matches_exist(
    conn: sqlite3.Connection, near_count: int
) -> None:
    _seed_ranked(conn, near_count, created_at=_RECENT)
    old_ids = _seed_far(conn, _K, created_at=_OLD)

    results, total_found = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=_K, filter_=Filter(created_before=_CUTOFF)
    )

    assert _ids(results) == old_ids
    assert total_found == _K


def test_filter_ranks_matches_by_true_cosine(conn: sqlite3.Connection) -> None:
    _seed_ranked(conn, _PAST_FIRST_PASS, prefix="Lesson")
    decision_ids = _seed_far(conn, 3, prefix="Decision")
    stored = {decision_id: _far(rank) for rank, decision_id in enumerate(decision_ids)}

    results, _ = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=_K, filter_=Filter(prefix="Decision")
    )

    assert len(results) == 3
    for row, similarity in results:
        assert similarity == pytest.approx(_cosine(_QUERY, stored[row["id"]]), abs=1e-4)


def test_broad_filter_returns_the_best_k_eligible_rows(conn: sqlite3.Connection) -> None:
    # The 20 nearest rows overall fail the filter; the best eligible rows come right after.
    _seed_ranked(conn, 20, prefix="Decision")
    lesson_ids = _seed_ranked(conn, 130, start_rank=20, prefix="Lesson")
    statements: list[str] = []
    conn.set_trace_callback(statements.append)

    results, total_found = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=_K, filter_=Filter(prefix="Lesson")
    )
    conn.set_trace_callback(None)

    assert _ids(results) == lesson_ids[:_K]
    assert total_found == 130
    assert _scan_statements(statements) == []


def test_narrow_filter_returns_every_match_best_first(conn: sqlite3.Connection) -> None:
    _seed_ranked(conn, _PAST_FIRST_PASS, prefix="Lesson")
    decision_ids = _seed_far(conn, 3, prefix="Decision")
    statements: list[str] = []
    conn.set_trace_callback(statements.append)

    results, total_found = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=_K, filter_=Filter(prefix="Decision")
    )
    conn.set_trace_callback(None)

    assert _ids(results) == decision_ids
    assert total_found == 3
    assert len(_scan_statements(statements)) == 1


def test_first_pass_looks_at_ten_times_k_rows(conn: sqlite3.Connection) -> None:
    k = 15  # the first pass reads 150 rows, not the 100-row minimum
    _seed_ranked(conn, 100, prefix="Lesson")
    # The matches sit at ranks 100-114 of the vault's nearest neighbours.
    decision_ids = _seed_ranked(conn, k, start_rank=100, prefix="Decision")
    _seed_ranked(conn, 40, start_rank=100 + k, prefix="Lesson")
    statements: list[str] = []
    conn.set_trace_callback(statements.append)

    results, total_found = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=k, filter_=Filter(prefix="Decision")
    )
    conn.set_trace_callback(None)

    assert _ids(results) == decision_ids
    assert total_found == k
    assert _scan_statements(statements) == []


def test_first_pass_is_capped_at_the_index_limit(small_conn: sqlite3.Connection) -> None:
    k = 410  # ten times k is 4100, above the 4096 rows one nearest-neighbour query can return
    # More than 4096 rows are nearer to the query than any match.
    for index in range(4200):
        _capture(small_conn, _angled(1e-4 * (index + 1)), prefix="Lesson")
    decision_ids = [
        _capture(small_conn, _angled(1.2 + 1e-3 * index), prefix="Decision") for index in range(k)
    ]
    statements: list[str] = []
    small_conn.set_trace_callback(statements.append)

    results, total_found = search_thoughts_by_vector(
        small_conn, query_vector=_angled(0.0), k=k, filter_=Filter(prefix="Decision")
    )
    small_conn.set_trace_callback(None)

    assert _ids(results) == decision_ids
    assert total_found == k
    assert len(_scan_statements(statements)) == 1


def test_filter_matching_nothing_returns_nothing(conn: sqlite3.Connection) -> None:
    _seed_ranked(conn, 10)

    results, total_found = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=_K, filter_=Filter(prefix="Decision")
    )

    assert results == []
    assert total_found == 0


def test_total_found_counts_every_eligible_row_not_just_k(conn: sqlite3.Connection) -> None:
    _seed_ranked(conn, 40, prefix="Lesson")
    _seed_far(conn, 7, prefix="Decision")

    _, unfiltered_total = search_thoughts_by_vector(conn, query_vector=_QUERY, k=_K)
    results, filtered_total = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=_K, filter_=Filter(prefix="Decision")
    )

    assert unfiltered_total == 47
    assert filtered_total == 7
    assert len(results) == _K


_FAR_ROW_ATTRIBUTES: dict[str, tuple[Filter, dict[str, Any]]] = {
    "tags": (Filter(tags=["rare"]), {"tags": ["rare", "other"]}),
    "vault": (Filter(vault="elsewhere"), {"vault_name": "elsewhere"}),
    "source": (Filter(source="imported"), {"source": "imported"}),
    "portability": (Filter(portability="sensitive"), {"portability": "sensitive"}),
    "prefix list": (Filter(prefix=["Decision", "Pattern"]), {"prefix": "Pattern"}),
    "created_after": (
        Filter(created_after=_RECENT + timedelta(days=30)),
        {"created_at": _RECENT + timedelta(days=60)},
    ),
}


@pytest.mark.parametrize("case", list(_FAR_ROW_ATTRIBUTES))
def test_every_filter_field_selects_rows_outside_the_nearest_neighbours(
    conn: sqlite3.Connection, case: str
) -> None:
    filter_, attributes = _FAR_ROW_ATTRIBUTES[case]
    _seed_ranked(conn, _PAST_FIRST_PASS)
    far_ids = _seed_far(conn, _K, **attributes)

    results, total_found = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=_K, filter_=filter_
    )

    assert _ids(results) == far_ids
    assert total_found == _K


def test_combined_filters_all_apply(conn: sqlite3.Connection) -> None:
    _seed_ranked(conn, _PAST_FIRST_PASS, prefix="Decision", tags=["rare"])
    _seed_far(conn, 3, prefix="Decision", tags=["common"])
    wanted_ids = _seed_far(conn, 2, prefix="Decision", tags=["rare"], vault_name="elsewhere")

    results, total_found = search_thoughts_by_vector(
        conn,
        query_vector=_QUERY,
        k=_K,
        filter_=Filter(prefix="Decision", tags=["rare"], vault="elsewhere"),
    )

    assert _ids(results) == wanted_ids
    assert total_found == 2


# === rows that are not searchable ===


@pytest.mark.parametrize("filter_", [None, Filter(prefix="Lesson")])
def test_pending_rows_never_displace_searchable_ones(
    conn: sqlite3.Connection, filter_: Filter | None
) -> None:
    # The nearest row keeps a stale embedding but is waiting to be re-embedded.
    stale_id = _capture(conn, _near_copy(0))
    mark_embedding_status(conn, stale_id, "pending")
    searchable_ids = _seed_ranked(conn, 5, start_rank=1)
    _capture(conn, None)  # pending, no embedding row at all

    results, total_found = search_thoughts_by_vector(
        conn, query_vector=_QUERY, k=3, filter_=filter_
    )

    assert _ids(results) == searchable_ids[:3]
    assert total_found == 5


def test_a_pending_row_among_the_nearest_does_not_force_an_exact_scan(
    conn: sqlite3.Connection,
) -> None:
    stale_id = _capture(conn, _near_copy(0))
    mark_embedding_status(conn, stale_id, "pending")
    searchable_ids = _seed_ranked(conn, 3, start_rank=1)
    _seed_ranked(conn, 20, start_rank=4)
    statements: list[str] = []
    conn.set_trace_callback(statements.append)

    results, total_found = search_thoughts_by_vector(conn, query_vector=_QUERY, k=3)
    conn.set_trace_callback(None)

    assert _ids(results) == searchable_ids
    assert total_found == 23
    assert _scan_statements(statements) == []


def test_k_larger_than_the_eligible_set_returns_all_of_it(conn: sqlite3.Connection) -> None:
    ids = _seed_ranked(conn, 4)

    results, total_found = search_thoughts_by_vector(conn, query_vector=_QUERY, k=50)

    assert _ids(results) == ids
    assert total_found == 4


def test_k_beyond_the_nearest_neighbour_limit_still_returns_rows(
    conn: sqlite3.Connection,
) -> None:
    ids = _seed_ranked(conn, 12)

    results, _ = search_thoughts_by_vector(conn, query_vector=_QUERY, k=5000)

    assert _ids(results) == ids


# === cosine_similarity_for_ids ===


def test_cosine_similarity_for_ids_matches_search(conn: sqlite3.Connection) -> None:
    near_id = _capture(conn, _near_copy(0))
    far_id = _capture(conn, _far(0))
    searched = {
        row["id"]: similarity
        for row, similarity in search_thoughts_by_vector(conn, query_vector=_QUERY, k=_K)[0]
    }

    scores = cosine_similarity_for_ids(conn, [near_id, far_id], _QUERY)

    assert scores == pytest.approx(searched)
    assert scores[far_id] == pytest.approx(_cosine(_QUERY, _far(0)), abs=1e-4)


def test_cosine_similarity_for_ids_omits_rows_without_an_embedding(
    conn: sqlite3.Connection,
) -> None:
    embedded_id = _capture(conn, _near_copy(0))
    pending_id = _capture(conn, None)

    scores = cosine_similarity_for_ids(conn, [embedded_id, pending_id, str(uuid4())], _QUERY)

    assert set(scores) == {embedded_id}


def test_cosine_similarity_for_ids_with_no_ids_returns_nothing(conn: sqlite3.Connection) -> None:
    _capture(conn, _near_copy(0))

    assert cosine_similarity_for_ids(conn, [], _QUERY) == {}


def test_cosine_similarity_for_ids_clamps_to_zero_one(conn: sqlite3.Connection) -> None:
    opposite_id = _capture(conn, _unit({0: -1.0}))
    empty_id = _capture(conn, [0.0] * _DIM)
    same_id = _capture(conn, _QUERY)

    scores = cosine_similarity_for_ids(conn, [opposite_id, empty_id, same_id], _QUERY)

    assert scores == {opposite_id: 0.0, empty_id: 0.0, same_id: pytest.approx(1.0)}


def test_cosine_similarity_for_ids_handles_a_long_id_list(conn: sqlite3.Connection) -> None:
    real_ids = _seed_ranked(conn, 3)
    absent_ids = [str(uuid4()) for _ in range(2500)]
    # Real ids at the start, middle and end of a long list: none is lost among the absent ones.
    ids = [real_ids[0], *absent_ids[:1200], real_ids[1], *absent_ids[1200:], real_ids[2]]

    scores = cosine_similarity_for_ids(conn, ids, _QUERY)

    assert set(scores) == set(real_ids)


def test_cosine_similarity_for_ids_binds_ids_as_values(conn: sqlite3.Connection) -> None:
    _capture(conn, _near_copy(0))
    hostile = "x') OR 1=1 --"

    # Read as SQL the id would match every row; bound as a value it matches none.
    assert cosine_similarity_for_ids(conn, [hostile], _QUERY) == {}
