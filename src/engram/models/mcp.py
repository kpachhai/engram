"""MCP tool I/O Pydantic models: the wire contract for every MCP tool.

Each core tool has an Output model and, when it takes arguments, a paired Input
model. Inputs use ``extra="forbid"`` so unknown fields surface as clear
validation errors; outputs use ``extra="ignore"`` so the tool implementation
can pass extra context internally without polluting the wire format.

API stability: these shapes are stable within a major version. Only
non-breaking additions are permitted (new optional fields, new tools, new
optional filter dimensions).
Breaking changes warrant a new major version.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from engram.config.models import MAX_BRIEF_MAX_CHARS, MIN_BRIEF_MAX_CHARS
from engram.models.entities import MAX_ENTITIES, MAX_ENTITY_CHARS
from engram.models.frontmatter import LinkType, Portability, ThoughtLink
from engram.models.provenance import (
    MAX_RECHECK_WHEN_CHARS,
    MAX_REF_CHARS,
    MAX_SOURCES,
    DecisionStatus,
    Freshness,
    RecordedSource,
    SourceInput,
)
from engram.models.thought import Thought, ThoughtWithSimilarity

#: One entity name as a client sends it: what the thought is about, in a few words.
EntityName = Annotated[str, Field(min_length=1, max_length=MAX_ENTITY_CHARS)]


def _named(name: str) -> str:
    """Refuse a filter name that is only whitespace: it names no entity and would match none."""
    if not name.strip():
        msg = "an entity name needs at least one character that is not whitespace"
        raise ValueError(msg)
    return name


#: The entity a filter asks for. Unlike a capture, which drops a blank name and keeps the rest,
#: a filter has nothing else to fall back on, so a blank name is refused rather than silently
#: returning no thoughts.
EntityFilterName = Annotated[EntityName, AfterValidator(_named)]

#: Sort options for ``list_thoughts``.
SortOption = Literal["created_at_desc", "created_at_asc", "updated_at_desc"]

#: How ``search_thoughts`` ranks: ``semantic`` by vector similarity, ``keyword`` by BM25 over
#: the thought text, ``hybrid`` by fusing the two rankings, and ``auto`` by routing each query
#: to ``hybrid`` when a word in it looks like an identifier and to ``semantic`` otherwise.
SearchMode = Literal["auto", "hybrid", "semantic", "keyword"]

#: The mode a search actually runs: an ``auto`` request resolves to one of these.
ResolvedSearchMode = Literal["hybrid", "semantic", "keyword"]

#: Smallest accepted character budgets for ``search_thoughts`` and ``list_thoughts``. The
#: input models, the tool parameters and the advertised descriptions all read these.
MIN_MAX_CHARS = 200
MIN_MAX_CHARS_PER_RESULT = 50

#: Advertised descriptions of the character-budget inputs ``search_thoughts`` and
#: ``list_thoughts`` share.
_MAX_CHARS_DESCRIPTION = (
    "Cap on the total characters of thought bodies (the 'content' of every result "
    "together) so a large page does not flood your context. Results keep their rank order; "
    "a body that crosses the cap is shortened and ends with ' [...]', and results after it "
    "are left out. The first result is always returned. 'truncated_ids' lists the shortened "
    "and left-out ids and 'omitted_for_budget' counts those left out. When paging "
    "'list_thoughts' with a budget, advance 'offset' by the number of results returned, not by "
    f"'limit', because the results left out are the end of the page. Minimum {MIN_MAX_CHARS}; "
    "omit for no cap."
)
_MAX_CHARS_PER_RESULT_DESCRIPTION = (
    "Cap on the characters of any one thought body, applied before max_chars: a longer body "
    "is shortened to this length, ' [...]' included, and its id is listed in 'truncated_ids'. "
    f"Minimum {MIN_MAX_CHARS_PER_RESULT}; omit for no cap."
)


class Filter(BaseModel):
    """Filter clause used by ``search_thoughts`` and ``list_thoughts``.

    For multi-value fields, list-form means OR-within-field; the overall filter
    is AND-across-fields. ``tags`` semantics: match if any listed tag is present
    on the thought. Empty list and absence are treated identically.
    """

    model_config = ConfigDict(extra="forbid")

    prefix: str | list[str] | None = Field(
        default=None,
        description=(
            "Match thoughts carrying this prefix (or any of the listed "
            "prefixes), e.g. 'Lesson' or ['Decision', 'Friction']."
        ),
    )
    portability: Portability | list[Portability] | None = Field(
        default=None,
        description=(
            "Match by privacy classification: 'portable', 'sensitive', or "
            "'block' (or a list of them)."
        ),
    )
    source: str | list[str] | None = Field(
        default=None,
        description="Match by the source attribution stamped at capture time.",
    )
    tags: list[str] | None = Field(
        default=None,
        description="Match if ANY listed tag is present on the thought.",
    )
    vault: str | list[str] | None = Field(
        default=None,
        description=(
            "Vault name(s) to target; absence means the primary vault. Under "
            "multi-vault serving, a single name routes search_thoughts and "
            "list_thoughts to that vault; search_thoughts also takes a list of "
            "names, or '*' for every mounted vault."
        ),
    )
    created_after: datetime | None = Field(
        default=None,
        description="Only thoughts created strictly after this timestamp.",
    )
    created_before: datetime | None = Field(
        default=None,
        description="Only thoughts created strictly before this timestamp.",
    )
    unresolved: bool | None = Field(
        default=None,
        description=(
            "True: only thoughts no other thought resolves (no incoming 'resolves' link), "
            "e.g. with prefix 'Friction' the Frictions that have no Resolution yet. False: "
            "only thoughts something resolves. Omit for both."
        ),
    )
    entity: EntityFilterName | None = Field(
        default=None,
        description=(
            "Only thoughts that name this entity (a person, project, place or thing) in "
            "their 'entities'. Case and spacing do not matter."
        ),
    )


class CaptureInputMetadata(BaseModel):
    """Optional metadata override for ``capture_thought``.

    The ``vault`` field selects an explicit cross-vault routing target.
    Clients that omit this field land in the primary vault by default.
    """

    model_config = ConfigDict(extra="forbid")

    prefix: str | None = Field(
        default=None,
        description=(
            "Explicit prefix override. Omit to parse the prefix from a "
            "leading [Prefix] marker in content, falling back to 'Note'. "
            "Canonical prefixes: Lesson, Pattern, Decision, Friction, "
            "Resolution, Action Item, Parked, Notice, Domain, Workflow, "
            "Style, Artifact, Session Summary, Meta, Note. Non-canonical "
            "values are accepted but land outside the standard taxonomy."
        ),
    )
    portability: Portability | None = Field(
        default=None,
        description=(
            "Privacy classification stamped into the thought's frontmatter. "
            "'portable': may travel anywhere. 'sensitive': stays out of "
            "cross-vault search, briefs and bundles unless asked for. "
            "'block': never leaves this vault and always lands in the "
            "primary vault. Omitted: defaults by prefix (Domain and "
            "Artifact default to sensitive, every other prefix to portable)."
        ),
    )
    source: str | None = Field(
        default=None,
        description=(
            "Attribution recorded in frontmatter. Omit to use the server's configured default_user."
        ),
    )
    tags: list[str] | None = Field(
        default=None,
        description="Freeform tags stored in frontmatter; filterable in search/list.",
    )
    #: Explicit target-vault alias. None means "no preference"
    #: (routing rules fire if ``auto_route: true``; otherwise lands in
    #: primary). Explicit always wins over rules.
    vault: str | None = Field(
        default=None,
        description=(
            "Explicit target-vault name. Omit for no preference: routing "
            "rules fire when auto_route is enabled, otherwise the capture "
            "lands in the primary vault. Explicit always wins over rules."
        ),
    )
    links: list[ThoughtLink] | None = Field(
        default=None,
        description=(
            "Typed links from this thought to thoughts already in the vault it lands in: "
            "each {'to': <id>, 'type': 'relates_to' | 'resolves' | 'derived_from'}. Every "
            "target must exist in that vault, or nothing is written. Stored in frontmatter; "
            "on a duplicate capture they are added to the stored thought."
        ),
    )
    sources: list[SourceInput] | None = Field(
        default=None,
        max_length=MAX_SOURCES,
        description=(
            "What the claim rests on: each {'ref', 'kind': 'url' | 'file' | 'transcript' | "
            "'thought', 'checked_at'?, 'quote'?}. 'checked_at' defaults to now. On a "
            "duplicate capture they are added to the stored thought."
        ),
    )
    recheck_after: date | None = Field(
        default=None,
        description="A date (YYYY-MM-DD) from which the claim is due to be checked again.",
    )
    recheck_when: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_RECHECK_WHEN_CHARS,
        description="A condition for checking the claim again, in words.",
    )
    status: DecisionStatus | None = Field(
        default=None,
        description="Decision thoughts only: 'active', 'superseded' or 'revisit'.",
    )
    entities: list[EntityName] | None = Field(
        default=None,
        max_length=MAX_ENTITIES,
        description=(
            "The people, projects, places or things the thought is about, by name, e.g. "
            "['Ada Lovelace', 'Analytical Engine']. engram does not work these out itself; "
            "name them so 'filter.entity' can find the thought later. Two names that differ "
            "only in case or spacing are one entity. Stored in frontmatter; on a duplicate "
            "capture they are added to the stored thought."
        ),
    )


class CaptureInput(BaseModel):
    """Input to ``capture_thought``."""

    model_config = ConfigDict(extra="forbid")

    content: str
    metadata: CaptureInputMetadata | None = None


class SimilarThought(BaseModel):
    """An existing thought close to a new capture, reported so a duplicate can be spotted.

    ``similarity`` is the cosine similarity between the two texts' embeddings. ``preview``
    is the first 120 characters of the thought and is ``None`` for ``block`` thoughts,
    whose text is never shown, and for thoughts of a tier ``mcp.withhold_bodies_for`` withholds.
    """

    model_config = ConfigDict(extra="ignore")

    id: UUID
    similarity: float
    prefix: str
    preview: str | None = None


class ResolveCandidate(BaseModel):
    """An open loop a new ``[Resolution]`` capture may close.

    ``prefix`` is the loop's prefix. ``preview`` follows the rule of
    :attr:`SimilarThought.preview`: ``None`` for ``block`` thoughts and for thoughts of a
    tier ``mcp.withhold_bodies_for`` withholds.
    """

    model_config = ConfigDict(extra="ignore")

    id: UUID
    prefix: str
    preview: str | None = None


class CaptureOutput(BaseModel):
    """Output of ``capture_thought``: the freshly captured thought's identity.

    ``index_state`` was an additive field: clients that
    ignore the field continue to work, clients that read it get a real-time
    signal when the SQLite index write failed. ``"ok"`` means the row was
    inserted; ``"failed"`` means the markdown is on disk but the index row
    is absent and the thought won't appear in search/list until
    ``engram reindex`` runs. The markdown source-of-truth is always
    preserved either way.

    ``prefix``, ``portability`` and ``source`` are additive on the same terms: they echo
    the values resolved at capture (explicit metadata, the content's own ``[Marker]``, or
    the per-prefix / default_user fallbacks) so the calling agent can see a misclassified
    or mis-attributed capture immediately, before the stamp becomes permanent history.
    ``None`` only when a server does not report them.

    ``deduplicated``, ``portability_tightened`` and ``similar`` are additive on the same
    terms. ``deduplicated`` means the vault already held this exact content: no new file
    was written and the fields above describe the stored thought, whose ``tags`` gained the
    request's. A duplicate keeps its stored prefix and source even when the request names
    others. ``portability_tightened`` means the stored thought's tier became stricter, in
    its markdown or its index, because of this capture (an explicit tier in the request,
    the default tier of its prefix, or a stricter tier already in the other copy); a
    duplicate never loosens a tier.
    ``similar`` lists up to a few existing thoughts close in meaning to a newly written
    thought, best match first; it is empty for a duplicate.
    ``resolve_candidates`` is additive on the same terms: for a new ``[Resolution]`` thought
    with no ``resolves`` link it lists the open loops in the same vault that nothing resolves
    yet, closest first; it is empty otherwise.
    """

    model_config = ConfigDict(extra="ignore")

    id: UUID
    file_path: str
    fingerprint: str
    index_state: Literal["ok", "failed"] = "ok"
    portability: Portability | None = None
    source: str | None = None
    prefix: str | None = None
    deduplicated: bool = False
    portability_tightened: bool = False
    similar: list[SimilarThought] = Field(default_factory=list)
    resolve_candidates: list[ResolveCandidate] = Field(default_factory=list)


class SearchInput(BaseModel):
    """Input to ``search_thoughts``.

    ``query`` must be valid text: a lone surrogate code point (U+D800-U+DFFF) cannot be
    encoded as UTF-8, and pydantic rejects it as a ``string_unicode`` error on ``query``.
    """

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1)
    k: int = Field(default=10, ge=1, le=100)
    filter: Filter | None = None
    mode: SearchMode = Field(
        default="auto",
        description=(
            "'auto' (default) runs 'hybrid' when a word in the query looks like an identifier "
            "(a command-line flag, a digit, an underscore, a dot, slash or colon inside it, or "
            "a capital after its first letter) and 'semantic' otherwise; 'hybrid' fuses meaning "
            "and exact words; "
            "'semantic' ranks by meaning alone; 'keyword' ranks by exact words alone."
        ),
    )
    recency_half_life_days: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Hybrid ranking only: halve a result's fused score for every this many days since "
            "the thought was last updated, so newer thoughts rank higher. Accepted with "
            "'hybrid', and with 'auto', where it applies only when the query routes to hybrid."
        ),
    )
    expand_links: bool = Field(
        default=False,
        description=(
            "Hybrid ranking only: consider the thoughts one link away (either direction) "
            "from the top results, up to k // 2 of them. Each is scored at half the score of "
            "the result it is linked to, or at its own fused score when that is higher, and "
            "'link' is added to its matched_by; they must pass the same filter. The list is "
            "then cut back to k, so a linked thought appears only when its score beats the "
            "weakest result kept. Accepted with 'hybrid', and with 'auto', where it applies "
            "only when the query routes to hybrid."
        ),
    )
    max_chars: int | None = Field(
        default=None, ge=MIN_MAX_CHARS, description=_MAX_CHARS_DESCRIPTION
    )
    max_chars_per_result: int | None = Field(
        default=None, ge=MIN_MAX_CHARS_PER_RESULT, description=_MAX_CHARS_PER_RESULT_DESCRIPTION
    )

    @model_validator(mode="after")
    def _recency_needs_hybrid(self) -> SearchInput:
        if self.recency_half_life_days is not None and self.mode not in ("auto", "hybrid"):
            msg = (
                "recency_half_life_days applies to mode 'hybrid' (or 'auto' when it routes "
                f"to hybrid) only, not {self.mode!r}"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _expand_links_needs_hybrid(self) -> SearchInput:
        if self.expand_links and self.mode not in ("auto", "hybrid"):
            msg = (
                "expand_links applies to mode 'hybrid' (or 'auto' when it routes to hybrid) "
                f"only, not {self.mode!r}"
            )
            raise ValueError(msg)
        return self


class SearchOutput(BaseModel):
    """Output of ``search_thoughts``.

    ``search_mode`` is the search mode that ranked ``results``: for an ``auto`` request, the
    mode it resolved to (``hybrid`` or ``semantic``). ``None`` only when a server from before
    search modes omits it.

    ``truncated_ids`` and ``omitted_for_budget`` report a character budget: the ids of the
    results whose body was shortened or that were left out, in rank order, and how many were
    left out. ``total_found`` still counts every match. Both are empty when no budget was
    set, and when a server from before budgets omits them.

    ``withheld_ids`` lists, in result order, the results of a tier ``mcp.withhold_bodies_for``
    withholds: each keeps its id and metadata, and its ``content`` reads
    ``[withheld: portability=<tier>]``. The budget is applied to the real bodies first, so a
    result can be in both lists. Empty when nothing is withheld, and when a server from before
    withholding omits it.
    """

    model_config = ConfigDict(extra="ignore")

    results: list[ThoughtWithSimilarity]
    total_found: int
    search_mode: ResolvedSearchMode | None = None
    truncated_ids: list[str] = Field(default_factory=list)
    omitted_for_budget: int = 0
    withheld_ids: list[str] = Field(default_factory=list)


class ListInput(BaseModel):
    """Input to ``list_thoughts``."""

    model_config = ConfigDict(extra="forbid")

    limit: int = Field(default=50, ge=0, le=500)
    offset: int = Field(default=0, ge=0)
    filter: Filter | None = None
    sort: SortOption = "created_at_desc"
    max_chars: int | None = Field(
        default=None, ge=MIN_MAX_CHARS, description=_MAX_CHARS_DESCRIPTION
    )
    max_chars_per_result: int | None = Field(
        default=None, ge=MIN_MAX_CHARS_PER_RESULT, description=_MAX_CHARS_PER_RESULT_DESCRIPTION
    )


class ListOutput(BaseModel):
    """Output of ``list_thoughts``.

    ``truncated_ids`` and ``omitted_for_budget`` report a character budget, and
    ``withheld_ids`` the results whose text is withheld, as they do on :class:`SearchOutput`;
    ``total_count`` still counts every match.
    """

    model_config = ConfigDict(extra="ignore")

    results: list[Thought]
    total_count: int
    truncated_ids: list[str] = Field(default_factory=list)
    omitted_for_budget: int = 0
    withheld_ids: list[str] = Field(default_factory=list)


class PortabilityCounts(BaseModel):
    """Strict shape of the ``by_portability`` field in ``thought_stats``."""

    model_config = ConfigDict(extra="forbid")

    portable: int = 0
    sensitive: int = 0
    block: int = 0


class StatsOutput(BaseModel):
    """Output of ``thought_stats``."""

    model_config = ConfigDict(extra="ignore")

    total_count: int
    by_prefix: dict[str, int] = Field(default_factory=dict)
    by_portability: PortabilityCounts = Field(default_factory=PortabilityCounts)
    by_source: dict[str, int] = Field(default_factory=dict)
    by_vault: dict[str, int] = Field(default_factory=dict)
    #: How many thoughts name each entity, most named first, at most 100 entities; thoughts
    #: of a tier ``mcp.withhold_bodies_for`` withholds are not counted.
    by_entity: dict[str, int] = Field(default_factory=dict)
    oldest: datetime | None = None
    newest: datetime | None = None
    index_size_bytes: int = 0
    vault_paths: list[str] = Field(default_factory=list)


class FetchInput(BaseModel):
    """Input to ``fetch``."""

    model_config = ConfigDict(extra="forbid")

    id: UUID


class ThoughtLinkRef(BaseModel):
    """One end of a typed link as ``fetch`` reports it: the other thought's id and the type."""

    model_config = ConfigDict(extra="ignore")

    id: UUID
    #: Read from the index, which holds rows for the known types only (a type a later
    #: release writes stays in the frontmatter), so the literal always fits.
    type: LinkType


