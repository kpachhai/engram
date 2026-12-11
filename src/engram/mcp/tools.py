"""Pure async tool handlers for the core MCP tools.

These handlers take an explicit :class:`VaultStorage` and
:class:`EmbeddingProvider` so unit tests can call them directly without
spinning up the FastMCP server. The wiring layer in :mod:`engram.mcp.server`
binds them to FastMCP's tool registration.

Per the MCP tool-surface contract (ADR 002), the core tools are:

* ``capture_thought`` - write a new thought; embedding may fail (pending status).
* ``search_thoughts`` - auto (default), hybrid, semantic or keyword search with metadata
  filter; pending rows excluded.
* ``list_thoughts`` - filtered + sorted + paginated list including pending rows.
* ``thought_stats`` - aggregates for the entire vault.
* ``fetch`` - lookup by id with the thought's links and backlinks; returns null thought
  (NOT an error) when absent.
* ``delete_thought`` - delete by id; ``confirm`` is mandatory and the first
  (``confirm=False``) call returns a preview without mutating the vault.
* ``supersede_thought`` - replace a thought whose fact changed; the original is archived,
  not deleted.
* ``link_thoughts`` - add or remove a typed link (``relates_to``, ``resolves``,
  ``derived_from``) from one thought to another in the same vault.
* ``get_context`` - the compact session brief; block thoughts never, sensitive only on request.

Every handler that returns thought text takes ``withhold_bodies_for``, the tiers the
per-user ``mcp.withhold_bodies_for`` lists (``[block]`` by default; empty withholds
nothing). Tiers stack, so a listed tier also withholds every stricter one; see
:func:`engram.models.thought.withheld_tiers` and :func:`~engram.models.thought.withhold_bodies`.

No handler calls a model.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict
from uuid import UUID

from engram.config.models import BriefConfig, CaptureConfig
from engram.consolidate.passes import most_restrictive_portability
from engram.context import brief_payload, build_brief
from engram.embedding.protocol import EmbeddingProvider
from engram.errors import EmbeddingError, SupersedeIncompleteError, ThoughtNotFoundError, VaultError
from engram.harvest.report import count_pending_proposals
from engram.mcp.budget import apply_char_budget
from engram.models.entities import MAX_ENTITIES, merge_entities
from engram.models.frontmatter import Portability, ThoughtLink, default_portability_for_prefix
from engram.models.mcp import (
    CaptureInput,
    CaptureInputMetadata,
    CaptureOutput,
    ContextInput,
    ContextOutput,
    DeleteInput,
    DeleteOutput,
    FetchInput,
    FetchOutput,
    Filter,
    LinkInput,
    LinkOutput,
    ListInput,
    ListOutput,
    ResolveCandidate,
    SearchInput,
    SearchMode,
    SearchOutput,
    SimilarThought,
    StatsOutput,
    SupersedeInput,
    SupersedeOutput,
    ThoughtLinkRef,
    VerifyInput,
    VerifyOutput,
)
from engram.models.provenance import (
    RecordedSource,
    check_status_prefix,
    freshness,
    provenance_frontmatter,
)
from engram.models.thought import (
    Thought,
    ThoughtT,
    is_withheld,
    withheld_ids,
    withheld_tiers,
    withhold_bodies,
)
from engram.storage.facade import VaultStorage, has_prefix_marker, parse_prefix_from_content
from engram.storage.fusion import resolve_expand_links, resolve_search_request
from engram.storage.markdown import read_thought
from engram.utils.fingerprint import compute_fingerprint


def _recorded_sources(metadata: CaptureInputMetadata | None, now: datetime) -> list[RecordedSource]:
    """The request's sources as frontmatter records them, ``checked_at`` defaulting to now."""
    if metadata is None or not metadata.sources:
        return []
    return [source.recorded(now) for source in metadata.sources]


def _provenance_extras(metadata: CaptureInputMetadata | None, prefix: str) -> dict[str, object]:
    """The provenance frontmatter a capture or supersede request asks for.

    Raises ``ValueError`` for ``status`` on a thought that is not a Decision.
    """
    if metadata is None:
        return {}
    check_status_prefix(metadata.status, prefix)
    return provenance_frontmatter(
        sources=_recorded_sources(metadata, datetime.now(UTC)),
        recheck_after=metadata.recheck_after,
        recheck_when=metadata.recheck_when,
        status=metadata.status,
    )


class ResolvedCaptureMetadata(TypedDict):
    """Resolved prefix + portability + source for a capture probe."""

    prefix: str
    portability: Portability
    source: str


_log = logging.getLogger("engram.mcp.tools")


def _relative_file_path(storage: VaultStorage, absolute: object) -> str:
    """Return a vault-relative string path for ``absolute`` (a Path or str)."""
    from pathlib import Path

    p = Path(str(absolute))
    try:
        return str(p.relative_to(storage.thoughts_dir))
    except ValueError:
        return str(p)


