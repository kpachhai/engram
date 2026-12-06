"""Storage facade: composes the markdown source of truth and the SQLite index.

:class:`VaultStorage` is the single entry-point for the MCP tool layer. It
implements the capture flow:

1. Markdown write must succeed first. If it fails, the capture errors and
   nothing else happens.
2. Embedding generation is failure-tolerant. The caller may pass an
   embedding (already computed) or omit it; if omitted, the SQLite row is
   inserted with ``embedding_status='pending'`` and the embedding row
   itself is not written. ``engram doctor --repair`` reconciles later.
3. SQLite row + embedding (if present) wrap in a single transaction so the
   index is never half-written.
4. Git commit/push is delegated to the sync coordinator; this facade leaves a
   stub hook (``_post_capture_sync``) that forwards to the coordinator when
   one is attached and is a no-op otherwise.

Content larger than 1 MB is rejected with a :class:`VaultError`; content
larger than 100 KB logs a WARNING but is still accepted (typical thoughts
are under 2 KB).
"""

from __future__ import annotations

import contextlib
import logging
import re
import sqlite3
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, NamedTuple, get_args
from uuid import UUID

from engram.errors import (
    SupersedeIncompleteError,
    ThoughtNotFoundError,
    VaultError,
    VaultReadOnlyError,
)
from engram.models import Thought, ThoughtWithSimilarity
from engram.models.entities import (
    ENTITIES_FIELD,
    MAX_ENTITIES,
    merge_entities,
    parse_entities,
    storable_entities,
)
from engram.models.frontmatter import (
    LinkType,
    Portability,
    RecordedLink,
    ThoughtLink,
    default_portability_for_prefix,
    link_key,
    strictest_portability,
    unique_links,
)
from engram.models.mcp import Filter, PortabilityCounts, SearchMode, SortOption, StatsOutput
from engram.models.provenance import (
    STATUS_PREFIX,
    Provenance,
    RecordedSource,
    check_status_prefix,
    merge_sources,
    provenance_frontmatter,
)
from engram.storage.archive import archive_thought_file, archived_successors
from engram.storage.fusion import (
    HYBRID_KEYWORD_WEIGHT,
    HYBRID_TOP_RANK_BONUS,
    FusedRow,
    apply_recency,
    merge_link_neighbours,
    resolve_expand_links,
    resolve_search_request,
    rrf_fuse,
)
from engram.storage.markdown import read_thought, read_thought_file, serialize_links, write_thought
from engram.storage.sqlite import DEFAULT_EMBEDDING_DIM, open_connection
from engram.storage.sqlite_queries import (
    ENGLISH_STOPWORDS,
    FtsSource,
)
from engram.storage.sqlite_queries import (
    cosine_similarity_for_ids as _q_cosine_similarity_for_ids,
)
from engram.storage.sqlite_queries import (
    delete_thought as _q_delete_thought,
)
from engram.storage.sqlite_queries import (
    entity_counts as _q_entity_counts,
)
from engram.storage.sqlite_queries import (
    entity_names_of as _q_entity_names_of,
)
from engram.storage.sqlite_queries import (
    get_stats as _q_get_stats,
)
from engram.storage.sqlite_queries import (
    get_thought_row as _q_get_thought_row,
)
from engram.storage.sqlite_queries import (
    get_thought_rows_by_fingerprint as _q_get_rows_by_fingerprint,
)
from engram.storage.sqlite_queries import (
    incoming_links as _q_incoming_links,
)
from engram.storage.sqlite_queries import (
    indexed_link_keys as _q_indexed_link_keys,
)
from engram.storage.sqlite_queries import (
    insert_thought as _q_insert_thought,
)
from engram.storage.sqlite_queries import (
    link_rows_by_source as _q_link_rows_by_source,
)
from engram.storage.sqlite_queries import (
    link_targets_without_thought as _q_link_targets_without_thought,
)
from engram.storage.sqlite_queries import (
    linked_neighbour_rows as _q_linked_neighbour_rows,
)
from engram.storage.sqlite_queries import (
    list_all_thought_rows as _q_list_all_thought_rows,
)
from engram.storage.sqlite_queries import (
    list_thoughts as _q_list_thoughts,
)
from engram.storage.sqlite_queries import (
    list_thoughts_with_status as _q_list_thoughts_with_status,
)
from engram.storage.sqlite_queries import (
    mark_embedding_status as _q_mark_embedding_status,
)
from engram.storage.sqlite_queries import (
    outgoing_links as _q_outgoing_links,
)
from engram.storage.sqlite_queries import (
    replace_links_for as _q_replace_links_for,
)
from engram.storage.sqlite_queries import (
    search_thoughts_by_keyword as _q_search_by_keyword,
)
from engram.storage.sqlite_queries import (
    search_thoughts_by_vector as _q_search,
)
from engram.storage.sqlite_queries import (
    set_entities_for as _q_set_entities_for,
)
from engram.storage.sqlite_queries import (
    update_thought_body as _q_update_body,
)
from engram.storage.sqlite_queries import (
    update_thought_metadata as _q_update_metadata,
)
from engram.storage.sqlite_queries import (
    upsert_embedding as _q_upsert_embedding,
)
from engram.utils.file_naming import derive_relative_path
from engram.utils.fingerprint import compute_fingerprint
from engram.utils.uuid7 import uuid7

_log = logging.getLogger("engram.storage.facade")

#: Soft warning threshold for capture content size (bytes).
_CAPTURE_WARN_BYTES = 100 * 1024
#: Hard reject threshold for capture content size (bytes).
_CAPTURE_REJECT_BYTES = 1 * 1024 * 1024
#: The largest body :meth:`VaultStorage.capture` takes, in UTF-8 bytes.
CAPTURE_LIMIT_BYTES = _CAPTURE_REJECT_BYTES
_PREFIX_RE = re.compile(r"^\s*\[([^\[\]]+)\]")
_DEFAULT_PREFIX_FALLBACK = "Note"

#: Hybrid search asks each leg for ``max(_HYBRID_DEPTH_FACTOR * k, _HYBRID_MIN_DEPTH)``
#: candidates, so a thought one leg ranks just below ``k`` can still be lifted by the other.
_HYBRID_DEPTH_FACTOR = 3
_HYBRID_MIN_DEPTH = 30
#: Names of the two rankings hybrid search fuses, as reported in ``matched_by``.
_SEMANTIC_LEG = "semantic"
_KEYWORD_LEG = "keyword"


def parse_prefix_from_content(content: str) -> str:
    """Return the first ``[Word]`` from ``content`` or :data:`_DEFAULT_PREFIX_FALLBACK`.

    Multi-word prefixes (``[Action Item]``, ``[Session Summary]``) are returned
    intact. The bracketed value is whitespace-trimmed but not otherwise normalized;
    callers (the storage facade) apply BYOC default-portability rules separately.
    """
    match = _PREFIX_RE.match(content)
    if match is None:
        return _DEFAULT_PREFIX_FALLBACK
    inner = match.group(1).strip()
    if not inner:
        return _DEFAULT_PREFIX_FALLBACK
    return inner


def has_prefix_marker(content: str) -> bool:
    """True when ``content`` opens with a ``[Word]`` marker that names its own prefix.

    :func:`parse_prefix_from_content` returns :data:`_DEFAULT_PREFIX_FALLBACK` both for
    content with no marker and for content marked ``[Note]``; this tells the two apart.
    """
    match = _PREFIX_RE.match(content)
    return match is not None and bool(match.group(1).strip())