class FetchOutput(BaseModel):
    """Output of ``fetch``: the thought, or ``None`` if not found.

    ``links`` are the typed links the thought records (``id`` is the target, which may have
    been deleted since); ``backlinks`` are the links other thoughts in its vault record to
    it (``id`` is the source). Both are empty when the thought is not found, and when a
    server from before links omits them.

    ``withheld_ids`` holds the thought's id when ``mcp.withhold_bodies_for`` withholds its
    tier; its ``content`` then reads ``[withheld: portability=<tier>]``.
    """

    model_config = ConfigDict(extra="ignore")

    thought: Thought | None = None
    links: list[ThoughtLinkRef] = Field(default_factory=list)
    backlinks: list[ThoughtLinkRef] = Field(default_factory=list)
    withheld_ids: list[str] = Field(default_factory=list)


class DeleteInput(BaseModel):
    """Input to ``delete_thought``.

    ``confirm`` has no default: callers MUST explicitly pass either
    ``False`` (preview) or ``True`` (commit). Forgetting the parameter
    surfaces as a validation error rather than a silent destructive
    default. AI clients are expected to call once with ``confirm=False``
    to obtain a preview, show it to the user, and only call again with
    ``confirm=True`` after explicit user approval.
    """

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(..., description="UUID of the thought to delete.")
    confirm: bool = Field(
        ...,
        description=(
            "Set False for a dry-run preview. Set True only after the user "
            "has explicitly approved the deletion shown in the preview "
            "response."
        ),
    )


