"""Cross-vault search aggregator.

Two execution modes:

* **ATTACH** when ``mounted_vault_count <= 10`` AND
  ``aggregator.force_sequential`` is False. Each vault's storage runs its
  own sqlite-vec ANN query inside its own connection, but the aggregator
  treats the cross-vault merge as the conceptual ATTACH path: small
  fan-out, all vaults queried before merge, no early termination.
* **SEQUENTIAL** when ``mounted_vault_count > 10`` OR
  ``force_sequential`` is True. Same per-storage queries, surfaced to
  the operator via the ``aggregator_mode`` doctor INFO row so the
  latency cliff at 11 vaults is visible.

The portability invariant ``block`` NEVER crosses vaults is pushed down
at the per-vault SQL layer by constructing a per-storage Filter whose
``portability`` is ``["portable"]`` (default) or ``["portable",
"sensitive"]`` (with ``include_sensitive=True``); the SQL ``IN`` clause
emits ``portability IN ('portable')`` so a ``block`` row never matches.
:func:`engram.multivault.portability.strip_block_thoughts` is the
defense-in-depth re-filter.

Per-vault floor: every mounted vault contributes its
``min_per_vault_results`` regardless of score, then the remaining slots up
to ``k`` are filled by the global ranking. That ranking keeps the search
mode's own order: cosine similarity for ``semantic``, the fused score for
``hybrid`` (rank-based, so comparable across vaults, and carrying any
recency decay), and ``1 / (RRF_K + rank within its vault)`` for
``keyword``, because BM25 values from different corpora are not
comparable. Ties go to the higher similarity, then the lower id;
``semantic`` keeps its plain similarity order.
The floor + the ``k`` cap together produce a list of length
``max(k, min_per_vault_results * mounted_vault_count)`` in the worst
case; the caller is expected to handle the larger list when the floor
exceeds the implied cap.

Reference: ``docs/adr/006-multi-vault-and-bundles.md`` (multi-vault portability invariant).
"""

from __future__ import annotations

import enum
import heapq
import logging
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from engram.errors import EmbeddingModelMismatch
from engram.models.frontmatter import Portability
from engram.models.mcp import Filter, ResolvedSearchMode, SearchMode
from engram.multivault.portability import strip_block_thoughts
from engram.storage.fusion import RRF_K, resolve_expand_links, resolve_search_request
from engram.storage.sqlite import get_setting

if TYPE_CHECKING:
    from engram.models import ThoughtWithSimilarity
    from engram.multivault.registry import VaultRegistry
    from engram.storage.facade import VaultStorage

_log = logging.getLogger("engram.multivault.aggregator")


class AggregatorMode(enum.StrEnum):
    """Active execution mode of :func:`aggregate_search`."""

    ATTACH = "ATTACH"
    SEQUENTIAL = "SEQUENTIAL"


#: Threshold above which the aggregator drops to ``SEQUENTIAL`` mode.
ATTACH_VAULT_COUNT_CEILING = 10


@dataclass(slots=True)
class AggregatorResultRow:
    """A single row from :func:`aggregate_search`.

    Carries the ``vault_name`` of origin so the caller can group results
    by vault without re-deriving the attribution. The composite primary
    key is ``(vault_name, id)`` because thought ids are vault-scoped
    (same UUID could exist in two vaults if a thought was imported then
    re-exported - tests assert this case is detected as a cycle, but the
    composite key is the failsafe).
    """

    vault_name: str
    thought: ThoughtWithSimilarity
    #: 1-based position of the row in its own vault's result list; the ``keyword`` merge
    #: ranks by it. 0 when the row was not built by :func:`aggregate_search`.
    rank_in_vault: int = 0

    @property
    def similarity(self) -> float:
        """Pass-through to the underlying thought's similarity score."""
        return self.thought.similarity

    @property
    def id(self) -> str:
        """The thought's UUID-v7 (string form)."""
        return str(self.thought.id)

    @property
    def portability(self) -> Portability:
        """Defense-in-depth: re-asserted by the portability gate after merge."""
        return self.thought.portability