def resolve_capture_metadata(
    payload: CaptureInput,
    *,
    default_user: str,
) -> ResolvedCaptureMetadata:
    """Resolve prefix + portability + source for a capture without writing.

    Used by the routing dispatcher (which needs a transient
    :class:`engram.models.thought.Thought` probe to consult portability +
    first-prefix BEFORE the actual write happens). Mirrors the resolution
    logic baked into :meth:`engram.storage.facade.VaultStorage.capture`.
    """
    from engram.models.frontmatter import default_portability_for_prefix
    from engram.storage.facade import parse_prefix_from_content

    metadata = payload.metadata
    explicit_prefix = metadata.prefix if metadata else None
    resolved_prefix = (
        explicit_prefix
        if explicit_prefix is not None
        else parse_prefix_from_content(payload.content)
    )
    explicit_portability = metadata.portability if metadata else None
    resolved_portability: Portability = (
        explicit_portability
        if explicit_portability is not None
        else default_portability_for_prefix(resolved_prefix)  # type: ignore[assignment]
    )
    resolved_source = metadata.source if metadata and metadata.source else default_user
    return ResolvedCaptureMetadata(
        prefix=resolved_prefix,
        portability=resolved_portability,
        source=resolved_source,
    )


#: A file name inside a message, any temporary-file suffix after its ``.md`` included
#: (``<name>.md.<random>.tmp``); punctuation after the name is left in place.
_FILE_NAME = re.compile(r"[^\s'\"/;,()]+\.md[\w.-]*")


def _without_file_names(message: str) -> str:
    """``message`` with each file name in it dropped and the directory before it kept."""

    def cut(match: re.Match[str]) -> str:
        after_directory = match.start() > 0 and message[match.start() - 1] == "/"
        return "" if after_directory else "a thought file"

    return _FILE_NAME.sub(cut, message)


def refusal_message(message: str, thought_id: UUID, withhold_bodies_for: Collection[str]) -> str:
    """``message`` as a client sees it: unchanged, or by id and directory while withholding.

    A thought's file name carries a slug of its first 30 characters, so while any tier is
    withheld a refusal names no file: each file name is cut to its directory, and the
    thought's id leads the message when a file name was cut and the message does not name
    the id already. With nothing withheld, or no file name in the message, the message is
    returned as it is.
    """
    if not withheld_tiers(withhold_bodies_for):
        return message
    worded = _without_file_names(message)
    if worded == message or str(thought_id) in worded:
        return worded
    return f"thought {thought_id}: {worded}"


def _file_failure(error: OSError, *, action: str, thought_id: UUID) -> VaultError:
    """The error a failed file operation is raised as while withholding: by id and directory."""
    return VaultError(f"could not {action} thought {thought_id}: {_without_file_names(str(error))}")


#: Characters of a neighbouring thought shown in ``SimilarThought.preview``.
_SIMILAR_PREVIEW_CHARS = 120


def _file_metadata(thought: Thought) -> tuple[str, list[str]]:
    """The tier and tags the thought's markdown carries, which may be ahead of the index.

    A file edited by hand is not reindexed until the next ``engram reindex``; falls back
    to the indexed values when the frontmatter cannot be read.
    """
    read_result = read_thought(thought.file_path)
    file_thought = read_result[0] if read_result is not None else None
    if file_thought is None:
        return thought.portability, list(thought.tags)
    return file_thought.portability, list(file_thought.tags)


def _capture_duplicate(
    storage: VaultStorage,
    payload: CaptureInput,
    *,
    default_user: str,
    links: list[ThoughtLink],
) -> CaptureOutput | None:
    """Fold a capture into the stored thought with the same content; None when there is none.

    The stored thought gains the request's tags and, if the request resolves to a
    stricter portability tier, that tier (never a looser one), in a single metadata
    write. The stored thought has two copies, its markdown and its index row, which differ
    until the next reindex after a hand edit or a pulled change; the tier written is the
    strictest of the two and the request's, and the tags are the union of all three. The
    write happens when that result differs from either copy, so a file looser than its
    index is tightened too (the next reindex would otherwise loosen the index to match
    it), and a hand edit that is not indexed yet is not undone. A duplicate whose copies
    already agree with the result writes nothing. ``portability_tightened`` is set when
    either copy's tier became stricter.

    It also gains the request's ``links`` in one rewrite of its file (one already there is
    left as it is), and its provenance: the request's ``sources`` are merged into the ones
    recorded and its ``recheck_after``, ``recheck_when`` and ``status`` replace theirs. A
    link from the stored thought to itself, and ``status`` on a stored thought that is not
    a Decision, are refused with ``ValueError`` before anything is written.

    The request's ``entities`` are added to the ones it records, each entity once; a result
    over :data:`~engram.models.entities.MAX_ENTITIES` is refused the same way.
    """
    existing = storage.find_by_fingerprint(compute_fingerprint(payload.content))
    if existing is None:
        return None
    storage.check_link_targets(links, from_id=existing.id)
    if payload.metadata is not None:
        check_status_prefix(payload.metadata.status, existing.prefix)
    requested_entities = list(payload.metadata.entities or []) if payload.metadata else []
    if requested_entities:
        merged = merge_entities(storage.entities_of(existing.id), requested_entities)
        if len(merged) > MAX_ENTITIES:
            msg = (
                f"thought {existing.id} would name {len(merged)} entities; "
                f"a thought names at most {MAX_ENTITIES}"
            )
            raise ValueError(msg)
    requested = resolve_capture_metadata(payload, default_user=default_user)
    file_portability, file_tags = _file_metadata(existing)
    portability = most_restrictive_portability(
        [existing.portability, file_portability, requested["portability"]]
    )
    # The strictest tier differs from a copy only where that copy is looser.
    tightened = portability != existing.portability or portability != file_portability
    requested_tags = payload.metadata.tags if payload.metadata and payload.metadata.tags else []
    tags = sorted({*existing.tags, *file_tags, *requested_tags})
    tags_changed = set(tags) != set(existing.tags) or set(tags) != set(file_tags)
    if tightened or tags_changed:
        updated = storage.update_metadata(
            existing.id,
            portability=portability if tightened else None,
            tags=tags if tags_changed else None,
            updated_at=datetime.now(UTC),
        )
        if not updated:
            return None
    if links:
        storage.add_links(existing.id, links)
    if requested_entities:
        storage.add_entities(existing.id, requested_entities)
    metadata = payload.metadata
    if metadata is not None and (
        metadata.sources or metadata.recheck_after or metadata.recheck_when or metadata.status
    ):
        storage.record_provenance(
            existing.id,
            sources=_recorded_sources(metadata, datetime.now(UTC)),
            recheck_after=metadata.recheck_after,
            recheck_when=metadata.recheck_when,
            status=metadata.status,
        )
    return CaptureOutput(
        id=existing.id,
        file_path=_relative_file_path(storage, existing.file_path),
        fingerprint=existing.fingerprint,
        portability=portability,
        source=existing.source,
        prefix=existing.prefix,
        deduplicated=True,
        portability_tightened=tightened,
    )