class DeleteOutput(BaseModel):
    """Output of ``delete_thought``.

    ``deleted=False`` covers two cases: ``confirm=False`` dry-run preview
    (``body_preview`` populated) and ``not found`` (``body_preview`` absent,
    ``message`` reports the not-found condition). In a preview of a thought whose tier
    ``mcp.withhold_bodies_for`` withholds, ``body_preview`` is null.
    """

    model_config = ConfigDict(extra="ignore")

    deleted: bool
    id: UUID
    prefix: str | None = None
    portability: Portability | None = None
    created_at: datetime | None = None
    body_preview: str | None = None
    message: str


class SupersedeInput(BaseModel):
    """Input to ``supersede_thought``.

    ``metadata`` is the same override block ``capture_thought`` takes. Its ``vault`` field is
    not used: the tool acts on the primary vault.
    """

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(..., description="UUID of the thought whose fact changed.")
    content: str = Field(
        ...,
        min_length=1,
        description=(
            "The replacement text. Omit a leading [Prefix] marker to keep the original's prefix."
        ),
    )
    metadata: CaptureInputMetadata | None = None


class SupersedeOutput(BaseModel):
    """Output of ``supersede_thought``.

    ``superseded=False`` means the original was not archived and ``message`` says why (the id
    is not in the primary vault, the vault is read-only, and so on) and whether a replacement
    was written. Nothing is written except in one case: when ``new_id`` is set, the
    replacement was written and is live but the original could not be archived. On success
    ``id`` is the original, now archived, and ``new_id`` is its replacement. ``file_path`` is
    the replacement's path relative to the thoughts directory; ``archived_path`` is the
    original's new path relative to the vault root (under ``archive/``). ``portability`` is
    the tier written to the replacement: never looser than the original's.
    """

    model_config = ConfigDict(extra="ignore")

    superseded: bool
    id: UUID
    new_id: UUID | None = None
    file_path: str | None = None
    archived_path: str | None = None
    portability: Portability | None = None
    message: str