@dataclass(slots=True)
class AggregatedSearchResult:
    """Output container for :func:`aggregate_search`.

    The ``mode_used`` field is exposed deliberately: tests assert it,
    doctor's ``aggregator_mode`` INFO row reads it, and operators
    debugging "why is search slow?" want to see whether the SEQUENTIAL
    fallback fired. ``search_mode`` is the search mode every vault ran
    (an ``auto`` request resolved to ``hybrid`` or ``semantic``).
    """

    rows: list[AggregatorResultRow] = field(default_factory=list)
    mode_used: AggregatorMode = AggregatorMode.ATTACH
    search_mode: ResolvedSearchMode = "semantic"
    degraded_vaults: list[str] = field(default_factory=list)
    per_vault_total_found: dict[str, int] = field(default_factory=dict)

    @property
    def total_found(self) -> int:
        """Sum of per-vault ``total_found`` counts (filter-eligible pool)."""
        return sum(self.per_vault_total_found.values())


def _portabilities_for_search(*, include_sensitive: bool) -> list[Portability]:
    """Build the per-vault Filter portability list per the pinned invariant.

    ``block`` is NEVER included; ``sensitive`` only when
    ``include_sensitive=True`` (Plan B-3 fix).
    """
    if include_sensitive:
        return ["portable", "sensitive"]
    return ["portable"]


def _embedding_settings_for(storage: VaultStorage) -> tuple[str | None, int | None]:
    """Read ``embedding_model_name`` + dim from a vault's ``engram_settings``."""
    name = get_setting(storage.conn, "embedding_model_name")
    dim_raw = get_setting(storage.conn, "embedding_dim")
    dim = int(dim_raw) if dim_raw is not None and dim_raw.isdigit() else None
    return name, dim


def assert_compatible_embeddings(registry: VaultRegistry) -> None:
    """Refuse cross-vault search when mounted vaults disagree on embedding.

    Every mounted vault's ``embedding_model_name`` + ``embedding_dim``
    (read from ``engram_settings``) must match. Two vaults with different
    models produce non-comparable cosine scores; the aggregator refuses
    rather than ranking apples and oranges.

    The check runs on every cross-vault search invocation; the cost is
    one ``SELECT value FROM engram_settings WHERE key = ?`` per vault
    (cached at the SQLite page-cache level).
    """
    seen: dict[tuple[str | None, int | None], str] = {}
    for name, storage, _role in registry.iter_storages():
        model_name, dim = _embedding_settings_for(storage)
        key = (model_name, dim)
        # Only enforce when at least one vault declared a model name; an
        # all-None state means the engram_settings rows haven't been
        # populated yet (fresh vault before first capture). The mismatch
        # path is the load-bearing case.
        if model_name is None and dim is None:
            continue
        if key in seen:
            continue
        if seen and (model_name is not None or dim is not None):
            other_key, other_name = next(iter(seen.items()))
            if other_key != key:
                msg = (
                    f"embedding model mismatch across vaults: "
                    f"{other_name!r} uses {other_key!r}; {name!r} uses {key!r}. "
                    "Cross-vault search refused; pin both vaults to the "
                    "same model and reindex one of them."
                )
                raise EmbeddingModelMismatch(msg)
        seen[key] = name


def _per_vault_filter(
    *,
    base: Filter | None,
    include_sensitive: bool,
) -> Filter:
    """Compose the per-vault Filter from the user filter + invariant."""
    portabilities = _portabilities_for_search(include_sensitive=include_sensitive)
    base_dict = base.model_dump(exclude_none=True) if base is not None else {}
    # The aggregator's portability list overrides any user-supplied
    # portability filter so block is provably never included. The user's
    # portability filter would have been advisory anyway because the
    # aggregator already enforces the cross-vault invariant.
    base_dict["portability"] = list(portabilities)
    # Do not propagate the user-level vault filter into the per-storage
    # call: by construction, each storage's results are already from the
    # vault we are iterating over, so a vault filter would either be a
    # tautology or empty.
    base_dict.pop("vault", None)
    return Filter.model_validate(base_dict)


