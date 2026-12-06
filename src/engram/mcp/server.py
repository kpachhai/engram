"""FastMCP server wiring.

Two factories:

* :func:`build_server` - single-vault wiring exposing the twelve core tools
  (``capture_thought``, ``search_thoughts``, ``list_thoughts``,
  ``thought_stats``, ``fetch``, ``delete_thought``, ``supersede_thought``,
  ``link_thoughts``, ``verify_thought``, ``get_context``, ``memory_files``,
  ``search_collections``).
* :func:`build_multivault_server` - the same twelve tools over a
  :class:`engram.multivault.registry.VaultRegistry`, with routing and the
  team-vault capture gate.

Each tool is a thin shim around the handlers in :mod:`engram.mcp.tools`.
No tool calls a model: the client does the reading and judging, and
engram serves and records. The ``engram serve`` CLI is responsible for acquiring
per-vault locks, starting sync coordinators, and running the server's
stdio loop.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

import fastmcp
from fastmcp import FastMCP
from pydantic import Field

from engram import __version__
from engram.collections import search_collections as run_collection_search
from engram.config.models import (
    MAX_BRIEF_MAX_CHARS,
    MIN_BRIEF_MAX_CHARS,
    BriefConfig,
    CaptureConfig,
    CollectionConfig,
    McpConfig,
    UserConfig,
)
from engram.errors import EmbeddingError
from engram.mcp.deps import HandlerDeps
from engram.mcp.tools import (
    capture_thought_handler,
    delete_thought_handler,
    fetch_handler,
    fit_and_withhold,
    get_context_handler,
    link_thoughts_handler,
    list_thoughts_handler,
    search_thoughts_handler,
    supersede_thought_handler,
    thought_stats_handler,
    tolerate_embedding_failure,
    verify_thought_handler,
)
from engram.memfiles import MemoryFileStore, aexecute
from engram.models.frontmatter import LinkType
from engram.models.mcp import (
    MAX_COLLECTION_HITS,
    MIN_MAX_CHARS,
    MIN_MAX_CHARS_PER_RESULT,
    CaptureInput,
    CaptureInputMetadata,
    CaptureOutput,
    CollectionSearchInput,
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
    MemoryFileCommand,
    MemoryFilesInput,
    MemoryFilesOutput,
    SearchInput,
    SearchMode,
    SearchOutput,
    SortOption,
    StatsOutput,
    SupersedeInput,
    SupersedeOutput,
    VerifyInput,
    VerifyOutput,
)
from engram.models.provenance import DecisionStatus, SourceInput

#: ``search_thoughts`` parameters advertised with the description and bounds of the
#: ``SearchInput`` fields they fill, so the listed input schema shows both.
_SearchModeParam = Annotated[
    SearchMode, Field(description=SearchInput.model_fields["mode"].description)
]
_RecencyHalfLifeParam = Annotated[
    float | None,
    Field(gt=0, description=SearchInput.model_fields["recency_half_life_days"].description),
]
_ExpandLinksParam = Annotated[
    bool, Field(description=SearchInput.model_fields["expand_links"].description)
]
#: ``link_thoughts`` parameters advertised with the descriptions of the ``LinkInput`` fields.
_LinkTypeParam = Annotated[
    LinkType, Field(description=LinkInput.model_fields["link_type"].description)
]
_RemoveLinkParam = Annotated[bool, Field(description=LinkInput.model_fields["remove"].description)]
#: ``verify_thought`` parameters advertised with the descriptions of the ``VerifyInput`` fields.
_VerifyRefsParam = Annotated[
    list[str] | None, Field(description=VerifyInput.model_fields["refs"].description)
]
_VerifySourcesParam = Annotated[
    list[SourceInput] | None,
    Field(description=VerifyInput.model_fields["sources"].description),
]
_RecheckAfterParam = Annotated[
    date | None, Field(description=VerifyInput.model_fields["recheck_after"].description)
]
_RecheckWhenParam = Annotated[
    str | None, Field(description=VerifyInput.model_fields["recheck_when"].description)
]
_StatusParam = Annotated[
    DecisionStatus | None, Field(description=VerifyInput.model_fields["status"].description)
]
#: What both builders advertise for ``verify_thought``.
_VERIFY_DOC = """Record that a thought's evidence was checked and still says what it says.

    engram reads no source: check the evidence first, then call this. Each recorded source
    named in ``refs`` (all of them when omitted) gets ``checked_at`` = now; ``sources`` are
    added. ``recheck_after``, ``recheck_when`` and ``status`` replace what the thought
    records; a ``recheck_after`` date already reached is cleared unless a new one is given.
    The thought's text and ``updated_at`` do not change.

    ``search_thoughts`` and ``fetch`` show each thought's ``sources`` and a ``freshness``
    flag: ``recheck_due`` once ``recheck_after`` has arrived, else ``sourced`` or
    ``unsourced``. Acts on the primary vault. An unknown id, a ref the thought does not
    record, ``status`` on a thought that is not a Decision, nothing to record, and a
    read-only vault return ``verified: false`` with a message (not an error).
    """
#: ``get_context`` parameters advertised with the descriptions of the ``ContextInput`` fields.
_ContextQueryParam = Annotated[
    str | None, Field(description=ContextInput.model_fields["query"].description)
]
_ContextMaxCharsParam = Annotated[
    int | None,
    Field(
        ge=MIN_BRIEF_MAX_CHARS,
        le=MAX_BRIEF_MAX_CHARS,
        description=ContextInput.model_fields["max_chars"].description,
    ),
]
_IncludeSensitiveParam = Annotated[
    bool, Field(description=ContextInput.model_fields["include_sensitive"].description)
]
#: The character-budget parameters ``search_thoughts`` and ``list_thoughts`` share; both
#: models carry the same description and bounds.
_MaxCharsParam = Annotated[
    int | None,
    Field(ge=MIN_MAX_CHARS, description=SearchInput.model_fields["max_chars"].description),
]
_MaxCharsPerResultParam = Annotated[
    int | None,
    Field(
        ge=MIN_MAX_CHARS_PER_RESULT,
        description=SearchInput.model_fields["max_chars_per_result"].description,
    ),
]

#: ``memory_files`` parameters advertised with the descriptions of the ``MemoryFilesInput``
#: fields.
_MemoryCommandParam = Annotated[
    MemoryFileCommand, Field(description=MemoryFilesInput.model_fields["command"].description)
]
_MemoryPathParam = Annotated[
    str | None, Field(description=MemoryFilesInput.model_fields["path"].description)
]
_MemoryViewRangeParam = Annotated[
    list[int] | None, Field(description=MemoryFilesInput.model_fields["view_range"].description)
]
_MemoryFileTextParam = Annotated[
    str | None, Field(description=MemoryFilesInput.model_fields["file_text"].description)
]
_MemoryOldStrParam = Annotated[
    str | None, Field(description=MemoryFilesInput.model_fields["old_str"].description)
]
_MemoryNewStrParam = Annotated[
    str | None, Field(description=MemoryFilesInput.model_fields["new_str"].description)
]
_MemoryInsertLineParam = Annotated[
    int | None,
    Field(ge=0, description=MemoryFilesInput.model_fields["insert_line"].description),
]
_MemoryInsertTextParam = Annotated[
    str | None, Field(description=MemoryFilesInput.model_fields["insert_text"].description)
]
_MemoryOldPathParam = Annotated[
    str | None, Field(description=MemoryFilesInput.model_fields["old_path"].description)
]
_MemoryNewPathParam = Annotated[
    str | None, Field(description=MemoryFilesInput.model_fields["new_path"].description)
]
#: What both builders advertise for ``memory_files``.
_MEMORY_FILES_DOC = """Read and edit a small tree of text files under /memories, kept in the vault.

    Each file is a thought (prefix ``Note``, tag ``memory-file``, its path recorded as the
    thought's ``legacy_id``), so ``search_thoughts``, ``get_context`` and git sync see it
    like any other. ``view`` lists a directory one level deep or shows a file with line
    numbers; ``create`` writes a whole file; ``str_replace`` replaces text that occurs
    exactly once; ``insert`` adds text after a line; ``delete`` and ``rename`` act on a
    file or a whole directory. A new file is captured ``sensitive``. Paths outside
    /memories are refused.

    ``text`` is what to read; ``is_error`` marks a refusal, such as a missing file, an
    ambiguous replacement or a read-only vault, which changed nothing. A file in a tier
    this server withholds is listed, renamed, overwritten or deleted, but its text is
    never shown, so ``view``, ``str_replace`` and ``insert`` refuse it. Acts on the
    primary vault.
    """


async def _memory_files(
    storage: VaultStorage,
    embedder: EmbeddingProvider,
    payload: MemoryFilesInput,
    withheld: tuple[str, ...],
) -> dict[str, Any]:
    """Run one ``memory_files`` command against ``storage``."""
    store = MemoryFileStore(storage, embedder=embedder, withhold_bodies_for=withheld)
    result = await aexecute(store, payload.model_dump(exclude_none=True))
    return MemoryFilesOutput(text=result.text, is_error=result.is_error).model_dump(mode="json")


#: ``search_collections`` parameters, advertised with the ``CollectionSearchInput`` fields.
_CollectionQueryParam = Annotated[
    str,
    Field(
        min_length=1,
        max_length=1000,
        description=CollectionSearchInput.model_fields["query"].description,
    ),
]
_CollectionNamesParam = Annotated[
    list[str] | None,
    Field(min_length=1, description=CollectionSearchInput.model_fields["collections"].description),
]
_CollectionKParam = Annotated[
    int,
    Field(
        ge=1,
        le=MAX_COLLECTION_HITS,
        description=CollectionSearchInput.model_fields["k"].description,
    ),
]
#: What both builders advertise for ``search_collections``.
_SEARCH_COLLECTIONS_DOC = """Search folders engram indexes but does not own, by keyword.

    A collection is a folder of Markdown or text files (a repository's docs, a notes
    folder) that the user declared in engram's config; engram keeps a keyword index of it
    outside the folder and never writes into it. A hit is not a thought: it has no id and
    is never stored. Each hit gives the collection, the file's path inside it, the heading
    and line range it sits under, its text, and ``contexts``: the user's descriptions of
    the folders that path sits in, widest first.

    Matching is by keyword (BM25), not by meaning, so name words the text would contain.
    ``collections`` limits the search to those names; an unknown name is an error that
    lists the configured ones. Each searched collection reports its ``indexed_at`` and, in
    ``problem``, why it returned nothing it could have (never indexed, or indexed for a
    different folder). A collection in a tier this server withholds still gives each
    hit's path and lines, but its text and heading are withheld. Nothing here reaches a
    thought, a vault or a bundle.
    """


async def _search_collections(
    collections: Sequence[CollectionConfig],
    payload: CollectionSearchInput,
    withheld: tuple[str, ...],
    vault_paths: Sequence[Path],
) -> dict[str, Any]:
    """Run one ``search_collections`` query; the index reads happen off the event loop.

    A collection overlapping any of ``vault_paths`` (the vaults this server serves) is not
    searched, whatever its index holds.
    """
    result = await asyncio.to_thread(
        run_collection_search,
        collections,
        payload.query,
        names=payload.collections,
        k=payload.k,
        withhold_bodies_for=withheld,
        vault_paths=vault_paths,
    )
    return result.model_dump(mode="json")


if TYPE_CHECKING:
    from engram.embedding.protocol import EmbeddingProvider
    from engram.multivault.registry import VaultRegistry
    from engram.storage.facade import VaultStorage

# FastMCP's startup banner asks pypi.org whether a newer FastMCP exists. engram never
# reaches a remote server by itself, so that check is off for every server built here.
fastmcp.settings.check_for_updates = "off"


def _user_config_view_from(deps: HandlerDeps) -> UserConfig:
    """Build a UserConfig view from EffectiveConfig for the routing dispatcher.

    The dispatcher needs ``auto_route``, ``routing_rules``, and ``vaults``
    fields; pulls them from the EffectiveConfig that ``serve`` populated
    at startup. We reconstruct a minimal UserConfig rather than threading
    a separate UserConfig through the call graph.
    """
    return UserConfig.model_construct(
        default_user=deps.config.default_user,
        vaults=list(deps.config.vaults) if deps.config.vaults else [],
        auto_route=deps.config.auto_route,
        routing_rules=list(deps.config.routing_rules),
    )


def build_server(
    storage: VaultStorage,
    embedder: EmbeddingProvider,
    *,
    default_user: str = "engram-user",
    server_name: str = "engram",
    capture_config: CaptureConfig | None = None,
    brief_config: BriefConfig | None = None,
    index_dir: Path | None = None,
    mcp_config: McpConfig | None = None,
    collections: Sequence[CollectionConfig] = (),
) -> FastMCP[Any]:
    """Wire the twelve core engram tools to a FastMCP server and return it.

    Single-vault entry point. Multi-vault callers use
    :func:`build_multivault_server`.
    ``capture_config`` tunes ``capture_thought`` deduplication and its ``similar``
    hints; ``brief_config`` tunes the ``get_context`` brief; ``None`` means the defaults for both.
    ``index_dir`` is the vault's index directory, where ``get_context`` counts the harvest
    proposals waiting for review; ``None`` counts none. ``mcp_config`` names the tiers whose
    text no tool returns; ``None`` means the default, which withholds ``block`` alone.
    ``collections`` are the folders ``search_collections`` may search (ADR 014).
    """
    withheld = tuple((mcp_config or McpConfig()).withhold_bodies_for)
    searchable = tuple(collections)
    mcp: FastMCP[Any] = FastMCP(server_name, version=__version__)

    @mcp.tool
    async def capture_thought(
        content: str,
        metadata: CaptureInputMetadata | None = None,
    ) -> dict[str, Any]:
        """Write a new thought to the vault and return its identity.

        Content convention: open the body with a bracketed prefix marker,
        e.g. ``[Lesson] Always run engram doctor after install``. The
        prefix names the thought's category and picks its storage
        directory; the 15 canonical prefixes are Lesson, Pattern,
        Decision, Friction, Resolution, Action Item, Parked, Notice,
        Domain, Workflow, Style, Artifact, Session Summary, Meta, and
        Note. Unmarked content is filed as Note.

        Classify at capture via ``metadata.portability``: ``portable``
        may travel anywhere; ``sensitive`` stays out of cross-vault search,
        briefs and bundles unless asked for, and out of team vaults whose
        policy refuses it; ``block`` never leaves this vault, by sync, bundle
        or cross-vault read. When omitted, portability defaults by prefix (Domain
        and Artifact default to sensitive, every other prefix to
        portable). The response echoes the resolved ``prefix``, ``portability``
        and ``source`` so a misclassified capture is visible immediately.

        Identical content is stored once in a primary vault: a repeat returns the
        existing thought with ``deduplicated: true`` (its tags gain the request's
        and a stricter ``portability`` is applied, never a looser one; it keeps its
        stored prefix and source, which the response reports), and a new
        thought's response lists close existing thoughts as ``similar``;
        deduplication is best-effort, not a uniqueness guarantee.

        ``metadata.links`` records typed links from the new thought to thoughts
        already in the vault (``relates_to``, ``resolves``, ``derived_from``); a
        duplicate adds them to the stored thought. A link to an unknown id is an
        error and nothing is written.
        """
        payload = CaptureInput(content=content, metadata=metadata)
        result: CaptureOutput = await capture_thought_handler(
            storage,
            embedder,
            payload=payload,
            default_user=default_user,
            capture_config=capture_config,
            withhold_bodies_for=withheld,
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def search_thoughts(
        query: str,
        k: int = 10,
        filter: Filter | None = None,
        mode: _SearchModeParam = "auto",
        recency_half_life_days: _RecencyHalfLifeParam = None,
        max_chars: _MaxCharsParam = None,
        max_chars_per_result: _MaxCharsPerResultParam = None,
        expand_links: _ExpandLinksParam = False,
    ) -> dict[str, Any]:
        """Search the vault and return the top-k thoughts.

        ``mode`` picks the ranking; ``auto`` is the default:

        - ``auto``: ``hybrid`` when a word in the query looks like an identifier (a flag,
          a digit, an underscore, a dot, slash or colon inside it, or a capital after its
          first letter: ``--no-verify``, ``SQLITE_BUSY``, ``engram.lock``, ``v2``, ``ADR``),
          else ``semantic``. An acronym in a prose question routes it to hybrid; pass
          ``mode="semantic"`` to rank such a question by meaning alone.
        - ``hybrid``: meaning and exact words together, two rankings fused by rank.
        - ``semantic``: meaning only, by cosine similarity of embeddings.
        - ``keyword``: exact words only (identifiers, error codes, flags), by BM25. If the
          query cannot be embedded it still runs, with ``similarity`` 0.0 on every result.

        ``recency_half_life_days`` (hybrid ranking only; with ``auto`` it applies when the
        query routes to hybrid) halves a result's fused score for every that many days
        since the thought was last updated, so newer thoughts rank higher. Each result
        carries ``similarity`` (cosine, in every mode), ``score`` (what the list is ranked
        by) and ``matched_by`` (the rankings that found it). ``search_mode`` in the
        response is the mode that ran: ``hybrid`` or ``semantic`` for an ``auto`` request.

        ``expand_links`` (hybrid ranking only, like recency) considers the thoughts one
        typed link away from the top results, up to ``k // 2``, each at half the score
        of the result it is linked to (or its own fused score when higher) and with
        ``"link"`` added to its ``matched_by``; they pass the same ``filter``. The list
        is cut back to ``k``, so a linked thought appears only when its score beats the
        weakest result kept.

        ``max_chars`` caps the total characters of the result bodies and
        ``max_chars_per_result`` caps any one body, so a large page does not flood your
        context. A shortened body ends with ``" [...]"``; ``truncated_ids`` lists the
        results shortened or left out and ``omitted_for_budget`` counts those left out.
        ``total_found`` still counts every match.

        A result of a tier this server withholds keeps its id and metadata; its ``content``
        reads ``[withheld: portability=<tier>]`` and its id is listed in ``withheld_ids``.
        """
        payload = SearchInput(
            query=query,
            k=k,
            filter=filter,
            mode=mode,
            recency_half_life_days=recency_half_life_days,
            max_chars=max_chars,
            max_chars_per_result=max_chars_per_result,
            expand_links=expand_links,
        )
        result: SearchOutput = await search_thoughts_handler(
            storage, embedder, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def list_thoughts(
        limit: int = 50,
        offset: int = 0,
        filter: Filter | None = None,
        sort: SortOption = "created_at_desc",
        max_chars: _MaxCharsParam = None,
        max_chars_per_result: _MaxCharsPerResultParam = None,
    ) -> dict[str, Any]:
        """Filtered + sorted + paginated list of thoughts.

        ``max_chars`` caps the total characters of the result bodies and
        ``max_chars_per_result`` caps any one body, so a large page does not flood your
        context. A shortened body ends with ``" [...]"``; ``truncated_ids`` lists the
        results shortened or left out and ``omitted_for_budget`` counts those left out.
        ``total_count`` still counts every match. When paging with a budget, advance
        ``offset`` by the number of results returned, not by ``limit``: the results left
        out are the end of the page.

        A result of a tier this server withholds keeps its id and metadata; its ``content``
        reads ``[withheld: portability=<tier>]`` and its id is listed in ``withheld_ids``.
        """
        payload = ListInput(
            limit=limit,
            offset=offset,
            filter=filter,
            sort=sort,
            max_chars=max_chars,
            max_chars_per_result=max_chars_per_result,
        )
        result: ListOutput = await list_thoughts_handler(
            storage, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def thought_stats() -> dict[str, Any]:
        """Aggregate counts and timestamps for the entire vault."""
        result: StatsOutput = await thought_stats_handler(storage, withhold_bodies_for=withheld)
        return result.model_dump(mode="json")

    @mcp.tool
    async def fetch(id: str) -> dict[str, Any]:
        """Lookup a single thought by id. Returns ``thought: null`` if absent.

        A found thought comes with ``links`` (the typed links it records: target ``id``
        and ``type``) and ``backlinks`` (the links other thoughts record to it: source
        ``id`` and ``type``). A thought of a tier this server withholds comes back with
        ``content`` ``[withheld: portability=<tier>]`` and its id in ``withheld_ids``.
        """
        payload = FetchInput(id=UUID(id))
        result: FetchOutput = await fetch_handler(
            storage, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def delete_thought(id: str, confirm: bool) -> dict[str, Any]:
        """Delete a thought permanently from the vault.

        ALWAYS call with ``confirm=False`` first to preview the thought
        (returns prefix, portability, created_at, and the first ~200 chars
        of the body). Show the preview to the user. Only call again with
        ``confirm=True`` after the user has explicitly approved the
        deletion. Deletion removes the markdown file, the SQLite row, and
        the embedding, and enqueues a git commit so the change propagates
        to other machines on the next pull.

        Unknown ids return ``deleted: false`` with a ``"Not found"``
        message (not an error). Each ``delete_thought`` call deletes at
        most one thought; bulk deletion requires N explicit confirmed
        calls.
        """
        payload = DeleteInput(id=UUID(id), confirm=confirm)
        result: DeleteOutput = await delete_thought_handler(
            storage, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def supersede_thought(
        id: str,
        content: str,
        metadata: CaptureInputMetadata | None = None,
    ) -> dict[str, Any]:
        """Replace a stored thought whose fact changed or was wrong.

        Use it when a thought you saved is no longer true (a decision was
        reversed, a number was corrected); use ``capture_thought`` for a new
        fact. ``content`` is the replacement text and becomes a new thought
        that records the id it supersedes. The original is archived, not
        deleted: its file moves to ``archive/`` in the vault, stays in git
        history, and leaves search and listings.

        Omit the ``[Prefix]`` marker and ``metadata.prefix`` to keep the
        original's prefix; ``metadata.tags`` defaults to the original's tags.
        The replacement's ``portability`` is never looser than the original's,
        whatever ``metadata.portability`` asks for; the response reports the
        tier written. Unlike ``capture_thought`` it never deduplicates. The
        replacement keeps the original's typed links, adds ``metadata.links``,
        and takes over the links other thoughts recorded to the original.

        Acts on the primary vault. Unknown or already-archived ids, a
        read-only vault and other vault errors return ``superseded: false``
        with a message (not an error). The message ends "no replacement was
        written" unless the replacement was written but the original could
        not be archived; then ``new_id`` names the live replacement and the
        message says so. An id that was already superseded is named with its
        replacement ("<id> was superseded by <new id>; use that id"). Each call
        replaces one thought.
        """
        payload = SupersedeInput(id=UUID(id), content=content, metadata=metadata)
        result: SupersedeOutput = await supersede_thought_handler(
            storage,
            embedder,
            payload=payload,
            default_user=default_user,
            withhold_bodies_for=withheld,
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def link_thoughts(
        from_id: str,
        to_id: str,
        link_type: _LinkTypeParam = "relates_to",
        remove: _RemoveLinkParam = False,
    ) -> dict[str, Any]:
        """Add (or, with ``remove=True``, remove) a typed link between two thoughts.

        ``link_type`` is ``relates_to`` (default, a plain association),
        ``resolves`` (``from_id`` closes ``to_id``: a Resolution for a Friction)
        or ``derived_from`` (``from_id`` was built from ``to_id``). The link is
        recorded in ``from_id``'s frontmatter and synced like any other change;
        ``fetch`` shows it as a link on ``from_id`` and a backlink on ``to_id``.
        ``list_thoughts`` with ``filter.unresolved: true`` and ``filter.prefix:
        "Friction"`` lists the Frictions no ``resolves`` link closes.

        ``changed`` reports whether anything changed. A link already present, and
        one to remove that is not there, return ``changed: false`` (not an error).
        An unknown id (``Not found``), a self-link (``Refused``) and a read-only
        vault also return ``changed: false`` with a message saying why; an id that
        was superseded is named with its replacement, the id to use instead.
        """
        payload = LinkInput(
            from_id=UUID(from_id), to_id=UUID(to_id), link_type=link_type, remove=remove
        )
        result: LinkOutput = await link_thoughts_handler(
            storage, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=_VERIFY_DOC)
    async def verify_thought(
        id: str,
        refs: _VerifyRefsParam = None,
        sources: _VerifySourcesParam = None,
        recheck_after: _RecheckAfterParam = None,
        recheck_when: _RecheckWhenParam = None,
        status: _StatusParam = None,
    ) -> dict[str, Any]:
        payload = VerifyInput(
            id=UUID(id),
            refs=refs,
            sources=sources,
            recheck_after=recheck_after,
            recheck_when=recheck_when,
            status=status,
        )
        result: VerifyOutput = await verify_thought_handler(
            storage, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def get_context(
        query: _ContextQueryParam = None,
        max_chars: _ContextMaxCharsParam = None,
        include_sensitive: _IncludeSensitiveParam = False,
    ) -> dict[str, Any]:
        """Return a compact brief of the vault to start a session from.

        The brief holds core thoughts (Style, Workflow, Domain), open loops no
        ``resolves`` link closes, recent decisions and lessons, and, when ``query`` is
        given, the thoughts that match it. ``text`` is markdown; ``included_ids`` names
        every thought shown, ``sections`` lists each section's title and ids, and
        ``omitted`` counts candidates the ``max_chars`` budget left out.

        Only portable thoughts are used: ``block`` thoughts are never included, and
        ``sensitive`` thoughts are excluded unless ``include_sensitive`` is set. Leave it
        unset when the brief will reach a hosted model. A tier this server withholds is
        never used. If ``query`` cannot be embedded the brief is still built, matching by
        exact words.
        """
        payload = ContextInput(
            query=query, max_chars=max_chars, include_sensitive=include_sensitive
        )
        result: ContextOutput = await get_context_handler(
            storage,
            embedder,
            payload=payload,
            brief_config=brief_config,
            index_dir=index_dir,
            withhold_bodies_for=withheld,
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=_MEMORY_FILES_DOC)
    async def memory_files(
        command: _MemoryCommandParam,
        path: _MemoryPathParam = None,
        view_range: _MemoryViewRangeParam = None,
        file_text: _MemoryFileTextParam = None,
        old_str: _MemoryOldStrParam = None,
        new_str: _MemoryNewStrParam = None,
        insert_line: _MemoryInsertLineParam = None,
        insert_text: _MemoryInsertTextParam = None,
        old_path: _MemoryOldPathParam = None,
        new_path: _MemoryNewPathParam = None,
    ) -> dict[str, Any]:
        payload = MemoryFilesInput(
            command=command,
            path=path,
            view_range=view_range,
            file_text=file_text,
            old_str=old_str,
            new_str=new_str,
            insert_line=insert_line,
            insert_text=insert_text,
            old_path=old_path,
            new_path=new_path,
        )
        return await _memory_files(storage, embedder, payload, withheld)

    @mcp.tool(description=_SEARCH_COLLECTIONS_DOC)
    async def search_collections(
        query: _CollectionQueryParam,
        collections: _CollectionNamesParam = None,
        k: _CollectionKParam = 10,
    ) -> dict[str, Any]:
        payload = CollectionSearchInput(query=query, collections=collections, k=k)
        return await _search_collections(searchable, payload, withheld, (storage.vault_root,))

    return mcp


def _other_vaults_holding(registry: VaultRegistry, thought_id: UUID) -> list[str]:
    """Names of the mounted vaults, other than the primary, that hold ``thought_id``."""
    primary_name = registry.primary_name()
    return [
        name
        for name, mounted, _role in registry.iter_storages()
        if name != primary_name and mounted.get_by_id(thought_id) is not None
    ]


def build_multivault_server(
    registry: VaultRegistry,
    embedder: EmbeddingProvider,
    deps: HandlerDeps,
    *,
    default_user: str = "engram-user",
    server_name: str = "engram",
) -> FastMCP[Any]:
    """Multi-vault MCP server with routing dispatcher + capture gate.

    Wires the twelve engram tools (``capture_thought``,
    ``search_thoughts``, ``list_thoughts``, ``thought_stats``,
    ``fetch``, ``delete_thought``, ``supersede_thought``, ``link_thoughts``,
    ``verify_thought``, ``get_context``, ``memory_files``, ``search_collections``) to a
    FastMCP server backed by a
    :class:`VaultRegistry`. ``capture_thought``
    consults the per-prefix routing dispatcher when no explicit ``vault:``
    metadata is supplied, then runs the team-vault capture gate
    (read-only refusal + member enrollment + policy refuse-or-pass +
    captured_by stamping) before delegating to the storage layer.

    Clients that omit ``meta.vault`` and run against a config without
    ``auto_route`` see single-vault primary semantics.

    ``deps.config.mcp.withhold_bodies_for`` names the tiers whose text no tool returns, judged
    per thought whatever vault it comes from.
    """
    withheld = tuple(deps.config.mcp.withhold_bodies_for)
    mcp: FastMCP[Any] = FastMCP(server_name, version=__version__)

    @mcp.tool
    async def capture_thought(
        content: str,
        metadata: CaptureInputMetadata | None = None,
    ) -> dict[str, Any]:
        """Capture a thought, routing to the appropriate vault.

        Content convention: open the body with a bracketed prefix marker,
        e.g. ``[Lesson] Always run engram doctor after install``. The
        prefix names the thought's category and picks its storage
        directory; the 15 canonical prefixes are Lesson, Pattern,
        Decision, Friction, Resolution, Action Item, Parked, Notice,
        Domain, Workflow, Style, Artifact, Session Summary, Meta, and
        Note. Unmarked content is filed as Note.

        Classify at capture via ``metadata.portability``: ``portable``
        may travel anywhere; ``sensitive`` stays out of cross-vault search,
        briefs and bundles unless asked for, and out of team vaults whose
        policy refuses it; ``block`` never leaves this vault, by sync, bundle
        or cross-vault read. When omitted, portability defaults by prefix (Domain
        and Artifact default to sensitive, every other prefix to
        portable). The response echoes the resolved ``prefix``, ``portability``
        and ``source`` so a misclassified capture is visible immediately.

        Identical content is stored once in a primary vault: a repeat returns the
        existing thought with ``deduplicated: true`` (its tags gain the request's
        and a stricter ``portability`` is applied, never a looser one; it keeps its
        stored prefix and source, which the response reports), and a new
        thought's response lists close existing thoughts as ``similar``;
        deduplication is best-effort, not a uniqueness guarantee.

        ``metadata.links`` records typed links from the new thought to thoughts
        already in the vault it lands in (``relates_to``, ``resolves``,
        ``derived_from``); a duplicate adds them to the stored thought. A link to
        an id that vault does not hold is an error and nothing is written.

        Routing precedence (see :func:`engram.team.routing.resolve_target_vault`):

        1. ``portability=block`` always lands in primary.
        2. Explicit ``metadata.vault`` arg wins.
        3. If ``auto_route=true`` and a routing rule matches the first
           prefix, the rule's target_vault wins.
        4. Otherwise -> primary.

        For team-write targets, the capture gate verifies member
        enrollment + policy refuse-or-pass + stamps ``captured_by``
        before the write.
        """
        from engram.mcp.tools import resolve_capture_metadata
        from engram.models.thought import Thought
        from engram.team.capture_gate import gate_team_capture
        from engram.team.routing import resolve_target_vault

        meta = metadata
        payload = CaptureInput(content=content, metadata=meta)

        # Build a transient Thought for the routing dispatcher (it only
        # consults portability + content-prefix; the real Thought lands
        # below via the storage facade).
        resolved = resolve_capture_metadata(payload, default_user=default_user)
        from datetime import UTC, datetime
        from uuid import uuid4

        now = datetime.now(tz=UTC)
        probe = Thought(
            id=uuid4(),
            schema_version=1,
            prefix=resolved["prefix"],
            portability=resolved["portability"],
            source=resolved["source"],
            created_at=now,
            updated_at=now,
            fingerprint="0" * 64,
            tags=[],
            vault="probe",
            content=content,
            file_path=Path("probe.md"),
        )

        # Resolve the target vault.
        target_policy_lookup = deps.team_policies if hasattr(deps, "team_policies") else {}
        decision = resolve_target_vault(
            thought=probe,
            explicit_vault=meta.vault if meta is not None else None,
            user_config=_user_config_view_from(deps),
            registry=registry,
            target_policy_lookup=target_policy_lookup,  # type: ignore[arg-type]
        )

        target_storage = registry.get(decision.target_vault)
        if target_storage is None:
            target_storage = registry.primary()
        target_role = registry.role_of(decision.target_vault) or "primary"

        # Run the capture gate (read-only refusal, member enrollment,
        # policy refuse-or-pass, captured_by stamping).
        team_policy = (
            deps.team_policies.get(decision.target_vault)
            if hasattr(deps, "team_policies")
            else None
        )
        team_members = (
            deps.team_members.get(decision.target_vault) if hasattr(deps, "team_members") else None
        )
        gate_team_capture(
            thought=probe,
            role=target_role,
            members=team_members,  # type: ignore[arg-type]
            policy=team_policy,  # type: ignore[arg-type]
            gpg_identity=deps.gpg_identity,  # type: ignore[arg-type]
        )

        captured_by_value = probe.captured_by if target_role == "team-write" else None

        result: CaptureOutput = await capture_thought_handler(
            target_storage,
            embedder,
            payload=payload,
            default_user=default_user,
            captured_by=captured_by_value,
            capture_config=deps.config.capture,
            target_role=target_role,
            withhold_bodies_for=withheld,
        )
        out = result.model_dump(mode="json")
        out["vault_name"] = decision.target_vault
        out["routing_reason"] = decision.reason
        return out

    @mcp.tool
    async def search_thoughts(
        query: str,
        k: int = 10,
        filter: Filter | None = None,
        mode: _SearchModeParam = "auto",
        recency_half_life_days: _RecencyHalfLifeParam = None,
        max_chars: _MaxCharsParam = None,
        max_chars_per_result: _MaxCharsPerResultParam = None,
        expand_links: _ExpandLinksParam = False,
    ) -> dict[str, Any]:
        """Search the vault and return the top-k thoughts.

        ``mode`` picks the ranking; ``auto`` is the default:

        - ``auto``: ``hybrid`` when a word in the query looks like an identifier (a flag,
          a digit, an underscore, a dot, slash or colon inside it, or a capital after its
          first letter: ``--no-verify``, ``SQLITE_BUSY``, ``engram.lock``, ``v2``, ``ADR``),
          else ``semantic``. An acronym in a prose question routes it to hybrid; pass
          ``mode="semantic"`` to rank such a question by meaning alone.
        - ``hybrid``: meaning and exact words together, two rankings fused by rank.
        - ``semantic``: meaning only, by cosine similarity of embeddings.
        - ``keyword``: exact words only (identifiers, error codes, flags), by BM25. If the
          query cannot be embedded it still runs, with ``similarity`` 0.0 on every result.

        ``recency_half_life_days`` (hybrid ranking only; with ``auto`` it applies when the
        query routes to hybrid) halves a result's fused score for every that many days
        since the thought was last updated, so newer thoughts rank higher. Each result
        carries ``similarity`` (cosine, in every mode), ``score`` (what the list is ranked
        by) and ``matched_by`` (the rankings that found it).

        ``expand_links`` (hybrid ranking only, like recency) considers the thoughts one
        typed link away from the top results, up to ``k // 2``, each at half the score
        of the result it is linked to (or its own fused score when higher) and with
        ``"link"`` added to its ``matched_by``; they pass the same ``filter``. The list
        is cut back to ``k``, so a linked thought appears only when its score beats the
        weakest result kept. Each vault expands through its own links only.

        Every response names the mode that ran as ``search_mode``: ``hybrid`` or
        ``semantic`` for an ``auto`` request.

        ``max_chars`` caps the total characters of the result bodies and
        ``max_chars_per_result`` caps any one body, so a large page does not flood your
        context. A shortened body ends with ``" [...]"``; ``truncated_ids`` lists the
        results shortened or left out and ``omitted_for_budget`` counts those left out.
        ``total_found`` still counts every match.

        ``filter.vault == "*"`` opts into multi-vault search; any other
        value (or absence) routes to the primary only, matching
        single-vault client semantics. A multi-vault response merges the
        vaults in the mode's own order (cosine for ``semantic``, fused score
        for ``hybrid``, rank within each vault for ``keyword``), and its
        ``mode_used`` is the aggregator's execution mode (``ATTACH`` or
        ``SEQUENTIAL``), not the search mode.

        A result of a tier this server withholds keeps its id and metadata; its ``content``
        reads ``[withheld: portability=<tier>]`` and its id is listed in ``withheld_ids``.
        """
        f = filter
        wants_multivault = (f is not None and f.vault == "*") or (
            f is not None and isinstance(f.vault, list) and len(f.vault) > 1
        )
        if not wants_multivault:
            payload = SearchInput(
                query=query,
                k=k,
                filter=f,
                mode=mode,
                recency_half_life_days=recency_half_life_days,
                max_chars=max_chars,
                max_chars_per_result=max_chars_per_result,
                expand_links=expand_links,
            )
            result: SearchOutput = await search_thoughts_handler(
                registry.primary(), embedder, payload=payload, withhold_bodies_for=withheld
            )
            return result.model_dump(mode="json")
        # Cross-vault: the aggregator applies the portability gate and the
        # per-vault floor, and the rows are returned as they are.
        from engram.multivault.aggregator import aggregate_search

        # The same model validates the query and the search options here, before any
        # vault is touched. ``k`` keeps its existing cross-vault handling (no 1-100
        # range check), so a cross-vault call that worked before is not refused now.
        checked = SearchInput(
            query=query,
            filter=f,
            mode=mode,
            recency_half_life_days=recency_half_life_days,
            max_chars=max_chars,
            max_chars_per_result=max_chars_per_result,
            expand_links=expand_links,
        )
        try:
            query_emb = embedder.embed(checked.query)
        except EmbeddingError as error:
            tolerate_embedding_failure(checked.mode, error)
            query_emb = []  # no embedding: a keyword search reports similarity 0.0
        agg = aggregate_search(
            registry=registry,
            query_embedding=query_emb,
            k=k,
            filter_=f,
            query_text=checked.query,
            mode=checked.mode,
            recency_half_life_days=checked.recency_half_life_days,
            expand_links=checked.expand_links,
            include_sensitive=False,
            min_per_vault_results=deps.config.aggregator.min_per_vault_results,
            aggregate_timeout_seconds=deps.config.aggregator.aggregate_timeout_seconds,
            force_sequential=deps.config.aggregator.force_sequential,
        )
        result_rows = [r.thought for r in agg.rows]
        kept, truncated_ids, withheld_ids = fit_and_withhold(
            result_rows,
            max_chars=checked.max_chars,
            max_chars_per_result=checked.max_chars_per_result,
            withhold_bodies_for=withheld,
        )
        return {
            "results": [t.model_dump(mode="json") for t in kept],
            "total_found": agg.total_found,
            "degraded_vaults": list(agg.degraded_vaults),
            "mode_used": agg.mode_used.value,
            "search_mode": agg.search_mode,
            "truncated_ids": truncated_ids,
            "omitted_for_budget": len(result_rows) - len(kept),
            "withheld_ids": withheld_ids,
        }

    @mcp.tool
    async def list_thoughts(
        limit: int = 50,
        offset: int = 0,
        filter: Filter | None = None,
        sort: SortOption = "created_at_desc",
        max_chars: _MaxCharsParam = None,
        max_chars_per_result: _MaxCharsPerResultParam = None,
    ) -> dict[str, Any]:
        """Filtered + sorted + paginated list.

        Defaults to the primary vault; explicit vault filter routes to
        the named vault.

        ``max_chars`` caps the total characters of the result bodies and
        ``max_chars_per_result`` caps any one body, so a large page does not flood your
        context. A shortened body ends with ``" [...]"``; ``truncated_ids`` lists the
        results shortened or left out and ``omitted_for_budget`` counts those left out.
        ``total_count`` still counts every match. When paging with a budget, advance
        ``offset`` by the number of results returned, not by ``limit``: the results left
        out are the end of the page.

        A result of a tier this server withholds keeps its id and metadata; its ``content``
        reads ``[withheld: portability=<tier>]`` and its id is listed in ``withheld_ids``.
        """
        f = filter
        target_storage = registry.primary()
        if f is not None and isinstance(f.vault, str) and f.vault != "*":
            named = registry.get(f.vault)
            if named is not None:
                target_storage = named
        payload = ListInput(
            limit=limit,
            offset=offset,
            filter=f,
            sort=sort,
            max_chars=max_chars,
            max_chars_per_result=max_chars_per_result,
        )
        result: ListOutput = await list_thoughts_handler(
            target_storage, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def thought_stats() -> dict[str, Any]:
        """Aggregate counts; targets the primary vault."""
        result: StatsOutput = await thought_stats_handler(
            registry.primary(), withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def fetch(id: str) -> dict[str, Any]:
        """Lookup a single thought by id (primary vault).

        Targets the primary vault; cross-vault id lookup is not
        currently supported (the composite key (vault, id) makes
        single-id ambiguous when the same UUID exists in two vaults
        which can only happen via id collision - already refused at
        bundle import).

        A found thought comes with ``links`` (the typed links it records: target
        ``id`` and ``type``) and ``backlinks`` (the links other thoughts in the
        primary vault record to it: source ``id`` and ``type``). A thought of a tier this
        server withholds comes back with ``content`` ``[withheld: portability=<tier>]`` and
        its id in ``withheld_ids``.
        """
        payload = FetchInput(id=UUID(id))
        result: FetchOutput = await fetch_handler(
            registry.primary(), payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def delete_thought(id: str, confirm: bool) -> dict[str, Any]:
        """Delete a thought permanently from the primary vault.

        ALWAYS call with ``confirm=False`` first to preview the thought
        (returns prefix, portability, created_at, and the first ~200 chars
        of the body). Show the preview to the user. Only call again with
        ``confirm=True`` after the user has explicitly approved the
        deletion. Deletion removes the markdown file, the SQLite row, and
        the embedding, and enqueues a git commit so the change propagates
        to other machines on the next pull.

        Targets the primary vault. Cross-vault delete is not yet
        supported via MCP; operators delete from non-primary vaults via
        ``engram delete --vault <name>``. Each call deletes at most one
        thought.
        """
        payload = DeleteInput(id=UUID(id), confirm=confirm)
        result: DeleteOutput = await delete_thought_handler(
            registry.primary(), payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def supersede_thought(
        id: str,
        content: str,
        metadata: CaptureInputMetadata | None = None,
    ) -> dict[str, Any]:
        """Replace a thought in the primary vault whose fact changed or was wrong.

        Use it when a thought you saved is no longer true (a decision was
        reversed, a number was corrected); use ``capture_thought`` for a new
        fact. ``content`` is the replacement text and becomes a new thought
        that records the id it supersedes. The original is archived, not
        deleted: its file moves to ``archive/`` in the primary vault, stays in
        git history, and leaves search and listings.

        Omit the ``[Prefix]`` marker and ``metadata.prefix`` to keep the
        original's prefix; ``metadata.tags`` defaults to the original's tags.
        The replacement's ``portability`` is never looser than the original's,
        whatever ``metadata.portability`` asks for; the response reports the
        tier written. Unlike ``capture_thought`` it never deduplicates, and
        ``metadata.vault`` is ignored. The replacement keeps the original's typed
        links, adds ``metadata.links``, and takes over the links other thoughts
        recorded to the original.

        Targets the primary vault only. An id held by another mounted vault,
        an unknown or already-archived id, a read-only primary and other vault
        errors return ``superseded: false`` with a message (not an error). The
        message says "no replacement was written" unless the replacement was
        written but the original could not be archived; then ``new_id`` names
        the live replacement and the message says so. An id that was already
        superseded is named with its replacement ("<id> was superseded by <new
        id>; use that id"). Each call replaces one thought.
        """
        primary = registry.primary()
        payload = SupersedeInput(id=UUID(id), content=content, metadata=metadata)
        if primary.get_by_id(payload.id) is None:
            holders = _other_vaults_holding(registry, payload.id)
            if holders:
                missed = SupersedeOutput(
                    superseded=False,
                    id=payload.id,
                    message=(
                        f"Not found: thought {payload.id} is not in the primary vault; it is in "
                        f"vault {holders[0]!r}. supersede_thought acts on the primary vault only; "
                        "no replacement was written."
                    ),
                )
                return missed.model_dump(mode="json")
        result: SupersedeOutput = await supersede_thought_handler(
            primary,
            embedder,
            payload=payload,
            default_user=default_user,
            withhold_bodies_for=withheld,
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def link_thoughts(
        from_id: str,
        to_id: str,
        link_type: _LinkTypeParam = "relates_to",
        remove: _RemoveLinkParam = False,
    ) -> dict[str, Any]:
        """Add (or, with ``remove=True``, remove) a typed link between two thoughts.

        ``link_type`` is ``relates_to`` (default, a plain association),
        ``resolves`` (``from_id`` closes ``to_id``: a Resolution for a Friction)
        or ``derived_from`` (``from_id`` was built from ``to_id``). The link is
        recorded in ``from_id``'s frontmatter and synced like any other change;
        ``fetch`` shows it as a link on ``from_id`` and a backlink on ``to_id``.
        ``list_thoughts`` with ``filter.unresolved: true`` and ``filter.prefix:
        "Friction"`` lists the Frictions no ``resolves`` link closes.

        Acts on the primary vault, and both thoughts must be in it: a link never
        crosses vaults. ``changed`` reports whether anything changed. A link
        already present, and one to remove that is not there, return ``changed:
        false`` (not an error). An unknown id (``Not found``, naming the vault
        that holds it when another mounted vault does, or its replacement when it
        was superseded), a self-link (``Refused``) and a read-only primary also
        return ``changed: false`` with a message.
        """
        primary = registry.primary()
        payload = LinkInput(
            from_id=UUID(from_id), to_id=UUID(to_id), link_type=link_type, remove=remove
        )
        # The target of a removal need not exist, so only the ends that must are checked.
        must_exist = [payload.from_id] if payload.remove else [payload.from_id, payload.to_id]
        for thought_id in must_exist:
            if primary.get_by_id(thought_id) is not None:
                continue
            holders = _other_vaults_holding(registry, thought_id)
            if holders:
                missed = LinkOutput(
                    changed=False,
                    from_id=payload.from_id,
                    to_id=payload.to_id,
                    link_type=payload.link_type,
                    message=(
                        f"Not found: thought {thought_id} is not in the primary vault; it is "
                        f"in vault {holders[0]!r}. link_thoughts acts on the primary vault "
                        "only and a link never crosses vaults; nothing changed."
                    ),
                )
                return missed.model_dump(mode="json")
        result: LinkOutput = await link_thoughts_handler(
            primary, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=_VERIFY_DOC)
    async def verify_thought(
        id: str,
        refs: _VerifyRefsParam = None,
        sources: _VerifySourcesParam = None,
        recheck_after: _RecheckAfterParam = None,
        recheck_when: _RecheckWhenParam = None,
        status: _StatusParam = None,
    ) -> dict[str, Any]:
        payload = VerifyInput(
            id=UUID(id),
            refs=refs,
            sources=sources,
            recheck_after=recheck_after,
            recheck_when=recheck_when,
            status=status,
        )
        primary = registry.primary()
        if primary.get_by_id(payload.id) is None:
            holders = _other_vaults_holding(registry, payload.id)
            if holders:
                missed = VerifyOutput(
                    verified=False,
                    id=payload.id,
                    message=(
                        f"Not found: thought {payload.id} is not in the primary vault; it is "
                        f"in vault {holders[0]!r}. verify_thought acts on the primary vault "
                        "only; nothing changed."
                    ),
                )
                return missed.model_dump(mode="json")
        result: VerifyOutput = await verify_thought_handler(
            primary, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool
    async def get_context(
        query: _ContextQueryParam = None,
        max_chars: _ContextMaxCharsParam = None,
        include_sensitive: _IncludeSensitiveParam = False,
    ) -> dict[str, Any]:
        """Return a compact brief of the vault to start a session from.

        The brief holds core thoughts (Style, Workflow, Domain), open loops no
        ``resolves`` link closes, recent decisions and lessons, and, when ``query`` is
        given, the thoughts that match it. ``text`` is markdown; ``included_ids`` names
        every thought shown, ``sections`` lists each section's title and ids, and
        ``omitted`` counts candidates the ``max_chars`` budget left out.

        Only portable thoughts are used: ``block`` thoughts are never included, and
        ``sensitive`` thoughts are excluded unless ``include_sensitive`` is set. Leave it
        unset when the brief will reach a hosted model. A tier this server withholds is
        never used. If ``query`` cannot be embedded the brief is still built, matching by
        exact words.
        """
        payload = ContextInput(
            query=query, max_chars=max_chars, include_sensitive=include_sensitive
        )
        result: ContextOutput = await get_context_handler(
            registry.primary(),
            embedder,
            payload=payload,
            brief_config=deps.config.brief,
            index_dir=deps.config.index_dir,
            withhold_bodies_for=withheld,
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=_MEMORY_FILES_DOC)
    async def memory_files(
        command: _MemoryCommandParam,
        path: _MemoryPathParam = None,
        view_range: _MemoryViewRangeParam = None,
        file_text: _MemoryFileTextParam = None,
        old_str: _MemoryOldStrParam = None,
        new_str: _MemoryNewStrParam = None,
        insert_line: _MemoryInsertLineParam = None,
        insert_text: _MemoryInsertTextParam = None,
        old_path: _MemoryOldPathParam = None,
        new_path: _MemoryNewPathParam = None,
    ) -> dict[str, Any]:
        payload = MemoryFilesInput(
            command=command,
            path=path,
            view_range=view_range,
            file_text=file_text,
            old_str=old_str,
            new_str=new_str,
            insert_line=insert_line,
            insert_text=insert_text,
            old_path=old_path,
            new_path=new_path,
        )
        return await _memory_files(registry.primary(), embedder, payload, withheld)

    @mcp.tool(description=_SEARCH_COLLECTIONS_DOC)
    async def search_collections(
        query: _CollectionQueryParam,
        collections: _CollectionNamesParam = None,
        k: _CollectionKParam = 10,
    ) -> dict[str, Any]:
        payload = CollectionSearchInput(query=query, collections=collections, k=k)
        served = [
            deps.config.vault_path,
            *deps.config.listed_vault_paths,
            *(mount.path for mount in deps.config.vaults),
        ]
        return await _search_collections(deps.config.collections, payload, withheld, served)

    return mcp


__all__ = ["build_multivault_server", "build_server"]