class LinkInput(BaseModel):
    """Input to ``link_thoughts``: add (or, with ``remove``, remove) one typed link."""

    model_config = ConfigDict(extra="forbid")

    from_id: UUID = Field(
        ..., description="The thought the link starts from; its frontmatter records the link."
    )
    to_id: UUID = Field(..., description="The thought linked to, in the same vault.")
    link_type: LinkType = Field(
        default="relates_to",
        description=(
            "'relates_to' (default) for a plain association, 'resolves' when from_id closes "
            "to_id (a Resolution for a Friction), 'derived_from' when from_id was built from "
            "to_id."
        ),
    )
    remove: bool = Field(default=False, description="True removes the link instead of adding it.")


class LinkOutput(BaseModel):
    """Output of ``link_thoughts``.

    ``changed`` is True when the link was added or removed. False covers a link already
    present, a link to remove that is not there (both successes that changed nothing) and a
    refusal (an unknown id, an id in another vault, a self-link, a read-only vault);
    ``message`` says which.
    """

    model_config = ConfigDict(extra="ignore")

    changed: bool
    from_id: UUID
    to_id: UUID
    #: Echoes the request, which ``LinkInput`` limits to the known types.
    link_type: LinkType
    message: str


class VerifyInput(BaseModel):
    """Input to ``verify_thought``: record that a thought's evidence was checked."""

    model_config = ConfigDict(extra="forbid")

    id: UUID = Field(..., description="UUID of the thought whose evidence was checked.")
    refs: list[str] | None = Field(
        default=None,
        max_length=MAX_SOURCES,
        description=(
            "The recorded sources that were checked, by ref. Omit for all of them. A ref the "
            "thought does not record is refused."
        ),
    )
    sources: list[SourceInput] | None = Field(
        default=None,
        max_length=MAX_SOURCES,
        description="Sources to add, checked now unless 'checked_at' says otherwise.",
    )
    recheck_after: date | None = Field(
        default=None,
        description=(
            "The next date to check again. Omitted, a date already reached is cleared and a "
            "later one kept."
        ),
    )
    recheck_when: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_RECHECK_WHEN_CHARS,
        description="A condition for checking again, in words; replaces the recorded one.",
    )
    status: DecisionStatus | None = Field(
        default=None, description="Decision thoughts only: 'active', 'superseded' or 'revisit'."
    )

    @model_validator(mode="after")
    def _refs_are_short(self) -> VerifyInput:
        for ref in self.refs or []:
            if not ref or len(ref) > MAX_REF_CHARS:
                msg = f"each ref is 1 to {MAX_REF_CHARS} characters"
                raise ValueError(msg)
        return self