def row_to_thought(row: dict[str, Any], thoughts_dir: Path) -> Thought:
    """Build the :class:`Thought` an index row describes, its body read from its markdown file.

    ``row["file_path"]`` is relative to ``thoughts_dir``. A file that is missing or does not
    parse gives an empty body. It reads only the file: the read-only reader behind
    ``engram brief`` uses it on the same rows the facade lists.
    """
    rel_path = Path(row["file_path"])
    abs_path = (thoughts_dir / rel_path).resolve()
    body = ""
    provenance: dict[str, Any] = {}
    if abs_path.exists():
        read_result = read_thought(abs_path)
        if read_result is not None:
            read_thought_obj, _ = read_result
            if read_thought_obj is not None:
                body = read_thought_obj.content
                provenance = read_thought_obj.model_dump(include=_PROVENANCE_VIEW_FIELDS)
    return Thought.model_validate(
        {
            "id": UUID(row["id"]) if isinstance(row["id"], str) else row["id"],
            "schema_version": row["schema_version"],
            "prefix": row["prefix"],
            "portability": row["portability"],
            "source": row["source"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "fingerprint": row["fingerprint"],
            "tags": row["tags"],
            "vault": row["vault_name"],
            "legacy_id": row["legacy_id"],
            "captured_by": row.get("captured_by"),
            "content": body,
            "file_path": abs_path,
            **provenance,
        }
    )


#: The :class:`Thought` fields read from the frontmatter, not from the index: its
#: provenance and the entities it names.
_PROVENANCE_VIEW_FIELDS: set[str] = {
    "sources",
    "recheck_after",
    "recheck_when",
    "status",
    "freshness",
    "entities",
}


class VerifyResult(NamedTuple):
    """What :meth:`VaultStorage.verify` recorded: the refs checked and the provenance after."""

    thought_id: UUID
    checked: list[str]
    provenance: Provenance


class LinkRepoint(NamedTuple):
    """What :meth:`VaultStorage.repoint_links` did: files it rewrote, sources it could not."""

    rewritten: list[Path]
    skipped: list[str]


class LinkIndexCheck(NamedTuple):
    """How the link index compares with the markdown (:meth:`VaultStorage.link_index_check`).

    ``recording`` counts the thoughts whose markdown records a link of a known type;
    ``out_of_step`` lists the thoughts whose rows differ from their markdown, and the
    sources of rows whose thought is gone.
    """

    recording: int
    out_of_step: list[str]


def _body_of(source: FtsSource | None) -> str | None:
    """The body a lock-free walk read, or None when the file could not be used."""
    return None if source is None else source.body


def _new_uuid7() -> UUID:
    """Mint a fresh UUID-v7 (timestamp prefix + random tail)."""
    return uuid7()


class VaultStorage:
    """Single entry-point for vault read/write operations.

    Wraps a SQLite connection (with sqlite-vec loaded) and the markdown SoT
    layer. Caller is responsible for closing via :meth:`close` (or using as
    a context manager).
    """

    def __init__(
        self,
        *,
        thoughts_dir: Path,
        index_db_path: Path,
        embedding_dim: int = DEFAULT_EMBEDDING_DIM,
        embedding_model_name: str | None = None,
        vault_name: str = "default",
        read_only_role: bool = False,
        vault_root: Path | None = None,
    ) -> None:
        """Open the SQLite + sqlite-vec connection and ensure the thoughts dir exists.

        ``vault_root`` is the vault directory, which holds ``archive/`` and the git
        repository; callers that load a vault config pass its ``vault_path``, since a
        configured ``thoughts_dir`` may sit deeper than directly under it. Left out, it
        is the parent of ``thoughts_dir``.

        ``read_only_role`` is the hard-refusal guard for read-only vaults:
        when True, every public write entry-point (``capture``,
        ``update_metadata``, ``update_body``, ``delete``,
        ``repair_pending_embeddings``) raises
        :class:`engram.errors.VaultReadOnlyError` rather than mutating the
        vault. The attribute is normally set by
        :class:`engram.multivault.registry.VaultRegistry` at mount time
        based on the ``role:`` field; tests may pass it directly.

        An index built with another schema version is refused; see
        :func:`~engram.storage.sqlite.open_connection`.
        """
        self.thoughts_dir = Path(thoughts_dir).resolve()
        self.vault_root = (
            Path(vault_root).resolve() if vault_root is not None else self.thoughts_dir.parent
        )
        self.index_db_path = Path(index_db_path)
        self.vault_name = vault_name
        self.embedding_dim = embedding_dim
        self.read_only_role = read_only_role
        self.thoughts_dir.mkdir(parents=True, exist_ok=True)
        self.conn: sqlite3.Connection = open_connection(
            self.index_db_path,
            embedding_dim=embedding_dim,
            embedding_model_name=embedding_model_name,
        )
        # ``engram serve`` injects the SyncCoordinator via
        # :meth:`set_sync_coordinator` so unit tests stay hermetic. When
        # this attribute is None, ``_post_capture_sync`` is a no-op.
        self._sync_coordinator: object | None = None
        # Branch-drift monitor: snapshot the current branch HEAD at mount
        # time so a side-channel ``git checkout`` between mount and read
        # surfaces as a doctor row rather than silently shifting the
        # vault's view of disk. Best-effort; non-git-repo dirs return None.
        self._mounted_branch_at_init: str | None = self._read_current_branch()

    @property
    def archive_dir(self) -> Path:
        """Where superseded and consolidated originals go: ``<vault root>/archive``."""
        return self.vault_root / "archive"

    def _refuse_if_read_only(self, action: str) -> None:
        """Hard-refusal gate for read-only-role vaults."""
        if self.read_only_role:
            msg = (
                f"vault {self.vault_name!r} is mounted with role=read-only; "
                f"refusing {action} (read-only vaults expose read-path only)"
            )
            raise VaultReadOnlyError(msg)

    def set_read_only_role(self, *, read_only: bool) -> None:
        """Update the read-only flag after construction.

        Mostly used by :class:`VaultRegistry.mount` so a single ``VaultStorage``
        can be re-roled across mount/unmount cycles in long-running tests.
        """
        self.read_only_role = read_only

    def _read_current_branch(self) -> str | None:
        """Read the current branch HEAD via ``git symbolic-ref``.

        Returns ``None`` if the thoughts dir is not under a git repo or
        if the branch cannot be resolved (e.g. detached HEAD, missing git
        binary). The storage layer cannot prevent a side-channel
        ``git checkout``; this method is the read-path snapshot used by
        the branch-drift doctor probe.
        """
        try:
            import subprocess

            result = subprocess.run(  # noqa: S603
                ["git", "-C", str(self.thoughts_dir), "symbolic-ref", "--short", "HEAD"],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
                timeout=2.0,
            )
            if result.returncode != 0:
                return None
            branch = result.stdout.strip()
            return branch or None
        except (OSError, ValueError, subprocess.TimeoutExpired):
            # TimeoutExpired derives from SubprocessError, not OSError, so the
            # 2.0s cap set above would otherwise raise straight out of
            # VaultStorage.__init__ rather than honouring the documented
            # "returns None when the branch cannot be resolved" contract.
            return None

    def current_branch_drifted(self) -> tuple[bool, str | None, str | None]:
        """Check whether the branch HEAD has changed since mount time.

        Returns ``(drifted, mounted_at, current)`` so the doctor probe
        can surface both values for the operator. ``drifted`` is False
        when the storage was not mounted under a git repo (no comparison
        is possible).
        """
        if self._mounted_branch_at_init is None:
            return False, None, None
        current = self._read_current_branch()
        if current is None:
            return False, self._mounted_branch_at_init, None
        return current != self._mounted_branch_at_init, self._mounted_branch_at_init, current

    def __enter__(self) -> VaultStorage:
        """Return self; storage opened in __init__."""
        return self

    def __exit__(self, *exc_info: object) -> None:
        """Close the SQLite connection on context exit."""
        del exc_info
        self.close()

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        # Flush all WAL frames to the main database file before closing so
        # the next session doesn't open a stale WAL that can cause
        # disk I/O errors (SQLITE_IOERR) in WAL-mode shared memory.
        with contextlib.suppress(sqlite3.Error):
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        try:
            self.conn.close()
        except sqlite3.Error:
            _log.exception("error closing SQLite connection at %s", self.index_db_path)

    # === capture ===

    def capture(
        self,
        *,
        content: str,
        prefix: str | None = None,
        portability: Portability | None = None,
        source: str = "engram-user",
        tags: Sequence[str] | None = None,
        vault: str | None = None,
        embedding: Sequence[float] | None = None,
        legacy_id: str | None = None,
        thought_id: UUID | None = None,
        created_at: datetime | None = None,
        captured_by: str | None = None,
        on_index_failure: Callable[[Thought, sqlite3.Error], None] | None = None,
        extra_frontmatter: dict[str, Any] | None = None,
        links: Sequence[RecordedLink] | None = None,
        entities: Sequence[str] | None = None,
    ) -> Thought:
        """Capture a thought: write markdown SoT, then insert SQLite row.

        The markdown write must succeed first. If embedding is provided,
        it lands in the same SQLite transaction as the row. If omitted, the row
        is marked ``embedding_status='pending'`` for later repair.

        ``extra_frontmatter`` emits additional frontmatter fields on the
        markdown file (e.g. ``consolidated_from`` provenance on a merged
        thought). Markdown-only: the SQLite row does not carry them.

        ``links`` are typed links to record in the frontmatter; their ``thought_links``
        rows are written in the row's own transaction, a repeat once. They are written as
        given: a caller that takes links from a user refuses one this vault cannot hold
        with :meth:`check_link_targets` first.

        ``entities`` are the names of what the thought is about (:mod:`engram.models.entities`),
        recorded in the frontmatter and the row's ``entities`` column, each entity once.
        When it is omitted, an ``entities`` value in ``extra_frontmatter`` (a moved thought's
        carried frontmatter) is read the way a file's is, so the column matches the file.

        ``on_index_failure`` is an optional callback invoked when the SQLite
        insert raises (``sqlite3.Error``). The capture STILL succeeds: the
        markdown remains the source of truth and ``engram reindex`` recovers
        the row. Callers that need a real-time signal of degraded index state
        (notably the MCP ``capture_thought`` handler) can register a
        callback. Default ``None`` preserves the historical log-and-continue
        behavior. If the callback itself raises, the error is logged and
        swallowed - it must not mask the original capture outcome.

        Raises:
            VaultError: if content exceeds 1 MB or markdown write fails.
            VaultReadOnlyError: if this storage is mounted with
                ``read_only_role=True`` (hard refusal on read-only vaults).
        """
        self._refuse_if_read_only("capture")
        size_bytes = len(content.encode("utf-8"))
        if size_bytes > _CAPTURE_REJECT_BYTES:
            msg = (
                f"capture content too large: {size_bytes} bytes exceeds the "
                f"{_CAPTURE_REJECT_BYTES}-byte hard limit"
            )
            raise VaultError(msg)
        if size_bytes > _CAPTURE_WARN_BYTES:
            _log.warning(
                "capture content is %d bytes, above the %d-byte soft threshold",
                size_bytes,
                _CAPTURE_WARN_BYTES,
            )

        resolved_prefix = prefix if prefix is not None else parse_prefix_from_content(content)
        resolved_portability: Portability = (
            portability
            if portability is not None
            else (default_portability_for_prefix(resolved_prefix))  # type: ignore[assignment]
        )
        now = created_at or datetime.now(UTC)
        tid = thought_id or _new_uuid7()
        if entities is None and extra_frontmatter and ENTITIES_FIELD in extra_frontmatter:
            entities = parse_entities(extra_frontmatter[ENTITIES_FIELD], thought_id=str(tid))

        fingerprint = compute_fingerprint(content)
        rel_path = derive_relative_path(
            prefix=resolved_prefix,
            body=content,
            created_at=now,
            thought_id=tid,
        )
        absolute_path = (self.thoughts_dir / rel_path).resolve()

        thought = Thought.model_validate(
            {
                "id": tid,
                "schema_version": 1,
                "prefix": resolved_prefix,
                "portability": resolved_portability,
                "source": source,
                "created_at": now,
                "updated_at": now,
                "fingerprint": fingerprint,
                "tags": list(tags) if tags else [],
                "vault": vault or self.vault_name,
                "legacy_id": legacy_id,
                "captured_by": captured_by,
                "content": content,
                "file_path": absolute_path,
                "entities": storable_entities(entities or ()),
            }
        )

        # The markdown write must succeed before anything else.
        extras = dict(extra_frontmatter) if extra_frontmatter else {}
        stored_links = unique_links(links or [])
        if stored_links:
            extras["links"] = serialize_links(stored_links)
        if thought.entities:
            extras[ENTITIES_FIELD] = list(thought.entities)
        else:
            extras.pop(ENTITIES_FIELD, None)
        write_thought(thought, base_dir=self.thoughts_dir, extra_fields=extras or None)

        # Insert the SQLite row (with embedding if provided).
        try:
            _q_insert_thought(
                self.conn,
                thought_id=thought.id,
                prefix=thought.prefix,
                portability=thought.portability,
                source=thought.source,
                created_at=thought.created_at,
                updated_at=thought.updated_at,
                fingerprint=thought.fingerprint,
                file_path=str(absolute_path.relative_to(self.thoughts_dir)),
                vault_name=thought.vault,
                tags=thought.tags,
                legacy_id=thought.legacy_id,
                schema_version=thought.schema_version,
                embedding=embedding,
                captured_by=thought.captured_by,
                body=thought.content,
                links=stored_links,
                entities=thought.entities,
            )
        except sqlite3.Error as exc:
            # Markdown is on disk (SoT); SQLite is out of sync. Doctor will reconcile.
            # Log and continue; capture still succeeds.
            _log.exception(
                "SQLite insert failed for capture %s; markdown SoT preserved at %s; "
                "run `engram doctor --repair` to reconcile",
                thought.id,
                absolute_path,
            )
            if on_index_failure is not None:
                try:
                    on_index_failure(thought, exc)
                except Exception:
                    # The callback's failure must not mask the original outcome.
                    _log.exception(
                        "on_index_failure callback raised for capture %s",
                        thought.id,
                    )

        # Git commit/push hook (forwards to sync coordinator if attached).
        self._post_capture_sync(thought)
        return thought

    def set_sync_coordinator(self, coordinator: object | None) -> None:
        """Attach (or detach) the sync coordinator.

        Called once by :func:`engram.cli.serve` after the coordinator is
        constructed. Tests typically leave this unset so capture is fully
        hermetic.
        """
        self._sync_coordinator = coordinator

    def _post_capture_sync(self, thought: Thought) -> None:
        """Forward ``thought.file_path`` to the sync coordinator, if attached."""
        self._enqueue_for_sync(thought.file_path)

    def _enqueue_for_sync(self, *paths: Path) -> None:
        """Queue each path for the next git commit, if a coordinator is attached.

        Never raises: a coordinator failure is logged and the change stays on disk.
        """
        coordinator = self._sync_coordinator
        if coordinator is None:
            return
        for path in paths:
            try:
                coordinator.enqueue(path)  # type: ignore[attr-defined]
            except Exception:
                _log.exception(
                    "sync coordinator enqueue failed for %s; the change remains on disk",
                    path,
                )

    # === read ===

    def get_by_id(self, thought_id: UUID | str) -> Thought | None:
        """Return the thought, or None if absent."""
        row = _q_get_thought_row(self.conn, thought_id)
        if row is None:
            return None
        return self._row_to_thought(row)

    def find_by_fingerprint(self, fingerprint: str) -> Thought | None:
        """Return the oldest stored thought whose body has ``fingerprint``, or None.

        An index row whose markdown is gone, or has been edited since the row was written,
        is not a stored copy of that content: it is passed over for the next-oldest row.
        """
        for row in _q_get_rows_by_fingerprint(self.conn, fingerprint):
            thought = self._row_to_thought(row)
            if compute_fingerprint(thought.content) == fingerprint:
                return thought
        return None

    def list_thoughts(
        self,
        *,
        filter_: Filter | None = None,
        limit: int = 50,
        offset: int = 0,
        sort: SortOption = "created_at_desc",
    ) -> tuple[list[Thought], int]:
        """List thoughts with filter + pagination + true total_count."""
        rows, total = _q_list_thoughts(
            self.conn,
            filter_=filter_,
            limit=limit,
            offset=offset,
            sort=sort,
        )
        return [self._row_to_thought(row) for row in rows], total

    def search(
        self,
        *,
        query_embedding: Sequence[float] | None,
        k: int = 10,
        filter_: Filter | None = None,
        query_text: str | None = None,
        mode: SearchMode = "semantic",
        recency_half_life_days: float | None = None,
        expand_links: bool = False,
    ) -> tuple[list[ThoughtWithSimilarity], int]:
        """Rank the filter-eligible thoughts; pending-embedding rows are excluded in every mode.

        * ``semantic`` ranks by cosine similarity to ``query_embedding``.
        * ``keyword`` ranks the thoughts matching ``query_text`` by BM25.
        * ``hybrid`` runs both over ``max(3 * k, 30)`` candidates each, the keyword one
          without English function words (``ENGLISH_STOPWORDS``), and fuses the two
          rankings with Reciprocal Rank Fusion (:mod:`engram.storage.fusion`), the keyword
          ranking weighted by ``HYBRID_KEYWORD_WEIGHT`` and a bonus for the best position
          either leg gave a thought (``HYBRID_TOP_RANK_BONUS``). With
          ``recency_half_life_days`` each fused score then halves for every that many
          days since the thought was last updated. With ``expand_links`` the thoughts one
          link away from the top ``k`` (either direction, this vault's links only) are
          added, up to ``k // 2``, each at half its seed's score (or its own fused score
          when higher) with ``"link"`` added to its ``matched_by``, and the list is cut
          back to ``k``, so a neighbour stays only when its score beats the weakest row
          (:func:`~engram.storage.fusion.merge_link_neighbours`). A neighbour must pass
          ``filter_`` and have an ``ok`` embedding, exactly as the fused rows did.
        * ``auto`` runs ``hybrid`` when a token of ``query_text`` is identifier-shaped and
          ``semantic`` otherwise (:func:`~engram.storage.fusion.resolve_search_mode`).
          ``recency_half_life_days`` and ``expand_links`` are accepted and apply only when
          it runs ``hybrid``.

        Every result reports ``similarity``, its cosine similarity to ``query_embedding``
        (0.0 in keyword mode without one); ``score``, the value the list is ranked by; and
        ``matched_by``, the legs that found it.

        When the keyword leg finds nothing (a query with no searchable term or only
        function words, or an index without keyword rows, such as a read-only open of an
        index from before the keyword table) hybrid returns the semantic ranking.

        Returns:
            ``(results, total_found)``. ``total_found`` is the filter-eligible vector pool
            in ``semantic`` and ``hybrid`` modes and the number of keyword matches in
            ``keyword`` mode; neither is capped to ``k``.

        Raises:
            ValueError: an unknown mode, a mode without the input it ranks by (``semantic``
                and ``hybrid`` need ``query_embedding``; ``keyword`` and ``hybrid`` need
                ``query_text``), or ``recency_half_life_days`` or ``expand_links`` with
                ``semantic`` or ``keyword``.
        """
        if mode not in get_args(SearchMode):
            msg = f"unknown search mode {mode!r}; choose from {', '.join(get_args(SearchMode))}"
            raise ValueError(msg)
        run_mode, recency_half_life_days = resolve_search_request(
            mode, query_text, recency_half_life_days
        )
        expand_links = resolve_expand_links(mode, run_mode, expand_links)
        if run_mode == "keyword":
            if query_text is None:
                msg = "keyword search needs query_text"
                raise ValueError(msg)
            return self._keyword_search(query_text, query_embedding, k=k, filter_=filter_)
        if query_embedding is None:
            msg = f"{run_mode} search needs query_embedding"
            raise ValueError(msg)
        if run_mode == "semantic":
            return self._semantic_search(query_embedding, k=k, filter_=filter_)
        if query_text is None:
            msg = "hybrid search needs query_text"
            raise ValueError(msg)
        return self._hybrid_search(
            query_text,
            query_embedding,
            k=k,
            filter_=filter_,
            recency_half_life_days=recency_half_life_days,
            expand_links=expand_links,
        )

    def _semantic_search(
        self, query_embedding: Sequence[float], *, k: int, filter_: Filter | None
    ) -> tuple[list[ThoughtWithSimilarity], int]:
        rows, total_found = _q_search(self.conn, query_vector=query_embedding, k=k, filter_=filter_)
        results = [
            self._search_result(row, similarity, score=similarity, matched_by=[_SEMANTIC_LEG])
            for row, similarity in rows
        ]
        return results, total_found

    def _keyword_search(
        self,
        query_text: str,
        query_embedding: Sequence[float] | None,
        *,
        k: int,
        filter_: Filter | None,
    ) -> tuple[list[ThoughtWithSimilarity], int]:
        rows, total_found = _q_search_by_keyword(
            self.conn, query_text=query_text, k=k, filter_=filter_
        )
        similarity_by_id: dict[str, float] = {}
        # An empty vector has no cosine; it means "no embedding", like None.
        if query_embedding:
            similarity_by_id = _q_cosine_similarity_for_ids(
                self.conn, [row["id"] for row, _ in rows], query_embedding
            )
        results = [
            self._search_result(
                row,
                similarity_by_id.get(row["id"], 0.0),
                score=bm25_score,
                matched_by=[_KEYWORD_LEG],
            )
            for row, bm25_score in rows
        ]
        return results, total_found

    def _hybrid_search(
        self,
        query_text: str,
        query_embedding: Sequence[float],
        *,
        k: int,
        filter_: Filter | None,
        recency_half_life_days: float | None,
        expand_links: bool = False,
    ) -> tuple[list[ThoughtWithSimilarity], int]:
        depth = max(_HYBRID_DEPTH_FACTOR * k, _HYBRID_MIN_DEPTH)
        semantic_rows, total_found = _q_search(
            self.conn, query_vector=query_embedding, k=depth, filter_=filter_
        )
        # Function words would match most thoughts and crowd out the vector leg's answers.
        # The total comes from the vector pool, so the keyword leg skips its count.
        keyword_rows, _keyword_total = _q_search_by_keyword(
            self.conn,
            query_text=query_text,
            k=depth,
            filter_=filter_,
            stopwords=ENGLISH_STOPWORDS,
            with_count=False,
        )
        row_by_id = {row["id"]: row for row, _ in [*semantic_rows, *keyword_rows]}
        fused: list[FusedRow] = rrf_fuse(
            {
                _SEMANTIC_LEG: [row["id"] for row, _ in semantic_rows],
                _KEYWORD_LEG: [row["id"] for row, _ in keyword_rows],
            },
            weights={_KEYWORD_LEG: HYBRID_KEYWORD_WEIGHT},
            top_rank_bonus=HYBRID_TOP_RANK_BONUS,
        )
        if recency_half_life_days is not None:
            fused = apply_recency(
                fused,
                updated_at={tid: self._updated_at_utc(row_by_id[tid]) for tid, _, _ in fused},
                now=datetime.now(UTC),
                half_life_days=recency_half_life_days,
            )
        top = fused[:k]
        if expand_links:
            top = self._with_linked_neighbours(
                top, k=k, filter_=filter_, row_by_id=row_by_id, ranked_below=fused[k:]
            )
        # Rows only the keyword leg (or a link) found carry no similarity yet; score just those.
        similarity_by_id = {row["id"]: similarity for row, similarity in semantic_rows}
        keyword_only = [tid for tid, _, _ in top if tid not in similarity_by_id]
        similarity_by_id.update(
            _q_cosine_similarity_for_ids(self.conn, keyword_only, query_embedding)
        )
        results = [
            self._search_result(
                row_by_id[tid], similarity_by_id.get(tid, 0.0), score=score, matched_by=legs
            )
            for tid, score, legs in top
        ]
        return results, total_found

    def _with_linked_neighbours(
        self,
        top: list[FusedRow],
        *,
        k: int,
        filter_: Filter | None,
        row_by_id: dict[str, dict[str, Any]],
        ranked_below: list[FusedRow],
    ) -> list[FusedRow]:
        """Add the filter-eligible thoughts one link away from ``top``; record their rows.

        ``ranked_below`` are the fused rows past ``top``; a neighbour among them keeps its own
        score and legs when they beat what the link gives it.
        """
        found = _q_linked_neighbour_rows(
            self.conn, [thought_id for thought_id, _, _ in top], filter_=filter_
        )
        for _seed_id, row in found:
            row_by_id.setdefault(row["id"], row)
        return merge_link_neighbours(
            top,
            [(seed_id, row["id"]) for seed_id, row in found],
            k=k,
            ranked_below=ranked_below,
        )

    def _search_result(
        self,
        row: dict[str, Any],
        similarity: float,
        *,
        score: float,
        matched_by: list[str],
    ) -> ThoughtWithSimilarity:
        base = self._row_to_thought(row)
        return ThoughtWithSimilarity(
            **base.model_dump(),
            similarity=similarity,
            score=score,
            matched_by=matched_by,
        )

    def _updated_at_utc(self, row: dict[str, Any]) -> datetime:
        """A row's ``updated_at`` as an aware datetime; a naive value is read as UTC."""
        parsed = self._coerce_dt(row["updated_at"])
        if parsed is None:
            msg = f"thought {row['id']} has an unreadable updated_at {row['updated_at']!r}"
            raise VaultError(msg)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)

    # === update ===

    def update_metadata(
        self,
        thought_id: UUID | str,
        *,
        prefix: str | None = None,
        portability: Portability | None = None,
        source: str | None = None,
        tags: Sequence[str] | None = None,
        vault: str | None = None,
        updated_at: datetime | None = None,
        legacy_id: str | None = None,
    ) -> bool:
        """Patch metadata-only fields. Returns True if updated.

        The markdown is written first, then the index, as in :meth:`update_body`: the index
        row is never ahead of its file, so a failure between the two cannot leave a change
        that the next reindex takes back to the file's older values. If the index update
        fails the markdown keeps the change: the failure is logged and re-raised, and the
        next incremental reindex brings the index to the file. If a delete removed the
        thought after the lookup, the file written here is removed again and False is
        returned. A kept change is queued for git sync, as :meth:`capture` and
        :meth:`delete` queue theirs. With no field to change nothing is written.

        Raises:
            VaultReadOnlyError: if mounted with ``read_only_role=True``.
        """
        self._refuse_if_read_only("update_metadata")
        fields: dict[str, Any] = {
            name: value
            for name, value in (
                ("prefix", prefix),
                ("portability", portability),
                ("source", source),
                ("tags", list(tags) if tags is not None else None),
                ("vault", vault),
                ("updated_at", updated_at),
                ("legacy_id", legacy_id),
            )
            if value is not None
        }
        existing = self.get_by_id(thought_id)
        if existing is None or not fields:
            return False
        updated = existing.model_copy(update=fields)
        written = write_thought(updated, base_dir=self.thoughts_dir)
        try:
            row_updated = _q_update_metadata(
                self.conn,
                thought_id,
                prefix=prefix,
                portability=portability,
                source=source,
                tags=tags,
                vault_name=vault,
                updated_at=updated_at,
                legacy_id=legacy_id,
            )
        except Exception:
            _log.exception(
                "markdown for %s was rewritten but the index update failed; "
                "run `engram reindex` to reconcile",
                thought_id,
            )
            self._post_capture_sync(updated)
            raise
        if not row_updated:
            # Only a delete removes the row; it removed the markdown first.
            written.unlink(missing_ok=True)
            _log.warning(
                "thought %s was deleted while its metadata was being edited; the edit was dropped",
                thought_id,
            )
            return False
        self._post_capture_sync(updated)
        return True

    def update_body(
        self,
        thought_id: UUID | str,
        *,
        new_content: str,
        embedding: Sequence[float] | None = None,
    ) -> bool:
        """Body changed: refresh fingerprint, advance updated_at, re-embed.

        The markdown is written first, then the index, as in :meth:`capture` and
        :meth:`delete`. The index row is then never ahead of its file, so a keyword
        rebuild that runs between the two steps cannot read the old file for a row that
        already carries the new fingerprint and index the old text for good. If the
        markdown write fails nothing has changed and the error propagates. If the
        index update fails afterwards the markdown, the source of truth, keeps the
        edit: the failure is logged and re-raised, and the next incremental reindex
        brings the index to the file. If a delete removed the thought after the lookup,
        the file written here is removed again and the edit is dropped. A kept edit is
        queued for git sync, as :meth:`capture` and :meth:`delete` queue theirs.

        Raises:
            VaultReadOnlyError: if mounted with ``read_only_role=True``.
        """
        self._refuse_if_read_only("update_body")
        existing = self.get_by_id(thought_id)
        if existing is None:
            return False
        new_fp = compute_fingerprint(new_content)
        new_ts = datetime.now(UTC)
        updated = existing.model_copy(
            update={"content": new_content, "fingerprint": new_fp, "updated_at": new_ts}
        )
        written = write_thought(updated, base_dir=self.thoughts_dir)
        try:
            row_updated = _q_update_body(
                self.conn,
                thought_id,
                fingerprint=new_fp,
                updated_at=new_ts,
                embedding=embedding,
                body=new_content,
            )
        except Exception:
            _log.exception(
                "markdown for %s was rewritten but the index update failed; "
                "run `engram reindex` to reconcile",
                thought_id,
            )
            # The markdown is the source of truth and already holds the new body.
            self._post_capture_sync(updated)
            raise
        if not row_updated:
            # The row went away after the lookup above, which only a delete does. The
            # delete removed the markdown first and has already reported success, so
            # the file written here would bring the thought back on the next reindex.
            written.unlink(missing_ok=True)
            _log.warning(
                "thought %s was deleted while its body was being edited; the edit was dropped",
                thought_id,
            )
            return False
        self._post_capture_sync(updated)
        return True

    def delete(self, thought_id: UUID | str, *, source: str = "api") -> Thought:
        """Remove a thought from both markdown SoT and SQLite.

        Returns the deleted :class:`Thought` so callers (CLI, MCP handler)
        can emit a confirmation that includes prefix + portability without
        a separate lookup.

        Args:
            thought_id: UUID of the thought to delete.
            source: Audit-log tag identifying the call site (``mcp``,
                ``cli``, or default ``api`` for direct programmatic use).

        Raises:
            VaultReadOnlyError: if mounted with ``read_only_role=True``.
            ThoughtNotFoundError: if no thought with this id exists.
            OSError: if the markdown source of truth cannot be removed. The
                index row is left intact so the vault stays consistent; the
                thought is NOT deleted.
        """
        self._refuse_if_read_only("delete")
        existing = self.get_by_id(thought_id)
        if existing is None:
            msg = f"no thought with id={thought_id!r}"
            raise ThoughtNotFoundError(msg)
        # Markdown is the source of truth, so it goes first and its failure is
        # fatal to the delete: if the file survives, the thought is not deleted.
        # Dropping the index row first would report success and let the next
        # reindex re-import the thought from the markdown that never went away.
        existing.file_path.unlink(missing_ok=True)
        if not _q_delete_thought(self.conn, thought_id):
            # The source of truth is gone, so the delete stands. A missing row
            # is a stale-cache condition, not a failed delete.
            _log.warning(
                "markdown removed for id=%s but no SQLite row was deleted; "
                "run `engram doctor --repair --remove-orphans` to reconcile",
                thought_id,
            )
        _log.info(
            "thought_deleted id=%s prefix=%s portability=%s fingerprint=%s vault=%s source=%s",
            existing.id,
            existing.prefix,
            existing.portability,
            existing.fingerprint,
            existing.vault,
            source,
        )
        self._post_capture_sync(existing)
        return existing

    def supersede(
        self,
        old_id: UUID | str,
        *,
        new_content: str,
        prefix: str | None = None,
        portability: Portability | None = None,
        source: str | None = None,
        tags: Sequence[str] | None = None,
        embedding: Sequence[float] | None = None,
        links: Sequence[RecordedLink] | None = None,
        on_repoint_failure: Callable[[str], None] | None = None,
        extra_frontmatter: Mapping[str, Any] | None = None,
    ) -> tuple[Thought, Path]:
        """Replace a thought whose fact changed; return the new thought and the archived path.

        The replacement is a new thought whose frontmatter records ``supersedes``. The
        original keeps its bytes and moves to ``<vault>/archive/`` (the directory
        ``engram consolidate --apply`` archives into) annotated with ``superseded_by`` and
        ``archived_at``, so it stays in git history; its index, embedding and keyword rows
        are removed. Unlike ``capture_thought`` this never deduplicates: it always writes
        a new thought, even when ``new_content`` equals another thought's text.

        Fields left out come from the original: ``prefix`` is read from a leading
        ``[Marker]`` in ``new_content`` and otherwise inherited, ``portability`` and
        ``source`` are inherited, and ``tags`` are inherited when empty. The tier written
        is never looser than the original's: it is the strictest of the original's indexed
        tier, the tier in its markdown (which a hand edit may have moved ahead of the
        index) and ``portability``.

        Links survive the replacement. The new thought records the links the original's
        markdown records plus ``links`` (whose targets must be in this vault), and every
        link another thought records to the original is pointed at the new thought: that
        file's frontmatter is rewritten, then its rows. So a superseded Resolution still
        resolves its Friction and a superseded Friction keeps its Resolution. A link that
        would point the new thought at itself is dropped. A linking file that cannot be
        rewritten is logged and left as it is; the supersede stands, and
        ``on_repoint_failure`` is called with that thought's id so the caller can report
        it. Re-pointing runs after the original is archived, so a crash between the two
        leaves links that still name the archived id: ``engram doctor`` reports them and
        ``engram reindex`` points them at the replacement (:meth:`repoint_superseded_links`).

        ``extra_frontmatter`` is written on the replacement beside ``supersedes`` (the
        provenance the caller gives it). The original's sources are not carried: they backed
        the old claim, not the new one. A Decision whose original was ``status: active``
        stays active unless ``extra_frontmatter`` sets a status; the original becomes
        ``superseded`` as it is archived.

        The markdown is written first and the index last, so no step loses a thought. A
        crash, or an error from the archive move, after the new thought is captured and
        before the original is archived leaves both thoughts live with the new one carrying
        ``supersedes``; a reindex keeps both. That is a known limit, and the safe failure:
        calling again would write a second replacement rather than finish the first. A
        crash between the move and the row delete leaves a stale row for the original, which
        ``engram reindex --remove-orphans`` drops. Every change is queued for git sync.

        Raises:
            VaultReadOnlyError: if mounted with ``read_only_role=True``.
            ThoughtNotFoundError: if no row has ``old_id`` (an archived thought has none),
                the row's markdown file is gone, or a target in ``links`` is not in this
                vault. Nothing has been written.
            SupersedeIncompleteError: the replacement was written and indexed but the
                original could not be archived (it vanished since the checks, or the
                archive helper refused it). The replacement is live; the error names it.
            VaultError: nothing was written: an archived copy of the original already
                exists, its markdown has no readable frontmatter, the content is over the
                size limit, or the replacement could not be indexed (its file is removed
                again and the original is untouched).
        """
        self._refuse_if_read_only("supersede")
        row = _q_get_thought_row(self.conn, old_id)
        if row is None:
            msg = f"no thought with id={old_id!r}{self.replacement_note(old_id)}"
            raise ThoughtNotFoundError(msg)
        old = self._row_to_thought(row)
        rel_path = str(row["file_path"])
        archive_dir = self.archive_dir
        # Refuse before anything is written: a replacement captured for an original that
        # cannot be archived would leave both live.
        if not old.file_path.is_file():
            msg = (
                f"thought {old.id} has an index row but no markdown file at {rel_path}; "
                "run `engram reindex --remove-orphans` to drop the stale row"
            )
            raise ThoughtNotFoundError(msg)
        if (archive_dir / rel_path).exists():
            msg = (
                f"both the live file and an archived copy exist for {rel_path!r}; "
                "resolve manually before superseding"
            )
            raise VaultError(msg)

        # The file must also be one the archive step can annotate: refuse here, not after
        # the replacement is written. Its own tier may be ahead of the index.
        original, original_links = self._read_original(old)
        requested_links = unique_links(links or [])
        self.check_link_targets(requested_links)
        # A link to the original would point the replacement at itself once re-pointed.
        carried_links = [
            link for link in unique_links([*original_links, *requested_links]) if link.to != old.id
        ]

        index_errors: list[sqlite3.Error] = []

        def _on_index_failure(_thought: Thought, exc: sqlite3.Error) -> None:
            index_errors.append(exc)

        resolved_prefix = prefix
        if resolved_prefix is None:
            resolved_prefix = (
                parse_prefix_from_content(new_content)
                if has_prefix_marker(new_content)
                else old.prefix
            )
        extras: dict[str, Any] = dict(extra_frontmatter or {})
        if (
            "status" not in extras
            and resolved_prefix == STATUS_PREFIX
            and original.status == "active"
        ):
            extras["status"] = "active"
        extras["supersedes"] = str(old.id)
        new = self.capture(
            content=new_content,
            prefix=resolved_prefix,
            portability=strictest_portability(
                [
                    old.portability,
                    original.portability,
                    portability if portability is not None else old.portability,
                ]
            ),
            source=source if source is not None else old.source,
            tags=tags if tags else old.tags,
            vault=old.vault,
            embedding=embedding,
            on_index_failure=_on_index_failure,
            extra_frontmatter=extras,
            links=carried_links,
            entities=original.entities,
        )
        if index_errors:
            # Archiving the original now would leave neither thought searchable.
            new.file_path.unlink(missing_ok=True)
            msg = f"index insert failed for the replacement of {old.id}: {index_errors[0]}"
            raise VaultError(msg)

        try:
            original_path, archived_path = archive_thought_file(
                thoughts_dir=self.thoughts_dir,
                archive_dir=archive_dir,
                rel_path=rel_path,
                superseded_by=new.id,
                archived_at=datetime.now(UTC),
            )
        except ThoughtNotFoundError as exc:
            # The file passed the checks above and another process removed it since.
            msg = (
                f"the replacement {new.id} was written, but the original {old.id} "
                f"disappeared before it could be archived, and its index row stays until "
                f"`engram reindex --remove-orphans`: {exc}"
            )
            raise SupersedeIncompleteError(msg, replacement_id=new.id) from exc
        except VaultError as exc:
            msg = (
                f"the replacement {new.id} was written, but the original {old.id} could not "
                f"be archived and is still live: {exc}"
            )
            raise SupersedeIncompleteError(msg, replacement_id=new.id) from exc
        # The files have changed on disk whatever happens to the index next.
        self._enqueue_for_sync(original_path, archived_path)
        if not _q_delete_thought(self.conn, old.id):
            _log.warning(
                "archived id=%s but no SQLite row was deleted; "
                "run `engram doctor --repair --remove-orphans` to reconcile",
                old.id,
            )
        for source_id in self.repoint_links(old.id, new.id).skipped:
            if on_repoint_failure is not None:
                try:
                    on_repoint_failure(source_id)
                except Exception:
                    # The callback's failure must not mask the supersede that happened.
                    _log.exception("on_repoint_failure callback raised for %s", source_id)
        _log.info("thought_superseded old=%s new=%s", old.id, new.id)
        return new, archived_path

    @staticmethod
    def _read_original(thought: Thought) -> tuple[Thought, list[RecordedLink]]:
        """The thought and its links as its own markdown file carries them.

        The file may be ahead of the index. Raises :class:`VaultError` when the file has no
        readable frontmatter: the archive step annotates that frontmatter, so such a file
        cannot be archived.
        """
        read_result = read_thought_file(thought.file_path)
        if read_result is None or read_result.thought is None:
            msg = (
                f"cannot supersede {thought.id}: its markdown file has no readable frontmatter, "
                "so it cannot be archived; restore its frontmatter and try again"
            )
            raise VaultError(msg)
        return read_result.thought, read_result.links

    def repoint_links(self, old_id: UUID | str, new_id: UUID | str) -> LinkRepoint:
        """Point every link other thoughts record to ``old_id`` at ``new_id``, file by file.

        For a thought that left the vault for a replacement (``supersede``, consolidation).
        Each linking file's frontmatter is rewritten, then its rows are replaced; a link
        that would point a thought at itself is dropped (the replacement's own link to the
        thought it replaces, as keep-newest consolidation leaves, goes this way), and an
        entry's other keys are kept. A file that cannot be read or rewritten is logged and
        skipped: the caller's change stands. Returns the files rewritten and the ids of the
        thoughts skipped.

        The linking thoughts are found through the index, which holds rows for the known
        link types only. A thought whose only link to ``old_id`` has a type this release does
        not know (one a later release wrote) is therefore not found and keeps naming
        ``old_id``; when it also has a known-type link to ``old_id``, its file is rewritten and
        the unknown-type link is pointed at ``new_id`` with the rest.
        """
        old, new = UUID(str(old_id)), UUID(str(new_id))
        rewritten: list[Path] = []
        skipped: list[str] = []
        incoming = _q_incoming_links(self.conn, old)
        for source_id in dict.fromkeys(source_id for source_id, _type in incoming):
            if source_id == str(old):
                continue  # the replaced thought's own rows went with it
            try:
                source, links = self._link_source(UUID(source_id))
                repointed = [
                    link
                    for link in unique_links(
                        link.model_copy(update={"to": new}) if link.to == old else link
                        for link in links
                    )
                    if link.to != source.id
                ]
                if [link_key(link) for link in repointed] == [link_key(link) for link in links]:
                    self.sync_link_rows(source.id, links)
                else:
                    self._write_links(source, repointed)
                    rewritten.append(source.file_path)
            except (ThoughtNotFoundError, VaultError, OSError, sqlite3.Error):
                _log.exception(
                    "could not point the links of %s from %s to its replacement %s; "
                    "edit them with link_thoughts",
                    source_id,
                    old,
                    new,
                )
                skipped.append(source_id)
        return LinkRepoint(rewritten, skipped)

    # === superseded ids ===

    def replacement_for(self, thought_id: UUID | str) -> UUID | None:
        """The live thought that replaced an archived one; None when there is none.

        See :meth:`live_replacements`. An id that is not a UUID has no replacement.
        """
        try:
            key = UUID(str(thought_id))
        except ValueError:
            return None
        return self.live_replacements([key]).get(key)

    def replacement_note(self, thought_id: UUID | str) -> str:
        """``"; <id> was superseded by <new id>; use that id"``, or ``""`` when it was not.

        Appended to a "no thought with id" message, so a client that names a thought which
        has left the vault for a replacement learns which id to use.
        """
        replacement = self.replacement_for(thought_id)
        if replacement is None:
            return ""
        return f"; {thought_id} was superseded by {replacement}; use that id"

    def live_replacements(self, thought_ids: Iterable[UUID | str]) -> dict[UUID, UUID]:
        """Map each id that is not a live thought here to the live thought that replaced it.

        Reads ``superseded_by`` from this vault's archive (supersede and consolidation write
        it as they archive an original) and follows a chain, a replacement that was itself
        replaced, to the thought that is live now. An id that is live, unknown, or whose
        chain breaks (a missing link, a cycle) is left out. Only this vault's archive and
        index are read, so a replacement is never looked for in another vault. Walks the
        archive once per call, so it is for error messages, reindex and doctor, not a hot
        path.
        """
        missing = [
            UUID(str(thought_id))
            for thought_id in thought_ids
            if _q_get_thought_row(self.conn, thought_id) is None
        ]
        if not missing:
            return {}
        successors = archived_successors(self.archive_dir)
        found: dict[UUID, UUID] = {}
        for archived_id in missing:
            live = self._live_successor(archived_id, successors)
            if live is not None:
                found[archived_id] = live
        return found

    def _live_successor(self, start: UUID, successors: Mapping[UUID, UUID]) -> UUID | None:
        """Follow ``successors`` from ``start`` to a live thought; None on a gap or a cycle."""
        seen = {start}
        current = start
        while (following := successors.get(current)) is not None and following not in seen:
            if _q_get_thought_row(self.conn, following) is not None:
                return following
            seen.add(following)
            current = following
        return None

    def superseded_link_targets(self) -> dict[UUID, UUID]:
        """Link targets that left the vault for a live replacement, mapped to that replacement.

        A supersede or consolidation that stopped after archiving an original and before
        pointing its links at the replacement leaves such links. Their rows match their
        markdown, so only the archive shows that they are stale.
        """
        return self.live_replacements(_q_link_targets_without_thought(self.conn))

    def repoint_superseded_links(self) -> LinkRepoint:
        """Point every link that names a superseded thought at its live replacement.

        Goes through :meth:`repoint_links`, as supersede does: each linking file's markdown
        first, its rows after, the file queued for sync. Returns the files rewritten and the
        ids of the linking thoughts that could not be.
        """
        rewritten: list[Path] = []
        skipped: list[str] = []
        for archived_id, replacement in self.superseded_link_targets().items():
            repointed = self.repoint_links(archived_id, replacement)
            rewritten.extend(repointed.rewritten)
            skipped.extend(repointed.skipped)
        return LinkRepoint(rewritten, skipped)

    # === links ===

    def check_link_targets(
        self, links: Sequence[RecordedLink], *, from_id: UUID | str | None = None
    ) -> None:
        """Refuse links a thought in this vault cannot record; changes nothing.

        Raises:
            ValueError: a link from ``from_id`` to itself.
            ThoughtNotFoundError: a target this vault does not hold. A thought in another
                vault counts as unknown: links never cross vaults. A target that was
                superseded is named with its replacement (:meth:`replacement_note`).
        """
        source = UUID(str(from_id)) if from_id is not None else None
        for link in links:
            if link.to == source:
                msg = f"a thought cannot link to itself ({link.to})"
                raise ValueError(msg)
            if _q_get_thought_row(self.conn, link.to) is None:
                note = self.replacement_note(link.to)
                msg = f"no thought with id={link.to} in vault {self.vault_name!r}" + (
                    note or "; a link must point at a thought in the same vault"
                )
                raise ThoughtNotFoundError(msg)

    def add_link(self, from_id: UUID | str, to_id: UUID | str, link_type: LinkType) -> bool:
        """Record a typed link from one thought to another; False when it is already there.

        The link is written to the ``from`` thought's frontmatter (only its ``links`` change:
        ``updated_at`` stays, since a link does not edit the thought) and then to the index.
        The rewritten file is queued for git sync. A link already present changes nothing.

        Raises:
            VaultReadOnlyError: if mounted with ``read_only_role=True``.
            ValueError: ``from_id`` and ``to_id`` are the same thought.
            ThoughtNotFoundError: either thought is not in this vault, or the ``from``
                thought's markdown file is gone.
            VaultError: the ``from`` thought's markdown has no readable frontmatter.
        """
        link = ThoughtLink(to=UUID(str(to_id)), type=link_type)
        return bool(self.add_links(from_id, [link]))

    def add_links(
        self,
        from_id: UUID | str,
        links: Sequence[RecordedLink],
        *,
        check_targets: bool = True,
    ) -> list[RecordedLink]:
        """Record several links from one thought in one rewrite; return the ones that were new.

        The ``from`` thought's file is rewritten once and queued for sync once, however many
        links are new; links it already records (and repeats) change nothing. With
        ``check_targets`` (the default) every target must be in this vault, as for
        :meth:`add_link`; without it the links are recorded as given, which is how a
        thought's links are carried onto the thought that replaces it (a target deleted
        since stays named, as the original's frontmatter named it). A self-link is always
        refused. Raises what :meth:`add_link` raises.
        """
        self._refuse_if_read_only("add_link")
        source_id = UUID(str(from_id))
        for link in links:
            if link.to == source_id:
                msg = f"a thought cannot link to itself ({source_id})"
                raise ValueError(msg)
        if check_targets:
            self.check_link_targets(links, from_id=source_id)
        source, recorded = self._link_source(source_id)
        recorded_keys = {link_key(link) for link in recorded}
        new = [link for link in unique_links(links) if link_key(link) not in recorded_keys]
        if not new:
            self.sync_link_rows(source.id, recorded)
            return []
        self._write_links(source, [*recorded, *new])
        return new

    def remove_link(self, from_id: UUID | str, to_id: UUID | str, link_type: LinkType) -> bool:
        """Remove a typed link; False (a no-op) when the ``from`` thought does not record it.

        The target need not exist, so a link left pointing at a deleted thought can be
        removed. Otherwise as :meth:`add_link`, whose errors this raises too.
        """
        self._refuse_if_read_only("remove_link")
        removed = (UUID(str(to_id)), str(link_type))
        source_id = UUID(str(from_id))
        if removed[0] == source_id:
            msg = f"a thought cannot link to itself ({source_id})"
            raise ValueError(msg)
        source, links = self._link_source(source_id)
        kept = [link for link in links if link_key(link) != removed]
        if len(kept) == len(links):
            self.sync_link_rows(source.id, links)
            return False
        self._write_links(source, kept)
        return True

    def recorded_links(self, thought_id: UUID | str) -> list[RecordedLink]:
        """The links a thought's markdown records; empty when it records none.

        Read from the file, so a link the index does not hold yet (or a type this release
        does not index) is included.

        Raises:
            ThoughtNotFoundError: the thought is not in this vault or its file is gone.
            VaultError: its markdown has no readable frontmatter.
        """
        return self._link_source(UUID(str(thought_id)))[1]

    def links_for(
        self, thought_id: UUID | str
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """``(links, backlinks)`` of a thought from this vault's index.

        ``links`` are ``(target id, type)`` for the links it records; ``backlinks`` are
        ``(source id, type)`` for the links other thoughts record to it. Both are empty for
        an id with no links, and on an index without the link table.
        """
        return _q_outgoing_links(self.conn, thought_id), _q_incoming_links(self.conn, thought_id)

    def _link_source(
        self, thought_id: UUID, *, what: str = "change the links of"
    ) -> tuple[Thought, list[RecordedLink]]:
        """The thought whose links are about to change, as its markdown holds it, and its links.

        Read from the file, not the index, so rewriting its frontmatter keeps every other
        field (a hand edit not yet reindexed included).
        """
        row = _q_get_thought_row(self.conn, thought_id)
        if row is None:
            msg = (
                f"no thought with id={thought_id} in vault {self.vault_name!r}"
                f"{self.replacement_note(thought_id)}"
            )
            raise ThoughtNotFoundError(msg)
        path = (self.thoughts_dir / Path(row["file_path"])).resolve()
        if not path.is_file():
            msg = (
                f"thought {thought_id} has an index row but no markdown file at "
                f"{row['file_path']}; run `engram reindex --remove-orphans` to drop the stale row"
            )
            raise ThoughtNotFoundError(msg)
        parsed = read_thought_file(path)
        if parsed is None or parsed.thought is None or parsed.thought.id != thought_id:
            msg = (
                f"cannot {what} {thought_id}: its markdown file has no readable "
                "frontmatter for it; restore the frontmatter and run `engram reindex`"
            )
            raise VaultError(msg)
        return parsed.thought, parsed.links

    def record_provenance(
        self,
        thought_id: UUID | str,
        *,
        sources: Sequence[RecordedSource] = (),
        recheck_after: date | None = None,
        recheck_when: str | None = None,
        status: str | None = None,
    ) -> Provenance:
        """Add provenance to a stored thought; return what it records after.

        A source the thought already records (same ``ref`` and ``kind``) keeps its place and
        takes the newer ``checked_at`` (:func:`merge_sources`); ``recheck_after``,
        ``recheck_when`` and ``status`` replace what it records when given. The file is
        rewritten, and queued for sync, only when that changes it; ``updated_at`` is left as
        it is, because the claim did not change. The index carries no provenance.

        Raises what :meth:`verify` raises, except for the refusals about refs and having
        nothing to record.
        """
        self._refuse_if_read_only("record_provenance")
        thought, _ = self._link_source(UUID(str(thought_id)), what="record provenance on")
        check_status_prefix(status, thought.prefix)
        recorded = list(thought.sources or [])
        merged = merge_sources(recorded, sources)
        after = Provenance(
            sources=tuple(merged),
            recheck_after=recheck_after or thought.recheck_after,
            recheck_when=recheck_when or thought.recheck_when,
            status=status or thought.status,
        )
        before = Provenance(
            sources=tuple(recorded),
            recheck_after=thought.recheck_after,
            recheck_when=thought.recheck_when,
            status=thought.status,
        )
        if after != before:
            fields = provenance_frontmatter(
                sources=merged if merged != recorded else None,
                recheck_after=recheck_after,
                recheck_when=recheck_when,
                status=status,
            )
            self._write_provenance(thought, fields)
        return after

    def verify(
        self,
        thought_id: UUID | str,
        *,
        refs: Sequence[str] = (),
        sources: Sequence[RecordedSource] = (),
        recheck_after: date | None = None,
        recheck_when: str | None = None,
        status: str | None = None,
        now: datetime | None = None,
    ) -> VerifyResult:
        """Record that a thought's evidence was checked: its sources' ``checked_at`` becomes now.

        ``refs`` names the recorded sources that were checked; empty means all of them.
        ``sources`` are added, as :meth:`record_provenance` adds them, a missing ``checked_at``
        taken as ``now``. ``recheck_after``, ``recheck_when`` and ``status`` replace what the
        thought records when given. A ``recheck_after`` already reached is dropped when no
        new one is given, since the check it asked for has been done; ``recheck_when`` is a
        condition, not a date, and stays.

        engram reads no source: the caller checked the evidence, and this records it. The
        file is rewritten in one write and queued for sync; ``updated_at`` and the index are
        left as they are.

        Raises:
            ThoughtNotFoundError: no thought with that id in this vault.
            ValueError: a ref the thought does not record, ``status`` on a thought that is
                not a Decision, or nothing to record (no source, no field, no date due).
            VaultError: a read-only vault or an unreadable file.
        """
        self._refuse_if_read_only("verify")
        when = now or datetime.now(UTC)
        thought, _ = self._link_source(UUID(str(thought_id)), what="verify")
        check_status_prefix(status, thought.prefix)
        recorded = list(thought.sources or [])
        added = [
            source
            if source.checked_at is not None
            else source.model_copy(update={"checked_at": when})
            for source in sources
        ]
        known = {source.ref for source in recorded}
        unknown = sorted({ref for ref in refs if ref not in known})
        if unknown:
            msg = f"thought {thought.id} records no source {', '.join(map(repr, unknown))}"
            raise ValueError(msg)
        wanted = set(refs) if refs else known
        checked = [source.ref for source in recorded if source.ref in wanted]
        bumped = [
            source.model_copy(update={"checked_at": when}) if source.ref in wanted else source
            for source in recorded
        ]
        merged = merge_sources(bumped, added)
        due = thought.recheck_after is not None and thought.recheck_after <= when.date()
        clear_due = recheck_after is None and due
        given = (recheck_after, recheck_when, status) != (None, None, None)
        if not merged and not clear_due and not given:
            msg = (
                f"nothing to verify: thought {thought.id} records no source and no recheck "
                "date has arrived; pass the source that was checked"
            )
            raise ValueError(msg)
        new_after = None if clear_due else (recheck_after or thought.recheck_after)
        fields = provenance_frontmatter(
            sources=merged,
            recheck_after=recheck_after,
            recheck_when=recheck_when,
            status=status,
        )
        self._write_provenance(thought, fields, drop=("recheck_after",) if clear_due else ())
        provenance = Provenance(
            sources=tuple(merged),
            recheck_after=new_after,
            recheck_when=recheck_when or thought.recheck_when,
            status=status or thought.status,
        )
        checked.extend(source.ref for source in added if source.ref not in checked)
        return VerifyResult(thought_id=thought.id, checked=checked, provenance=provenance)

    def _write_provenance(
        self, thought: Thought, fields: Mapping[str, Any], *, drop: Sequence[str] = ()
    ) -> None:
        """Rewrite ``thought``'s provenance frontmatter in place and queue the file for sync."""
        write_thought(
            thought, base_dir=self.thoughts_dir, extra_fields=dict(fields), drop_fields=drop
        )
        self._enqueue_for_sync(thought.file_path)

    def _write_links(self, source: Thought, links: Sequence[RecordedLink]) -> None:
        """Rewrite ``source``'s ``links`` frontmatter, then its rows; queue the file for sync.

        The markdown goes first. If the index update then fails, the file already holds
        the change: the failure is logged and re-raised, and ``engram reindex`` brings the
        rows to the file.
        """
        kept = unique_links(links)
        if kept:
            write_thought(
                source, base_dir=self.thoughts_dir, extra_fields={"links": serialize_links(kept)}
            )
        else:
            write_thought(source, base_dir=self.thoughts_dir, drop_fields=("links",))
        self._enqueue_for_sync(source.file_path)
        try:
            _q_replace_links_for(self.conn, source.id, kept)
        except sqlite3.Error:
            _log.exception(
                "markdown for %s records its new links but the index update failed; "
                "run `engram reindex` to reconcile",
                source.id,
            )
            raise

    def sync_link_rows(self, thought_id: UUID | str, links: Sequence[RecordedLink]) -> bool:
        """Bring the link rows of ``thought_id`` to ``links``; True when they had to change.

        Index only: ``links`` are what the thought's markdown records, and only the known
        types count. Rows already equal to them are left alone, without the write lock.
        """
        if set(_q_outgoing_links(self.conn, thought_id)) == _q_indexed_link_keys(links):
            return False
        _q_replace_links_for(self.conn, thought_id, links)
        return True

    def entities_of(self, thought_id: UUID | str) -> list[str]:
        """The entities the index records for ``thought_id``; ``[]`` for none."""
        return _q_entity_names_of(self.conn, thought_id)

    def add_entities(self, thought_id: UUID | str, names: Sequence[str]) -> list[str]:
        """Add ``names`` to the entities a stored thought names; return what it names after.

        An entity the thought already names keeps its place and spelling
        (:func:`~engram.models.entities.merge_entities`). The file is rewritten, and queued
        for sync, only when that changes it, then the index column; ``updated_at`` is left
        as it is, because the claim did not change.

        Raises:
            VaultError: when the thought has no readable file, or more than
                :data:`~engram.models.entities.MAX_ENTITIES` entities would result.
            ThoughtNotFoundError: when no thought has that id.
        """
        self._refuse_if_read_only("add_entities")
        thought, _ = self._link_source(UUID(str(thought_id)), what="add entities to")
        held = list(thought.entities or [])
        merged = merge_entities(held, names)
        if len(merged) > MAX_ENTITIES:
            msg = (
                f"thought {thought.id} would name {len(merged)} entities; "
                f"at most {MAX_ENTITIES} are kept"
            )
            raise VaultError(msg)
        if merged != held:
            self.set_entities(thought, merged)
        return merged

    def set_entities(self, thought: Thought, names: Sequence[str]) -> None:
        """Record exactly ``names`` as ``thought``'s entities: markdown first, then the index.

        An empty list drops the field. If the index update fails the file already holds the
        change: the failure is logged and re-raised, and ``engram reindex`` repairs the
        column.
        """
        self._refuse_if_read_only("set_entities")
        kept = storable_entities(names)
        if kept:
            write_thought(thought, base_dir=self.thoughts_dir, extra_fields={ENTITIES_FIELD: kept})
        else:
            write_thought(thought, base_dir=self.thoughts_dir, drop_fields=(ENTITIES_FIELD,))
        self._enqueue_for_sync(thought.file_path)
        try:
            _q_set_entities_for(self.conn, thought.id, kept)
        except sqlite3.Error:
            _log.exception(
                "markdown for %s records its new entities but the index update failed; "
                "run `engram reindex` to reconcile",
                thought.id,
            )
            raise

    def sync_entity_column(self, thought_id: UUID | str, names: Sequence[str]) -> bool:
        """Bring ``thought_id``'s ``entities`` column to ``names``; True when it changed.

        Index only: ``names`` are what the thought's markdown records. A column already equal
        to them is left alone, without the write lock.
        """
        return _q_set_entities_for(self.conn, thought_id, names)

    def link_index_check(self) -> LinkIndexCheck:
        """Compare every thought's link rows with the links its markdown records.

        Walks every file, so it is for ``engram doctor``, not a hot path. A thought whose
        file cannot be read is left to the other index checks. Changes nothing.
        """
        rows_by_source = _q_link_rows_by_source(self.conn)
        recording = 0
        out_of_step: list[str] = []
        thought_ids: set[str] = set()
        for row in _q_list_all_thought_rows(self.conn):
            thought_ids.add(row["id"])
            source = self._read_markdown_for_index(row)
            if source is None:
                continue
            wanted = _q_indexed_link_keys(source.links)
            if wanted:
                recording += 1
            if rows_by_source.get(row["id"], set()) != wanted:
                out_of_step.append(row["id"])
        out_of_step.extend(sorted(set(rows_by_source) - thought_ids))
        return LinkIndexCheck(recording, out_of_step)

    # === stats + doctor support ===

    def stats(self, *, withhold: Collection[str] = ()) -> StatsOutput:
        """Aggregate counts + timestamps for ``thought_stats`` MCP tool.

        ``by_entity`` leaves out the thoughts of a tier in ``withhold``: an entity name says
        what a thought is about, so it is not shown for a thought whose text is withheld.
        """
        raw = _q_get_stats(self.conn)
        oldest = self._coerce_dt(raw["oldest"])
        newest = self._coerce_dt(raw["newest"])
        index_size = self.index_db_path.stat().st_size if self.index_db_path.exists() else 0
        return StatsOutput(
            total_count=raw["total_count"],
            by_prefix=raw["by_prefix"],
            by_portability=PortabilityCounts(**raw["by_portability"]),
            by_source=raw["by_source"],
            by_vault=raw["by_vault"],
            by_entity=_q_entity_counts(self.conn, exclude_portability=tuple(withhold)),
            oldest=oldest,
            newest=newest,
            index_size_bytes=index_size,
            vault_paths=[str(self.vault_root)],
        )

    def repair_pending_embeddings(
        self,
        embed_fn: Callable[[str], Sequence[float]],
    ) -> int:
        """Walk pending-embedding rows, regenerate via ``embed_fn``, mark ok.

        Returns the count of rows successfully repaired. Failures are logged
        and the row remains pending for a later doctor run.

        Raises:
            VaultReadOnlyError: if mounted with ``read_only_role=True``.
                Doctor catches this and reports a "skipped N pending
                embeddings on read-only vault X" INFO row.
        """
        self._refuse_if_read_only("repair_pending_embeddings")
        pending = _q_list_thoughts_with_status(self.conn, "pending")
        repaired = 0
        for row in pending:
            thought = self._row_to_thought(row)
            try:
                vector = embed_fn(thought.content)
                _q_upsert_embedding(self.conn, thought.id, vector)
                repaired += 1
            except Exception as exc:
                _log.warning(
                    "embedding repair failed for %s: %s",
                    thought.id,
                    exc,
                )
                _q_mark_embedding_status(self.conn, thought.id, "failed", str(exc))
        return repaired

    def _read_markdown_for_index(self, row: dict[str, Any]) -> FtsSource | None:
        """Return what a thought's markdown file holds, or None (logged) if unusable."""
        md_path = (self.thoughts_dir / Path(row["file_path"])).resolve()
        try:
            result = read_thought_file(md_path)
        except (OSError, ValueError):
            _log.warning("index check skipped %s: markdown unreadable", md_path, exc_info=True)
            return None
        if result is None or result.thought is None:
            _log.warning("index check skipped %s: markdown missing or not parseable", md_path)
            return None
        thought = result.thought
        if str(thought.id) != row["id"]:
            _log.warning(
                "index check skipped %s: it holds thought %s, but the index row is %s",
                md_path,
                thought.id,
                row["id"],
            )
            return None
        return FtsSource(
            thought.fingerprint,
            thought.content,
            tuple(result.links),
            tuple(thought.entities or ()),
        )

    # === helpers ===

    def _row_to_thought(self, row: dict[str, Any]) -> Thought:
        return row_to_thought(row, self.thoughts_dir)

    @staticmethod
    def _coerce_dt(value: Any) -> datetime | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value)
            except ValueError:
                return None
        return None


__all__ = [
    "LinkIndexCheck",
    "LinkRepoint",
    "VaultStorage",
    "VerifyResult",
    "has_prefix_marker",
    "parse_prefix_from_content",
    "row_to_thought",
]