def _preview(thought: Thought, withhold_bodies_for: Collection[str]) -> str | None:
    """The start of a thought's text for a ``similar`` hint; ``None`` for ``block`` and withheld."""
    if thought.portability == "block" or is_withheld(thought.portability, withhold_bodies_for):
        return None
    return thought.content[:_SIMILAR_PREVIEW_CHARS]


def _similar_thoughts(
    storage: VaultStorage,
    embedding: Sequence[float],
    config: CaptureConfig,
    withhold_bodies_for: Collection[str],
) -> list[SimilarThought]:
    """The stored thoughts closest in meaning to ``embedding``, best match first.

    Called before the new thought is written, so it cannot list itself. A thought
    still waiting for its embedding is not searchable and is not listed. A ``block``
    thought, and one of a tier ``withhold_bodies_for`` withholds, is listed without its text.
    """
    if config.similar_max == 0:
        return []
    try:
        neighbours, _total = storage.search(
            query_embedding=embedding, k=config.similar_max + 1, mode="semantic"
        )
    except Exception as exc:  # the hints are advice; nothing they raise may fail the write
        # Only the type is logged: the message can quote a thought's text.
        _log.warning(
            "capture_thought: similar-thought probe failed; reporting none. error=%s",
            type(exc).__name__,
        )
        return []
    close = [found for found in neighbours if found.similarity >= config.similar_threshold]
    return [
        SimilarThought(
            id=found.id,
            similarity=found.similarity,
            prefix=found.prefix,
            preview=_preview(found, withhold_bodies_for),
        )
        for found in close[: config.similar_max]
    ]


def _resolve_candidates(
    storage: VaultStorage,
    embedding: Sequence[float] | None,
    prefixes: Sequence[str],
    config: CaptureConfig,
    withhold_bodies_for: Collection[str],
) -> list[ResolveCandidate]:
    """The open loops of ``prefixes`` in ``storage`` that nothing resolves yet.

    Closest in meaning to ``embedding`` first, with no threshold; newest first when there
    is no embedding. Called before the new thought is written, so it cannot list itself.
    A ``block`` loop, and one of a tier ``withhold_bodies_for`` withholds, is listed
    without its text.
    """
    filter_ = Filter(prefix=list(prefixes), unresolved=True)
    limit = config.resolve_candidates_max
    try:
        if embedding is not None:
            found, _total = storage.search(
                query_embedding=embedding, k=limit, filter_=filter_, mode="semantic"
            )
            loops: list[Thought] = list(found)
        else:
            loops, _total = storage.list_thoughts(
                filter_=filter_, limit=limit, sort="updated_at_desc"
            )
    except Exception as exc:  # the candidates are advice; nothing they raise may fail the write
        # Only the type is logged: the message can quote a thought's text.
        _log.warning(
            "capture_thought: resolve-candidate probe failed; reporting none. error=%s",
            type(exc).__name__,
        )
        return []
    return [
        ResolveCandidate(
            id=loop.id, prefix=loop.prefix, preview=_preview(loop, withhold_bodies_for)
        )
        for loop in loops[:limit]
    ]