class VerifyOutput(BaseModel):
    """Output of ``verify_thought``.

    ``verified`` is False on a refusal (an unknown id, a ref the thought does not record,
    ``status`` on a thought that is not a Decision, nothing to verify, a read-only vault);
    ``message`` says which, and nothing was written. On success ``checked`` lists the refs
    now carrying a fresh ``checked_at`` and the remaining fields are the thought's
    provenance after the write.
    """

    model_config = ConfigDict(extra="ignore")

    verified: bool
    id: UUID
    message: str
    checked: list[str] = Field(default_factory=list)
    sources: list[RecordedSource] | None = None
    recheck_after: date | None = None
    recheck_when: str | None = None
    status: str | None = None
    freshness: Freshness | None = None


class ContextInput(BaseModel):
    """Input to ``get_context``: the session brief, optionally steered by a query."""

    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(
        default=None,
        description="What the session is about; adds a Relevant section of matching thoughts.",
    )
    max_chars: int | None = Field(
        default=None,
        ge=MIN_BRIEF_MAX_CHARS,
        le=MAX_BRIEF_MAX_CHARS,
        description="Character budget for the whole brief; omitted uses the configured budget.",
    )
    include_sensitive: bool = Field(
        default=False,
        description=(
            "True also draws on sensitive thoughts; block thoughts are never included. "
            "Leave False unless the brief stays on this machine."
        ),
    )