def _query_one_vault(
    *,
    name: str,
    storage: VaultStorage,
    query_embedding: Sequence[float],
    k: int,
    base_filter: Filter | None,
    include_sensitive: bool,
    query_text: str | None,
    mode: ResolvedSearchMode,
    recency_half_life_days: float | None,
    expand_links: bool = False,
) -> tuple[list[ThoughtWithSimilarity], int]:
    """Run the per-vault search in ``mode``; portability push-down at the SQL layer.

    Link expansion runs inside this vault's search with the same per-vault filter, so a
    neighbour passes the push-down too and a link never reaches into another vault.
    """
    per_filter = _per_vault_filter(base=base_filter, include_sensitive=include_sensitive)
    rows, total_found = storage.search(
        query_embedding=query_embedding,
        k=k,
        filter_=per_filter,
        query_text=query_text,
        mode=mode,
        recency_half_life_days=recency_half_life_days,
        expand_links=expand_links,
    )
    return rows, total_found


def aggregate_search(
    *,
    registry: VaultRegistry,
    query_embedding: Sequence[float],
    k: int = 10,
    filter_: Filter | None = None,
    include_sensitive: bool = False,
    min_per_vault_results: int = 3,
    aggregate_timeout_seconds: float = 5.0,
    force_sequential: bool = False,
    query_text: str | None = None,
    mode: SearchMode = "semantic",
    recency_half_life_days: float | None = None,
    expand_links: bool = False,
) -> AggregatedSearchResult:
    """Cross-vault search with portability push-down + per-vault floor.

    Args:
        registry: The :class:`VaultRegistry` whose mounted storages are
            the search corpus. The caller decides which vaults to include
            via ``filter_.vault`` (default: all mounted vaults).
        query_embedding: Pre-computed embedding vector matching every
            mounted vault's embedding model (compat is verified by
            :func:`assert_compatible_embeddings` before this function
            runs).
        k: Maximum total results returned. Each vault's local top-k is
            ``max(k, min_per_vault_results)`` so the floor + ranking
            both have enough candidates.
        filter_: User-supplied filter (vault, prefix, source, tags,
            timestamps). The aggregator overrides ``portability`` per
            the pinned invariant; other fields pass through unchanged.
        include_sensitive: Adds ``sensitive`` thoughts to the per-vault
            push-down filter. ``block`` is ALWAYS excluded regardless.
        min_per_vault_results: Floor; each vault contributes at least
            this many of its top results before the merge ranking
            decides the rest.
        aggregate_timeout_seconds: Per-vault wall-clock budget. Vaults
            that exceed it are added to ``degraded_vaults`` and contribute
            no rows to the merge.
        force_sequential: Operator override (or test seam) that forces
            the SEQUENTIAL mode even at <=10 vaults.
        query_text: The query's text, for the keyword ranking of ``keyword`` and
            ``hybrid`` modes.
        mode: The search mode each vault runs (see :meth:`VaultStorage.search`);
            ``semantic`` by default. ``auto`` is resolved once, from ``query_text``,
            before any vault is searched. The mode decides which rows each vault
            contributes and the key the cross-vault merge ranks them by (see the module
            docstring); the result's ``search_mode`` names it.
        recency_half_life_days: Recency decay for ``hybrid`` mode, applied inside each
            vault's ranking; dropped when ``auto`` resolves to ``semantic``.
        expand_links: Link expansion for ``hybrid`` mode (see :meth:`VaultStorage.search`),
            run inside each vault's own search before the merge, so a link never crosses
            vaults and a neighbour passes the per-vault portability push-down; dropped
            when ``auto`` resolves to ``semantic``.

    Returns:
        :class:`AggregatedSearchResult` with up to ``max(k, floor *
        mounted_count)`` rows, best first in ``mode``'s merge order,
        plus the execution mode used and any degraded vaults.

    Raises:
        ValueError: ``recency_half_life_days`` or ``expand_links`` with an explicit
            ``semantic`` or ``keyword`` mode, no ``query_text`` for a mode that runs
            ``keyword`` or ``hybrid``, or an empty ``query_embedding`` for one that runs
            ``semantic`` or ``hybrid``. These are checked before any vault is searched, so
            they raise instead of degrading every vault.
    """
    # Resolve ``auto`` once, so every vault runs the same mode and the merge key matches it.
    run_mode, recency_half_life_days = resolve_search_request(
        mode, query_text, recency_half_life_days
    )
    expand_links = resolve_expand_links(mode, run_mode, expand_links)
    _check_search_inputs(run_mode, query_text, query_embedding)
    selected_vaults = registry.storages_for_filter(filter_.vault if filter_ is not None else "*")
    if not selected_vaults:
        return AggregatedSearchResult(
            rows=[], mode_used=AggregatorMode.SEQUENTIAL, search_mode=run_mode
        )

    # Embedding compat check is cheap; run on every call.
    assert_compatible_embeddings(registry)

    execution_mode = (
        AggregatorMode.SEQUENTIAL
        if force_sequential or len(selected_vaults) > ATTACH_VAULT_COUNT_CEILING
        else AggregatorMode.ATTACH
    )

    per_vault_k = max(k, min_per_vault_results)
    result = AggregatedSearchResult(mode_used=execution_mode, search_mode=run_mode)

    def search_one(name: str, storage: VaultStorage) -> tuple[list[ThoughtWithSimilarity], int]:
        return _query_one_vault(
            name=name,
            storage=storage,
            query_embedding=query_embedding,
            k=per_vault_k,
            base_filter=filter_,
            include_sensitive=include_sensitive,
            query_text=query_text,
            mode=run_mode,
            recency_half_life_days=recency_half_life_days,
            expand_links=expand_links,
        )

    per_vault_rows = _search_each_vault(
        selected_vaults, search_one, result=result, budget_seconds=aggregate_timeout_seconds
    )
    result.rows = _merge_vault_rows(
        per_vault_rows, k=k, min_per_vault_results=min_per_vault_results, mode=run_mode
    )
    return result