async def capture_thought_handler(
    storage: VaultStorage,
    embedder: EmbeddingProvider,
    *,
    payload: CaptureInput,
    default_user: str = "engram-user",
    captured_by: str | None = None,
    capture_config: CaptureConfig | None = None,
    target_role: str = "primary",
    withhold_bodies_for: Collection[str] = (),
    open_loop_prefixes: Sequence[str] = (),
) -> CaptureOutput:
    """Handle the ``capture_thought`` MCP tool.

    Content the vault already holds is not written twice: the stored thought is
    returned with ``deduplicated=True`` (see :func:`_capture_duplicate`), unless
    ``capture_config.dedup_exact`` is off or ``target_role`` is not ``primary``
    (team captures keep per-member attribution). Deduplication is a convenience,
    not a uniqueness constraint: the lookup and the write are not atomic, so two
    concurrent captures of the same content can both be stored.

    A new thought is probed against the vault before it is written, and the
    thoughts at or above ``capture_config.similar_threshold`` come back as
    ``similar``, without a preview for a tier ``withhold_bodies_for`` withholds.
    ``capture_config=None`` means the defaults.

    A new ``[Resolution]`` thought with no ``resolves`` link also lists, as
    ``resolve_candidates``, up to ``capture_config.resolve_candidates_max`` thoughts of
    ``open_loop_prefixes`` and ``Friction`` in ``storage`` that nothing resolves yet. Empty
    ``open_loop_prefixes`` (the default) lists none.

    Embedding failure is non-fatal: if the embedder raises, the thought is
    still captured with ``embedding_status='pending'`` and the next
    ``engram doctor --repair`` regenerates the vector. No ``similar`` hints are
    reported then.

    SQLite index failure is also non-fatal (markdown remains the source of
    truth) but is surfaced to the MCP client via ``index_state='failed'`` in
    the response so the AI assistant can warn the operator that the thought
    won't appear in search results until ``engram reindex`` runs.

    ``metadata.sources``, ``recheck_after``, ``recheck_when`` and ``status`` are written to
    the frontmatter; a source's ``checked_at`` defaults to now. ``status`` on a thought that
    is not a Decision raises ``ValueError`` before anything is written.

    When the target is a team-write vault, ``captured_by`` carries the
    operator's GPG primary fingerprint (40 hex; canonical upper-case)
    set by the team-vault capture gate before this handler runs.

    ``metadata.links`` must point at thoughts ``storage`` holds: an unknown target (a
    thought of another vault included) raises ``ThoughtNotFoundError`` before anything is
    written, and the tool reports it as an error. The targets are checked before the
    embedding and again right before the write, so a target superseded or deleted while
    the embedding is computed is refused too.
    """
    config = capture_config or CaptureConfig()
    metadata = payload.metadata
    links = list(metadata.links) if metadata is not None and metadata.links else []
    storage.check_link_targets(links)
    if config.dedup_exact and target_role == "primary":
        duplicate = _capture_duplicate(storage, payload, default_user=default_user, links=links)
        if duplicate is not None:
            return duplicate

    resolved_prefix = resolve_capture_metadata(payload, default_user=default_user)["prefix"]
    provenance = _provenance_extras(metadata, resolved_prefix)

    embedding = None
    try:
        embedding = await embedder.aembed(payload.content)
    except (EmbeddingError, Exception) as exc:
        _log.warning("capture_thought: embedding failed; capturing as pending. error=%s", exc)

    index_failed = False

    def _on_index_failure(_thought: object, _exc: object) -> None:
        nonlocal index_failed
        index_failed = True

    similar = (
        _similar_thoughts(storage, embedding, config, withhold_bodies_for)
        if embedding is not None
        else []
    )
    wants_candidates = (
        resolved_prefix.casefold() == "resolution"
        and not any(link.type == "resolves" for link in links)
        and bool(open_loop_prefixes)
        and config.resolve_candidates_max > 0
    )
    resolve_candidates = (
        _resolve_candidates(
            storage,
            embedding,
            list(dict.fromkeys([*open_loop_prefixes, "Friction"])),
            config,
            withhold_bodies_for,
        )
        if wants_candidates
        else []
    )

    # Again, with no await before the write: a supersede or delete that ran while the
    # embedding was awaited may have taken a target out of the vault.
    storage.check_link_targets(links)
    thought = storage.capture(
        extra_frontmatter=provenance or None,
        content=payload.content,
        prefix=metadata.prefix if metadata else None,
        portability=metadata.portability if metadata else None,
        source=(metadata.source if metadata and metadata.source else default_user),
        tags=metadata.tags if metadata else None,
        embedding=embedding,
        captured_by=captured_by,
        on_index_failure=_on_index_failure,
        links=links,
        entities=metadata.entities if metadata else None,
    )
    return CaptureOutput(
        id=thought.id,
        file_path=_relative_file_path(storage, thought.file_path),
        fingerprint=thought.fingerprint,
        index_state="failed" if index_failed else "ok",
        portability=thought.portability,
        source=thought.source,
        prefix=thought.prefix,
        similar=similar,
        resolve_candidates=resolve_candidates,
    )


def tolerate_embedding_failure(mode: SearchMode, error: EmbeddingError) -> None:
    """Let a ``keyword`` search go on without a query embedding; re-raise ``error`` otherwise.

    Keyword search ranks by exact words and needs the query vector only to report each
    result's cosine similarity, so an embedder that fails should not fail it too: the
    search runs with ``similarity`` 0.0 and a warning is logged. Every other mode ranks
    by the vector and keeps failing loudly. ``auto`` never resolves to ``keyword``, so
    only an explicit ``keyword`` request is let through.
    """
    if mode != "keyword":
        raise error
    _log.warning(
        "keyword search runs without similarity: the query could not be embedded: %s", error
    )


def fit_and_withhold(
    rows: Sequence[ThoughtT],
    *,
    max_chars: int | None,
    max_chars_per_result: int | None,
    withhold_bodies_for: Collection[str],
) -> tuple[list[ThoughtT], list[str], list[str]]:
    """Fit a ranked page to its character budget, then withhold the text of withheld tiers.

    The budget runs first, on the real bodies (:func:`apply_char_budget`); each kept row of a
    tier ``withhold_bodies_for`` withholds is then replaced by a copy without its text
    (:func:`withhold_bodies`). A marker is longer than a body of under about 30 characters,
    so when the markers carry the page past ``max_chars`` the budget runs once more over the
    withheld page: rows at its end are shortened or left out until the page fits. A marker
    is never cut, being shorter than the smallest part a row is shortened to.

    Returns the rows, the ids shortened or left out (rank order) and the ids withheld
    (result order). With no tiers to withhold this is :func:`apply_char_budget` alone.
    """
    kept, truncated = apply_char_budget(
        rows, max_chars=max_chars, max_chars_per_result=max_chars_per_result
    )
    shown = withhold_bodies(kept, withhold_bodies_for)
    if max_chars is not None and sum(len(row.content) for row in shown) > max_chars:
        shown, refitted = apply_char_budget(shown, max_chars=max_chars, max_chars_per_result=None)
        cut = {*truncated, *refitted}
        truncated = [str(row.id) for row in rows if str(row.id) in cut]
    return shown, truncated, withheld_ids(shown, withhold_bodies_for)