class ContextOutput(BaseModel):
    """Output of ``get_context``: the brief and what it holds."""

    model_config = ConfigDict(extra="ignore")

    text: str
    included_ids: list[str]
    omitted: int
    #: One ``{"title": str, "ids": list[str]}`` per section, in render order.
    sections: list[dict[str, Any]]


#: The commands ``memory_files`` runs, in the order its schema lists them.
MemoryFileCommand = Literal["view", "create", "str_replace", "insert", "delete", "rename"]


class MemoryFilesInput(BaseModel):
    """Input to ``memory_files``: one command over the ``/memories`` file tree.

    Each command reads only its own arguments: ``view`` takes ``path`` and ``view_range``;
    ``create`` takes ``path`` and ``file_text``; ``str_replace`` takes ``path``,
    ``old_str`` and ``new_str``; ``insert`` takes ``path``, ``insert_line`` and
    ``insert_text``; ``delete`` takes ``path``; ``rename`` takes ``old_path`` and
    ``new_path``. A missing argument comes back as an error result naming it.
    """

    model_config = ConfigDict(extra="forbid")

    command: MemoryFileCommand = Field(
        description=(
            "view, create, str_replace, insert, delete or rename; each reads only its own "
            "arguments."
        ),
    )
    path: str | None = Field(
        default=None,
        description=(
            "A path under /memories, such as /memories/notes.md; /memories itself is the "
            "root directory. Every command but rename."
        ),
    )
    view_range: list[int] | None = Field(
        default=None,
        description=(
            "view: [first, last] line numbers to show, counting from 1; -1 as last reads "
            "to the end."
        ),
    )
    file_text: str | None = Field(
        default=None, description="create: the whole text of the file; replaces any text it had."
    )
    old_str: str | None = Field(
        default=None,
        description="str_replace: text that must occur exactly once in the file.",
    )
    new_str: str | None = Field(
        default=None, description="str_replace: the text that replaces it; omitted removes it."
    )
    insert_line: int | None = Field(
        default=None,
        ge=0,
        description="insert: the line to insert after; 0 inserts before the first line.",
    )
    insert_text: str | None = Field(default=None, description="insert: the text to insert.")
    old_path: str | None = Field(default=None, description="rename: the file or directory to move.")
    new_path: str | None = Field(
        default=None, description="rename: where it goes; nothing may be there already."
    )