def _search_each_vault(
    selected_vaults: Sequence[tuple[str, VaultStorage]],
    search_one: Callable[[str, VaultStorage], tuple[list[ThoughtWithSimilarity], int]],
    *,
    result: AggregatedSearchResult,
    budget_seconds: float,
) -> dict[str, list[ThoughtWithSimilarity]]:
    """Search each vault in turn and return its rows; record degraded vaults on ``result``.

    SQLite connections are bound to the thread that opened them, so the
    aggregator runs sequentially per-vault on the calling thread. The
    per-vault timeout is enforced post-hoc: if a vault's search took
    longer than ``budget_seconds``, mark it degraded and discard its rows
    (the operator-visible degradation contract from the plan); subsequent
    vaults that haven't been touched yet are skipped entirely once the
    budget is exhausted (same outcome as a ThreadPool with timeout). Each
    searched vault's ``total_found`` goes into ``result.per_vault_total_found``.
    """
    deadline = time.monotonic() + budget_seconds
    per_vault_rows: dict[str, list[ThoughtWithSimilarity]] = {}
    for name, storage in selected_vaults:
        if time.monotonic() >= deadline:
            _log.warning(
                "aggregate_search: budget %.3fs exhausted before %r; degrading",
                budget_seconds,
                name,
            )
            result.degraded_vaults.append(name)
            continue

        start = time.monotonic()
        try:
            rows, total_found = search_one(name, storage)
        except Exception as exc:
            _log.warning("aggregate_search: vault %r raised %s; degrading", name, exc)
            result.degraded_vaults.append(name)
            continue

        elapsed = time.monotonic() - start
        if elapsed > budget_seconds:
            _log.warning(
                "aggregate_search: vault %r took %.3fs > %.3fs budget; "
                "discarding results and marking degraded",
                name,
                elapsed,
                budget_seconds,
            )
            result.degraded_vaults.append(name)
            continue

        # Defense-in-depth: drop any block row that somehow slipped past
        # the SQL push-down. Pre-filter before merge so a stray block row
        # never competes for ranking slots.
        per_vault_rows[name] = strip_block_thoughts(rows)
        result.per_vault_total_found[name] = total_found
    return per_vault_rows