async def search_thoughts_handler(
    storage: VaultStorage,
    embedder: EmbeddingProvider,
    *,
    payload: SearchInput,
    withhold_bodies_for: Collection[str] = (),
) -> SearchOutput:
    """Handle the ``search_thoughts`` MCP tool.

    ``embedding_status='pending'`` rows are excluded from results.
    ``auto`` is resolved here (see :func:`~engram.storage.fusion.resolve_search_request`)
    so the response can name the mode that ran as ``search_mode``. Returns the
    top-k in that mode plus a true ``total_found`` (see :meth:`VaultStorage.search`).
    The query is embedded in every mode, keyword included, so every result's
    ``similarity`` is its real cosine similarity to the query; a ``keyword`` search whose
    embedding fails runs without it and reports ``similarity`` 0.0
    (:func:`tolerate_embedding_failure`). A character budget
    (``max_chars``, ``max_chars_per_result``) shortens or drops bodies after ranking and
    leaves ``total_found`` as the true match count. ``expand_links`` applies, like
    ``recency_half_life_days``, only when the search runs ``hybrid``. Results of a tier
    ``withhold_bodies_for`` withholds come back without their text (:func:`fit_and_withhold`).
    """
    run_mode, recency_half_life_days = resolve_search_request(
        payload.mode, payload.query, payload.recency_half_life_days
    )
    expand_links = resolve_expand_links(payload.mode, run_mode, payload.expand_links)
    query_vector: list[float] | None
    try:
        query_vector = await embedder.aembed(payload.query)
    except EmbeddingError as error:
        tolerate_embedding_failure(run_mode, error)
        query_vector = None
    results, total_found = storage.search(
        query_embedding=query_vector,
        k=payload.k,
        filter_=payload.filter,
        query_text=payload.query,
        mode=run_mode,
        recency_half_life_days=recency_half_life_days,
        expand_links=expand_links,
    )
    kept, truncated_ids, withheld = fit_and_withhold(
        results,
        max_chars=payload.max_chars,
        max_chars_per_result=payload.max_chars_per_result,
        withhold_bodies_for=withhold_bodies_for,
    )
    return SearchOutput(
        results=kept,
        total_found=total_found,
        search_mode=run_mode,
        truncated_ids=truncated_ids,
        omitted_for_budget=len(results) - len(kept),
        withheld_ids=withheld,
    )


async def list_thoughts_handler(
    storage: VaultStorage,
    *,
    payload: ListInput,
    withhold_bodies_for: Collection[str] = (),
) -> ListOutput:
    """Handle the ``list_thoughts`` MCP tool.

    A character budget shortens or drops bodies after paging and leaves ``total_count`` as
    the true match count. Rows of a tier ``withhold_bodies_for`` withholds come back without their
    text (:func:`fit_and_withhold`).
    """
    rows, total = storage.list_thoughts(
        filter_=payload.filter,
        limit=payload.limit,
        offset=payload.offset,
        sort=payload.sort,
    )
    kept, truncated_ids, withheld = fit_and_withhold(
        rows,
        max_chars=payload.max_chars,
        max_chars_per_result=payload.max_chars_per_result,
        withhold_bodies_for=withhold_bodies_for,
    )
    return ListOutput(
        results=kept,
        total_count=total,
        truncated_ids=truncated_ids,
        omitted_for_budget=len(rows) - len(kept),
        withheld_ids=withheld,
    )


async def thought_stats_handler(
    storage: VaultStorage, *, withhold_bodies_for: Collection[str] = ()
) -> StatsOutput:
    """Handle the ``thought_stats`` MCP tool.

    ``by_entity`` leaves out the thoughts whose text is withheld, since the names of what a
    thought is about say much of what it says.
    """
    return storage.stats(withhold=withheld_tiers(withhold_bodies_for))


async def fetch_handler(
    storage: VaultStorage,
    *,
    payload: FetchInput,
    withhold_bodies_for: Collection[str] = (),
) -> FetchOutput:
    """Handle the ``fetch`` MCP tool. Returns ``thought=None`` for unknown ids (NOT an error).

    A found thought comes with its ``links`` and ``backlinks`` from ``storage``'s index, and
    without its text when ``withhold_bodies_for`` withholds its tier.
    """
    thought_id: UUID = payload.id
    thought = storage.get_by_id(thought_id)
    if thought is None:
        return FetchOutput(thought=None)
    links, backlinks = storage.links_for(thought.id)
    (shown,) = withhold_bodies([thought], withhold_bodies_for)
    return FetchOutput(
        thought=shown,
        links=[_link_ref(other_id, link_type) for other_id, link_type in links],
        backlinks=[_link_ref(other_id, link_type) for other_id, link_type in backlinks],
        withheld_ids=withheld_ids([thought], withhold_bodies_for),
    )


