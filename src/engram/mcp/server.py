"""FastMCP server wiring.

Two factories:

* :func:`build_server` - single-vault wiring exposing the ten core tools
  (``capture_thought``, ``search_thoughts``, ``list_thoughts``,
  ``thought_stats``, ``fetch``, ``delete_thought``, ``supersede_thought``,
  ``link_thoughts``, ``verify_thought``, ``get_context``), plus ``memory_files``
  and ``search_collections`` when their ``mcp.serve_*`` flags are on.
* :func:`build_multivault_server` - the same tools over a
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
from engram.mcp.descriptions import (
    CAPTURE_DOC,
    CAPTURE_MULTI_NOTE,
    CONTEXT_DOC,
    DELETE_DOC,
    DELETE_MULTI_NOTE,
    FETCH_DOC,
    FETCH_MULTI_NOTE,
    LINK_DOC,
    LINK_MULTI_NOTE,
    LIST_DOC,
    LIST_MULTI_NOTE,
    MEMORY_FILES_DOC,
    SEARCH_COLLECTIONS_DOC,
    SEARCH_DOC,
    SEARCH_MULTI_NOTE,
    STATS_DOC,
    STATS_MULTI_NOTE,
    SUPERSEDE_DOC,
    SUPERSEDE_MULTI_NOTE,
    VERIFY_DOC,
    multi_vault,
)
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
_LinkFromParam = Annotated[str, Field(description=LinkInput.model_fields["from_id"].description)]
_LinkToParam = Annotated[str, Field(description=LinkInput.model_fields["to_id"].description)]
#: ``delete_thought`` and ``supersede_thought`` parameters, described by their input models.
_DeleteIdParam = Annotated[str, Field(description=DeleteInput.model_fields["id"].description)]
_DeleteConfirmParam = Annotated[
    bool, Field(description=DeleteInput.model_fields["confirm"].description)
]
_SupersedeIdParam = Annotated[str, Field(description=SupersedeInput.model_fields["id"].description)]
_SupersedeContentParam = Annotated[
    str, Field(description=SupersedeInput.model_fields["content"].description)
]
#: ``verify_thought`` parameters advertised with the descriptions of the ``VerifyInput`` fields.
_VerifyIdParam = Annotated[str, Field(description=VerifyInput.model_fields["id"].description)]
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
    """Wire the core engram tools to a FastMCP server and return it.

    Single-vault entry point. Multi-vault callers use
    :func:`build_multivault_server`.
    ``capture_config`` tunes ``capture_thought`` deduplication and its ``similar``
    hints; ``brief_config`` tunes the ``get_context`` brief; ``None`` means the defaults for both.
    ``index_dir`` is the vault's index directory, where ``get_context`` counts the harvest
    proposals waiting for review; ``None`` counts none. ``mcp_config`` names the tiers whose
    text no tool returns; ``None`` means the default, which withholds ``block`` alone; its
    ``serve_memory_files`` and ``serve_search_collections`` flags decide whether those two
    tools are registered; both are off by default.
    ``collections`` are the folders ``search_collections`` may search (ADR 014).
    """
    mcp_settings = mcp_config or McpConfig()
    withheld = tuple(mcp_settings.withhold_bodies_for)
    searchable = tuple(collections)
    mcp: FastMCP[Any] = FastMCP(server_name, version=__version__)

    @mcp.tool(description=CAPTURE_DOC)
    async def capture_thought(
        content: str,
        metadata: CaptureInputMetadata | None = None,
    ) -> dict[str, Any]:
        payload = CaptureInput(content=content, metadata=metadata)
        result: CaptureOutput = await capture_thought_handler(
            storage,
            embedder,
            payload=payload,
            default_user=default_user,
            capture_config=capture_config,
            withhold_bodies_for=withheld,
            open_loop_prefixes=(brief_config or BriefConfig()).open_prefixes,
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=SEARCH_DOC)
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

    @mcp.tool(description=LIST_DOC)
    async def list_thoughts(
        limit: int = 50,
        offset: int = 0,
        filter: Filter | None = None,
        sort: SortOption = "created_at_desc",
        max_chars: _MaxCharsParam = None,
        max_chars_per_result: _MaxCharsPerResultParam = None,
    ) -> dict[str, Any]:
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

    @mcp.tool(description=STATS_DOC)
    async def thought_stats() -> dict[str, Any]:
        result: StatsOutput = await thought_stats_handler(storage, withhold_bodies_for=withheld)
        return result.model_dump(mode="json")

    @mcp.tool(description=FETCH_DOC)
    async def fetch(id: str) -> dict[str, Any]:
        payload = FetchInput(id=UUID(id))
        result: FetchOutput = await fetch_handler(
            storage, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=DELETE_DOC)
    async def delete_thought(id: _DeleteIdParam, confirm: _DeleteConfirmParam) -> dict[str, Any]:
        payload = DeleteInput(id=UUID(id), confirm=confirm)
        result: DeleteOutput = await delete_thought_handler(
            storage, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=SUPERSEDE_DOC)
    async def supersede_thought(
        id: _SupersedeIdParam,
        content: _SupersedeContentParam,
        metadata: CaptureInputMetadata | None = None,
    ) -> dict[str, Any]:
        payload = SupersedeInput(id=UUID(id), content=content, metadata=metadata)
        result: SupersedeOutput = await supersede_thought_handler(
            storage,
            embedder,
            payload=payload,
            default_user=default_user,
            withhold_bodies_for=withheld,
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=LINK_DOC)
    async def link_thoughts(
        from_id: _LinkFromParam,
        to_id: _LinkToParam,
        link_type: _LinkTypeParam = "relates_to",
        remove: _RemoveLinkParam = False,
    ) -> dict[str, Any]:
        payload = LinkInput(
            from_id=UUID(from_id), to_id=UUID(to_id), link_type=link_type, remove=remove
        )
        result: LinkOutput = await link_thoughts_handler(
            storage, payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=VERIFY_DOC)
    async def verify_thought(
        id: _VerifyIdParam,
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

    @mcp.tool(description=CONTEXT_DOC)
    async def get_context(
        query: _ContextQueryParam = None,
        max_chars: _ContextMaxCharsParam = None,
        include_sensitive: _IncludeSensitiveParam = False,
    ) -> dict[str, Any]:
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

    if mcp_settings.serve_memory_files:

        @mcp.tool(description=MEMORY_FILES_DOC)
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

    if mcp_settings.serve_search_collections:

        @mcp.tool(description=SEARCH_COLLECTIONS_DOC)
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


def _reaches_another_vault(filter_: Filter | None, registry: VaultRegistry) -> bool:
    """Whether a search leaves the primary: ``"*"``, several names, or one other mounted vault.

    A single name no vault is mounted under stays with the primary, where it filters on the
    vault name each thought was stored with.
    """
    if filter_ is None or filter_.vault is None:
        return False
    if filter_.vault == "*":
        return True
    names = [filter_.vault] if isinstance(filter_.vault, str) else filter_.vault
    if len(names) > 1:
        return True
    return any(registry.get(n) is not None and n != registry.primary_name() for n in names)


def build_multivault_server(
    registry: VaultRegistry,
    embedder: EmbeddingProvider,
    deps: HandlerDeps,
    *,
    default_user: str = "engram-user",
    server_name: str = "engram",
) -> FastMCP[Any]:
    """Multi-vault MCP server with routing dispatcher + capture gate.

    Wires the ten core engram tools (``capture_thought``,
    ``search_thoughts``, ``list_thoughts``, ``thought_stats``,
    ``fetch``, ``delete_thought``, ``supersede_thought``, ``link_thoughts``,
    ``verify_thought``, ``get_context``), plus ``memory_files`` and
    ``search_collections`` when their ``mcp.serve_*`` flags are on, to a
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

    @mcp.tool(description=multi_vault(CAPTURE_DOC, CAPTURE_MULTI_NOTE))
    async def capture_thought(
        content: str,
        metadata: CaptureInputMetadata | None = None,
    ) -> dict[str, Any]:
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
            open_loop_prefixes=deps.config.brief.open_prefixes,
        )
        out = result.model_dump(mode="json")
        out["vault_name"] = decision.target_vault
        out["routing_reason"] = decision.reason
        return out

    @mcp.tool(description=multi_vault(SEARCH_DOC, SEARCH_MULTI_NOTE))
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
        f = filter
        if not _reaches_another_vault(f, registry):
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
        # vault is touched. ``k`` is range-checked for one named vault only: ``"*"`` and
        # several names never were, so a call that worked before is not refused now.
        one_vault = (
            f is not None
            and f.vault != "*"
            and (isinstance(f.vault, str) or len(f.vault or []) == 1)
        )
        checked = SearchInput(
            query=query,
            k=k if one_vault else 10,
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

    @mcp.tool(description=multi_vault(LIST_DOC, LIST_MULTI_NOTE))
    async def list_thoughts(
        limit: int = 50,
        offset: int = 0,
        filter: Filter | None = None,
        sort: SortOption = "created_at_desc",
        max_chars: _MaxCharsParam = None,
        max_chars_per_result: _MaxCharsPerResultParam = None,
    ) -> dict[str, Any]:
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

    @mcp.tool(description=multi_vault(STATS_DOC, STATS_MULTI_NOTE))
    async def thought_stats() -> dict[str, Any]:
        result: StatsOutput = await thought_stats_handler(
            registry.primary(), withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=multi_vault(FETCH_DOC, FETCH_MULTI_NOTE))
    async def fetch(id: str) -> dict[str, Any]:
        payload = FetchInput(id=UUID(id))
        result: FetchOutput = await fetch_handler(
            registry.primary(), payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=multi_vault(DELETE_DOC, DELETE_MULTI_NOTE))
    async def delete_thought(id: _DeleteIdParam, confirm: _DeleteConfirmParam) -> dict[str, Any]:
        payload = DeleteInput(id=UUID(id), confirm=confirm)
        result: DeleteOutput = await delete_thought_handler(
            registry.primary(), payload=payload, withhold_bodies_for=withheld
        )
        return result.model_dump(mode="json")

    @mcp.tool(description=multi_vault(SUPERSEDE_DOC, SUPERSEDE_MULTI_NOTE))
    async def supersede_thought(
        id: _SupersedeIdParam,
        content: _SupersedeContentParam,
        metadata: CaptureInputMetadata | None = None,
    ) -> dict[str, Any]:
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

    @mcp.tool(description=multi_vault(LINK_DOC, LINK_MULTI_NOTE))
    async def link_thoughts(
        from_id: _LinkFromParam,
        to_id: _LinkToParam,
        link_type: _LinkTypeParam = "relates_to",
        remove: _RemoveLinkParam = False,
    ) -> dict[str, Any]:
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

    @mcp.tool(description=VERIFY_DOC)
    async def verify_thought(
        id: _VerifyIdParam,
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

    @mcp.tool(description=CONTEXT_DOC)
    async def get_context(
        query: _ContextQueryParam = None,
        max_chars: _ContextMaxCharsParam = None,
        include_sensitive: _IncludeSensitiveParam = False,
    ) -> dict[str, Any]:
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

    if deps.config.mcp.serve_memory_files:

        @mcp.tool(description=MEMORY_FILES_DOC)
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

    if deps.config.mcp.serve_search_collections:

        @mcp.tool(description=SEARCH_COLLECTIONS_DOC)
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