class MemoryFilesOutput(BaseModel):
    """Output of ``memory_files``: what the model should read, and whether it is a refusal."""

    model_config = ConfigDict(extra="ignore")

    text: str
    is_error: bool = False


#: Most hits ``search_collections`` returns in one answer.
MAX_COLLECTION_HITS = 50


class CollectionSearchInput(BaseModel):
    """Input to ``search_collections``: a keyword query over folders engram does not own."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(
        min_length=1,
        max_length=1000,
        description=(
            "Words to find. Matched by keyword (BM25), not by meaning: name the terms the "
            "text would contain."
        ),
    )
    collections: list[str] | None = Field(
        default=None,
        min_length=1,
        description="Names of the collections to search; omitted searches every one.",
    )
    k: int = Field(default=10, ge=1, le=MAX_COLLECTION_HITS, description="Most hits to return.")


class CollectionHit(BaseModel):
    """One chunk of one file in a collection. Not a thought: it has no id and is never stored.

    ``text`` and ``heading`` are withheld, like a thought's content, when the collection's
    portability tier is in ``mcp.withhold_bodies_for``; the location is always given.
    """

    model_config = ConfigDict(extra="ignore")

    collection: str
    #: The file's path inside the collection, ``/``-separated, never absolute.
    path: str
    heading: str | None = None
    line_start: int
    line_end: int
    text: str
    #: The collection's descriptions of the prefixes this path sits under, widest first.
    contexts: list[str] = Field(default_factory=list)
    portability: Portability
    withheld: bool = False
    #: BM25 within this hit's collection; higher is better. Not comparable across collections.
    score: float


class CollectionStatus(BaseModel):
    """What one searched collection's index holds, or why it could not be searched."""

    model_config = ConfigDict(extra="ignore")

    name: str
    portability: Portability
    indexed_at: datetime | None = None
    files: int = 0
    chunks: int = 0
    #: Why this collection returned nothing it could have returned; ``None`` when it was searched.
    problem: str | None = None