def _link_ref(other_id: str, link_type: str) -> ThoughtLinkRef:
    return ThoughtLinkRef.model_validate({"id": other_id, "type": link_type})


#: Body preview length (characters) shown in ``delete_thought`` dry-run
#: responses. Long enough for the AI/user to identify the thought,
#: short enough to keep the wire payload bounded.
_DELETE_BODY_PREVIEW_CHARS = 200


async def delete_thought_handler(
    storage: VaultStorage,
    *,
    payload: DeleteInput,
    withhold_bodies_for: Collection[str] = (),
) -> DeleteOutput:
    """Handle the ``delete_thought`` MCP tool.

    Two-call contract:

    1. ``confirm=False`` returns a preview (metadata + first ~200 chars of
       body, none for a tier ``withhold_bodies_for`` withholds) and does NOT modify the vault.
    2. ``confirm=True`` deletes the thought (markdown + SQLite row +
       embedding) and enqueues a git commit via the sync coordinator.

    Unknown ids return ``deleted=False`` with a ``"Not found"`` message
    rather than raising, mirroring the ``fetch`` tool's friendly-failure
    semantics: the AI client should see "thought not found" as a domain
    response, not an exception. A file that cannot be removed raises the ``OSError``; while
    ``withhold_bodies_for`` withholds any tier it is raised as a ``VaultError`` that names
    the thought by id and directory (:func:`refusal_message`), not by file name.
    """
    thought_id: UUID = payload.id
    existing = storage.get_by_id(thought_id)
    if existing is None:
        return DeleteOutput(
            deleted=False,
            id=thought_id,
            message=f"Not found: no thought with id={thought_id}",
        )
    body_preview = (
        existing.content[:_DELETE_BODY_PREVIEW_CHARS]
        if existing.content and not is_withheld(existing.portability, withhold_bodies_for)
        else None
    )
    if not payload.confirm:
        return DeleteOutput(
            deleted=False,
            id=existing.id,
            prefix=existing.prefix,
            portability=existing.portability,
            created_at=existing.created_at,
            body_preview=body_preview,
            message=(
                "Dry run: thought not deleted. Call again with confirm=True to permanently delete."
            ),
        )
    try:
        deleted = storage.delete(existing.id, source="mcp")
    except OSError as exc:  # the call still fails; only its message changes while withholding
        if not withheld_tiers(withhold_bodies_for):
            raise
        raise _file_failure(exc, action="delete", thought_id=existing.id) from exc
    except ThoughtNotFoundError:
        # Race: thought disappeared between lookup and delete (another
        # client / CLI process deleted it). Report as not-found rather
        # than re-raising.
        return DeleteOutput(
            deleted=False,
            id=thought_id,
            message=(
                f"Not found: thought {thought_id} was already deleted between preview and confirm"
            ),
        )
    return DeleteOutput(
        deleted=True,
        id=deleted.id,
        prefix=deleted.prefix,
        portability=deleted.portability,
        created_at=deleted.created_at,
        message=f"Deleted thought {deleted.id} ({deleted.prefix}).",
    )


def _replacement_prefix(payload: SupersedeInput, *, inherited: str) -> str:
    """The replacement's prefix: ``metadata.prefix``, else its own marker, else the original's."""
    metadata = payload.metadata
    if metadata is not None and metadata.prefix is not None:
        return metadata.prefix
    if has_prefix_marker(payload.content):
        return parse_prefix_from_content(payload.content)
    return inherited


def _requested_portability(payload: SupersedeInput, *, prefix: str) -> Portability:
    """The tier the request resolves to: ``metadata.portability``, else the prefix's default.

    :meth:`VaultStorage.supersede` never writes a tier looser than the original's.
    """
    metadata = payload.metadata
    requested: Portability = (
        metadata.portability
        if metadata is not None and metadata.portability is not None
        else default_portability_for_prefix(prefix)  # type: ignore[assignment]
    )
    return requested


#: Closes every ``supersede_thought`` refusal that wrote nothing.
_NO_REPLACEMENT = "no replacement was written"