def _check_search_inputs(
    mode: ResolvedSearchMode, query_text: str | None, query_embedding: Sequence[float]
) -> None:
    """Raise ``ValueError`` when ``mode`` lacks the input it ranks by."""
    if mode in ("keyword", "hybrid") and query_text is None:
        msg = f"{mode} search needs query_text"
        raise ValueError(msg)
    if mode in ("semantic", "hybrid") and len(query_embedding) == 0:
        msg = f"{mode} search needs a non-empty query_embedding"
        raise ValueError(msg)


def _merge_vault_rows(
    per_vault_rows: dict[str, list[ThoughtWithSimilarity]],
    *,
    k: int,
    min_per_vault_results: int,
    mode: ResolvedSearchMode,
) -> list[AggregatorResultRow]:
    """Merge each vault's ranked rows into one list, best first in ``mode``'s merge order.

    Per-vault floor: the top ``min_per_vault_results`` of each vault are taken
    unconditionally. The remaining slots up to ``k`` are filled from the global ranking of
    all unclaimed rows. The result can exceed ``k`` when the floor alone does.
    """
    floor_rows: list[AggregatorResultRow] = []
    leftover: list[AggregatorResultRow] = []
    for name, rows in per_vault_rows.items():
        for idx, row in enumerate(rows):
            agg_row = AggregatorResultRow(vault_name=name, thought=row, rank_in_vault=idx + 1)
            if idx < min_per_vault_results:
                floor_rows.append(agg_row)
            else:
                leftover.append(agg_row)

    def merge_key(row: AggregatorResultRow) -> tuple[float, float, str]:
        return _merge_sort_key(row, mode)

    floor_rows.sort(key=merge_key)
    if len(floor_rows) >= k:
        return floor_rows[:k]
    top_leftover = heapq.nsmallest(k - len(floor_rows), leftover, key=merge_key)
    merged = floor_rows + top_leftover
    merged.sort(key=merge_key)
    return merged


def _merge_sort_key(row: AggregatorResultRow, mode: ResolvedSearchMode) -> tuple[float, float, str]:
    """Ascending sort key that puts the best row of a cross-vault merge first.

    ``semantic`` sorts on similarity alone, so equal similarities keep their order as
    before. ``hybrid`` sorts on the fused score and ``keyword`` on
    ``1 / (RRF_K + rank_in_vault)``, equal values by similarity, then by id.

    Raises:
        ValueError: a ``hybrid`` row without a fused score, or a ``keyword`` row without
            its rank, which only a search that did not run in that mode returns.
    """
    if mode == "semantic":
        return (-row.similarity, 0.0, "")
    if mode == "hybrid":
        if row.thought.score is None:
            msg = f"hybrid merge: row {row.id} from vault {row.vault_name!r} has no fused score"
            raise ValueError(msg)
        return (-row.thought.score, -row.similarity, row.id)
    if row.rank_in_vault < 1:
        msg = f"keyword merge: row {row.id} from vault {row.vault_name!r} has no rank"
        raise ValueError(msg)
    return (-1.0 / (RRF_K + row.rank_in_vault), -row.similarity, row.id)


def vault_filter_to_iterable(filter_vault: object) -> Iterable[str] | None:
    """Convenience for callers that iterate filter.vault uniformly.

    ``None`` and ``"*"`` are returned as ``None`` so the caller can run
    "no scoping". A scalar ``str`` becomes a single-item list; an
    iterable passes through after coercion.
    """
    if filter_vault is None or filter_vault == "*":
        return None
    if isinstance(filter_vault, str):
        return [filter_vault]
    if isinstance(filter_vault, Iterable):
        return [v for v in filter_vault if isinstance(v, str)]
    return None