class CollectionSearchOutput(BaseModel):
    """Output of ``search_collections``: hits best first, and the state of each index searched."""

    model_config = ConfigDict(extra="ignore")

    results: list[CollectionHit] = Field(default_factory=list)
    collections: list[CollectionStatus] = Field(default_factory=list)


__all__ = [
    "MAX_COLLECTION_HITS",
    "MIN_MAX_CHARS",
    "MIN_MAX_CHARS_PER_RESULT",
    "CaptureInput",
    "CaptureInputMetadata",
    "CaptureOutput",
    "CollectionHit",
    "CollectionSearchInput",
    "CollectionSearchOutput",
    "CollectionStatus",
    "ContextInput",
    "ContextOutput",
    "DeleteInput",
    "DeleteOutput",
    "FetchInput",
    "FetchOutput",
    "Filter",
    "LinkInput",
    "LinkOutput",
    "ListInput",
    "ListOutput",
    "MemoryFileCommand",
    "MemoryFilesInput",
    "MemoryFilesOutput",
    "PortabilityCounts",
    "ResolvedSearchMode",
    "SearchInput",
    "SearchMode",
    "SearchOutput",
    "SimilarThought",
    "SortOption",
    "StatsOutput",
    "SupersedeInput",
    "SupersedeOutput",
    "ThoughtLinkRef",
    "VerifyInput",
    "VerifyOutput",
]