async def supersede_thought_handler(
    storage: VaultStorage,
    embedder: EmbeddingProvider,
    *,
    payload: SupersedeInput,
    default_user: str = "engram-user",
    withhold_bodies_for: Collection[str] = (),
) -> SupersedeOutput:
    """Handle the ``supersede_thought`` MCP tool.

    Writes ``payload.content`` as a new thought and archives the original under
    ``<vault>/archive/`` (see :meth:`VaultStorage.supersede`). The prefix is
    ``metadata.prefix``, else the content's own ``[Marker]``, else the original's. The
    tier is the one the request resolves to, held no looser than the original's by the
    storage layer. Tags are ``metadata.tags`` or the original's; the source is
    ``metadata.source`` or ``default_user``. The replacement keeps the original's links,
    adds ``metadata.links``, and takes over the links other thoughts recorded to the
    original; the message names any thought whose links could not be moved. Nothing is
    deduplicated: the replacement is always written. An embedding failure is not fatal;
    the replacement lands pending, as in ``capture_thought``.

    An unknown or already-archived id (one that was superseded is named with its replacement,
    see :meth:`VaultStorage.replacement_note`), a read-only vault, and any other vault error (an
    archive copy already present, an original with no readable frontmatter, content over
    the size limit, a replacement that could not be indexed and was rolled back) come back
    as ``superseded=False`` with the error's message and "no replacement was written",
    never as an exception. The one refusal that follows a write, an original that could
    not be archived after its replacement was written, sets ``new_id`` to the live
    replacement and says so in the message.

    No response carries the original's text. When ``withhold_bodies_for`` withholds the
    original's tier, ``archived_path`` and the message name the archive directory only, since
    the archived file's name carries a slug of the text. While it withholds any tier, every
    refusal names thoughts by id and directory (:func:`refusal_message`), and an ``OSError``
    from the files is raised as a ``VaultError`` worded the same way.
    """
    thought_id: UUID = payload.id
    existing = storage.get_by_id(thought_id)
    if existing is None:
        return SupersedeOutput(
            superseded=False,
            id=thought_id,
            message=(
                f"Not found: no thought with id={thought_id} in the primary vault"
                f"{storage.replacement_note(thought_id)}; {_NO_REPLACEMENT}"
            ),
        )
    metadata = payload.metadata
    prefix = _replacement_prefix(payload, inherited=existing.prefix)
    portability = _requested_portability(payload, prefix=prefix)
    try:
        provenance = _provenance_extras(metadata, prefix or existing.prefix)
    except ValueError as exc:
        return SupersedeOutput(
            superseded=False, id=thought_id, message=f"Refused: {exc}; {_NO_REPLACEMENT}"
        )

    embedding = None
    try:
        embedding = await embedder.aembed(payload.content)
    except Exception as exc:  # the replacement is still worth writing without a vector
        _log.warning(
            "supersede_thought: embedding failed; writing the replacement as pending. error=%s",
            type(exc).__name__,
        )

    unmoved: list[str] = []
    try:
        new, archived_path = storage.supersede(
            thought_id,
            new_content=payload.content,
            prefix=prefix,
            portability=portability,
            source=metadata.source if metadata and metadata.source else default_user,
            tags=metadata.tags if metadata else None,
            embedding=embedding,
            links=metadata.links if metadata else None,
            on_repoint_failure=unmoved.append,
            extra_frontmatter=provenance or None,
        )
    except SupersedeIncompleteError as exc:
        # The replacement is written; the message names it and says the original is not archived.
        return SupersedeOutput(
            superseded=False,
            id=thought_id,
            new_id=exc.replacement_id,
            message=refusal_message(str(exc), thought_id, withhold_bodies_for),
        )
    except ThoughtNotFoundError as exc:
        # Race or a stale row: the thought left the vault between the lookup and the write.
        return SupersedeOutput(
            superseded=False,
            id=thought_id,
            message=refusal_message(
                f"Not found: {exc}; {_NO_REPLACEMENT}", thought_id, withhold_bodies_for
            ),
        )
    except VaultError as exc:  # includes VaultReadOnlyError; the message names the cause
        return SupersedeOutput(
            superseded=False,
            id=thought_id,
            message=refusal_message(f"{exc}; {_NO_REPLACEMENT}", thought_id, withhold_bodies_for),
        )
    except OSError as exc:  # the call still fails; only its message changes while withholding
        if not withheld_tiers(withhold_bodies_for):
            raise
        raise _file_failure(exc, action="supersede", thought_id=thought_id) from exc

    if is_withheld(existing.portability, withhold_bodies_for):
        archived_path = archived_path.parent
    archived_relative = archived_path.relative_to(storage.vault_root).as_posix()
    return SupersedeOutput(
        superseded=True,
        id=thought_id,
        new_id=new.id,
        file_path=_relative_file_path(storage, new.file_path),
        archived_path=archived_relative,
        portability=new.portability,
        message=(
            f"Superseded thought {thought_id} with {new.id} ({new.prefix}); "
            f"the original is archived at {archived_relative}, not deleted."
            + _unmoved_links_note(unmoved, old_id=thought_id, new_id=new.id)
        ),
    )


def _unmoved_links_note(unmoved: list[str], *, old_id: UUID, new_id: UUID) -> str:
    """The part of a supersede message naming the thoughts whose links could not be moved."""
    if not unmoved:
        return ""
    return (
        f" The links of {', '.join(unmoved)} still point at {old_id}: their files could not "
        f"be rewritten; point them at {new_id} with link_thoughts."
    )


async def get_context_handler(
    storage: VaultStorage,
    embedder: EmbeddingProvider,
    *,
    payload: ContextInput,
    brief_config: BriefConfig | None = None,
    index_dir: Path | None = None,
    withhold_bodies_for: Collection[str] = (),
) -> ContextOutput:
    """Handle the ``get_context`` MCP tool: build the session brief for the vault.

    A ``query`` is embedded so the Relevant section ranks by meaning; if the embedder
    fails for any reason the brief is built in keyword mode and one warning is logged
    (it carries no query text). The clock is read here, never inside ``build_brief``.
    ``index_dir`` is the vault's index directory, whose harvest reports for this vault's
    name give the count of proposals waiting for review; None counts none. A thought of a
    tier ``withhold_bodies_for`` withholds is not eligible for the brief at all.
    """
    query = (payload.query or "").strip() or None
    query_embedding: list[float] | None = None
    if query is not None:
        try:
            query_embedding = await embedder.aembed(query)
        except Exception as error:  # any embedder failure degrades to keyword mode
            _log.warning(
                "get_context: the query could not be embedded; using keyword mode (%s)",
                type(error).__name__,
            )
    brief = build_brief(
        storage,
        config=brief_config if brief_config is not None else BriefConfig(),
        query=query,
        now=datetime.now(UTC),
        include_sensitive=payload.include_sensitive,
        withheld=withhold_bodies_for,
        query_embedding=query_embedding,
        max_chars=payload.max_chars,
        pending_proposals=(
            None
            if index_dir is None
            else count_pending_proposals(index_dir, vault_name=storage.vault_name)
        ),
    )
    return ContextOutput(**brief_payload(brief))


async def link_thoughts_handler(
    storage: VaultStorage, *, payload: LinkInput, withhold_bodies_for: Collection[str] = ()
) -> LinkOutput:
    """Handle the ``link_thoughts`` MCP tool: add or remove one typed link.

    The link is recorded in the ``from`` thought's frontmatter and the index (see
    :meth:`VaultStorage.add_link`). A link already present, and one to remove that is not
    there, return ``changed=False`` with a message saying nothing changed. Refusals come
    back the same way, never as an exception: an unknown id (a thought of another vault
    included) with a message starting "Not found", which names the replacement of an id that
    was superseded, a self-link with one starting "Refused",
    and a read-only vault or an unreadable ``from`` file with the error's message. While
    ``withhold_bodies_for`` withholds any tier those messages name thoughts by id and
    directory (:func:`refusal_message`), and an ``OSError`` from rewriting the file is raised
    as a ``VaultError`` worded the same way.
    """
    arrow = f"{payload.from_id} -> {payload.to_id} ({payload.link_type})"

    def reply(changed: bool, message: str) -> LinkOutput:
        return LinkOutput(
            changed=changed,
            from_id=payload.from_id,
            to_id=payload.to_id,
            link_type=payload.link_type,
            message=refusal_message(message, payload.from_id, withhold_bodies_for),
        )

    try:
        if payload.remove:
            changed = storage.remove_link(payload.from_id, payload.to_id, payload.link_type)
        else:
            changed = storage.add_link(payload.from_id, payload.to_id, payload.link_type)
    except ThoughtNotFoundError as exc:
        return reply(False, f"Not found: {exc}; nothing changed")
    except ValueError as exc:
        return reply(False, f"Refused: {exc}; nothing changed")
    except VaultError as exc:  # includes VaultReadOnlyError; the message names the cause
        return reply(False, f"{exc}; nothing changed")
    except OSError as exc:  # the call still fails; only its message changes while withholding
        if not withheld_tiers(withhold_bodies_for):
            raise
        raise _file_failure(exc, action="link", thought_id=payload.from_id) from exc
    if payload.remove:
        if changed:
            return reply(True, f"Removed link {arrow}.")
        return reply(False, f"No link {arrow} to remove; nothing changed.")
    if changed:
        return reply(True, f"Linked {arrow}.")
    return reply(False, f"Link {arrow} already present; nothing changed.")


async def verify_thought_handler(
    storage: VaultStorage, *, payload: VerifyInput, withhold_bodies_for: Collection[str] = ()
) -> VerifyOutput:
    """Handle the ``verify_thought`` MCP tool: record that a thought's evidence was checked.

    engram reads no source: the client checked the evidence and this records it (see
    :meth:`VaultStorage.verify`). Refusals come back with ``verified=False`` and a message,
    never as an exception: an unknown id ("Not found", naming the replacement of one that
    was superseded), a ref the thought does not record, ``status`` on a thought that is not
    a Decision, nothing to verify ("Refused"), and a read-only vault or an unreadable file.
    The response carries the thought's provenance, quotes included, unless
    ``withhold_bodies_for`` withholds its tier: a quote is text from the evidence.
    """
    now = datetime.now(UTC)

    def refused(message: str) -> VerifyOutput:
        return VerifyOutput(
            verified=False,
            id=payload.id,
            message=refusal_message(message, payload.id, withhold_bodies_for),
        )

    try:
        result = storage.verify(
            payload.id,
            refs=payload.refs or (),
            sources=[source.recorded(now) for source in payload.sources or []],
            recheck_after=payload.recheck_after,
            recheck_when=payload.recheck_when,
            status=payload.status,
            now=now,
        )
    except ThoughtNotFoundError as exc:
        return refused(f"Not found: {exc}; nothing changed")
    except ValueError as exc:
        return refused(f"Refused: {exc}; nothing changed")
    except VaultError as exc:  # includes VaultReadOnlyError; the message names the cause
        return refused(f"{exc}; nothing changed")
    except OSError as exc:  # the call still fails; only its message changes while withholding
        if not withheld_tiers(withhold_bodies_for):
            raise
        raise _file_failure(exc, action="verify", thought_id=payload.id) from exc
    provenance = result.provenance
    sources = list(provenance.sources)
    stored = storage.get_by_id(payload.id)
    if stored is not None and is_withheld(stored.portability, withhold_bodies_for):
        sources = [source.model_copy(update={"quote": None}) for source in sources]
    checked = ", ".join(result.checked) if result.checked else "no source"
    return VerifyOutput(
        verified=True,
        id=payload.id,
        message=f"Verified {payload.id}: checked {checked}.",
        checked=result.checked,
        sources=sources or None,
        recheck_after=provenance.recheck_after,
        recheck_when=provenance.recheck_when,
        status=provenance.status,
        freshness=freshness(provenance.sources, provenance.recheck_after, now.date()),
    )


__all__ = [
    "capture_thought_handler",
    "delete_thought_handler",
    "fetch_handler",
    "get_context_handler",
    "link_thoughts_handler",
    "list_thoughts_handler",
    "search_thoughts_handler",
    "supersede_thought_handler",
    "thought_stats_handler",
    "verify_thought_handler",
]
