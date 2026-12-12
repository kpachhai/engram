"""Pydantic models for engram configuration.

These models describe the YAML config files (``~/.config/engram/config.yaml``
and ``<vault>/engram.config.yaml``) and the merged runtime view returned by
:func:`engram.config.loader.load_config`.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from engram.errors import TeamWriteRequiresRemote

#: Default embedding model name.
DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"


def paths_overlap(a: Path, b: Path) -> bool:
    """Whether ``a`` and ``b``, symlinks resolved, are one directory or one holds the other."""
    try:
        left = Path(os.path.realpath(a.expanduser()))
        right = Path(os.path.realpath(b.expanduser()))
    except OSError:  # pragma: no cover - filesystem availability
        return False
    return left == right or left.is_relative_to(right) or right.is_relative_to(left)


def derive_vault_id(remote_url: str) -> str:
    """Return the canonical 16-hex vault id for ``remote_url``.

    The canonical vault id is ``sha256(remote_url)[:16]``. The user-facing
    ``name:`` is a per-machine alias; two machines may use different
    aliases for the same team vault, but the registry indexes by id
    internally.
    """
    return hashlib.sha256(remote_url.encode("utf-8")).hexdigest()[:16]


class SyncConfig(BaseModel):
    """Per-vault git sync settings.

    Drives the multi-machine convergence loop and the sync coordinator
    state machine.
    """

    model_config = ConfigDict(extra="forbid")

    auto_pull_on_startup: bool = True
    auto_commit_on_capture: bool = True
    auto_push_on_capture: bool = False
    git_remote: str = "origin"
    git_branch: str = "main"
    startup_pull_timeout_seconds: float = Field(default=3.0, gt=0.0)

    #: ``primary`` machines push; ``read-only`` machines pull only.
    role: Literal["primary", "read-only"] = "primary"
    #: Master kill-switch; when True the coordinator never enters the run loop.
    disabled: bool = False
    #: Quiet-window before a batched commit fires.
    debounce_window_seconds: float = Field(default=60.0, ge=1.0)
    #: Hard ceiling on coalesced bursts so continuous activity still flushes.
    max_deferral_seconds: float = Field(default=300.0, ge=10.0)
    #: Push-retry attempts for transient network failures.
    push_retry_count: int = Field(default=3, ge=0)
    #: Initial exponential-backoff seconds between push retries.
    push_retry_backoff_seconds: float = Field(default=1.0, ge=0.1)
    #: Hard cap per push invocation.
    push_timeout_seconds: float = Field(default=60.0, ge=1.0)
    #: Permit fallback to unsigned commits when ``commit.gpgsign=true`` is set
    #: globally but no signing key is reachable; off by default.
    allow_unsigned: bool = False
    #: Pass ``--no-verify`` to ``git commit`` so user pre-commit hooks do not
    #: race the coordinator's own queue. Default True.
    use_no_verify: bool = True
    #: Require pulled commits to be GPG-verified against
    #: ``~/.config/engram/trusted-keys.yaml``. Off by default; doctor WARNs
    #: when on but the trusted-keys file is missing.
    signed_pull_required: bool = False
    #: Optional regex the resolved ``origin`` URL must match before any push;
    #: defends against cross-vault contamination.
    expected_remote_pattern: str | None = None


class AggregatorConfig(BaseModel):
    """Cross-vault aggregator tunables.

    Composed into :class:`UserConfig` and surfaced on
    :class:`EffectiveConfig` so each vault's resolved view carries the same
    aggregator settings. Defaults: per-vault floor of 3 thoughts.
    """

    model_config = ConfigDict(extra="forbid")

    #: Minimum thoughts each vault contributes to a cross-vault search,
    #: regardless of similarity (small-vault visibility floor).
    min_per_vault_results: int = Field(default=3, ge=0)
    #: Per-vault timeout for the aggregator subquery; slow vaults are
    #: surfaced as ``degraded_vaults`` rather than blocking the merge.
    aggregate_timeout_seconds: float = Field(default=5.0, gt=0.0)
    #: Force the sequential code path even when ``mounted_vault_count <=
    #: 10``. Used by tests; operators rarely need this.
    force_sequential: bool = False


class CaptureConfig(BaseModel):
    """``capture_thought`` write-path tunables.

    Composed into :class:`UserConfig` and surfaced on :class:`EffectiveConfig`.
    Defaults: identical content is stored once, and up to three existing thoughts
    at cosine similarity 0.90 or above are reported as ``similar``.
    """

    model_config = ConfigDict(extra="forbid")

    #: Return the stored thought, instead of writing a second file, when the
    #: captured content is already in the vault. Applies to primary vaults only.
    dedup_exact: bool = True
    #: Cosine similarity at or above which an existing thought is reported as
    #: ``similar`` to a new capture.
    similar_threshold: float = Field(default=0.90, ge=0.5, le=1.0)
    #: Most ``similar`` thoughts a capture reports; ``0`` turns the hints off.
    similar_max: int = Field(default=3, ge=0, le=10)
    #: Most open loops a ``[Resolution]`` capture lists as ``resolve_candidates``;
    #: ``0`` turns them off.
    resolve_candidates_max: int = Field(default=3, ge=0, le=10)


#: Bounds on the whole-brief character budget, shared by the config and the ``get_context`` tool.
MIN_BRIEF_MAX_CHARS = 500
MAX_BRIEF_MAX_CHARS = 50000


class BriefConfig(BaseModel):
    """Session brief tunables (``brief:`` block): what the brief holds and how large it gets.

    Composed into :class:`UserConfig` and surfaced on :class:`EffectiveConfig`.
    """

    model_config = ConfigDict(extra="forbid")

    #: Character budget for the whole brief, header included.
    max_chars: int = Field(default=6000, ge=MIN_BRIEF_MAX_CHARS, le=MAX_BRIEF_MAX_CHARS)
    #: Longest text shown for one thought before it is cut with ``[...]``.
    per_item_chars: int = Field(default=400, ge=80)
    #: Prefixes whose newest thoughts form the Core section.
    core_prefixes: list[str] = Field(default_factory=lambda: ["Style", "Workflow", "Domain"])
    #: Newest thoughts taken per core prefix.
    core_per_prefix: int = Field(default=3, ge=0)
    #: Prefixes listed in Open loops when nothing resolves them.
    open_prefixes: list[str] = Field(default_factory=lambda: ["Action Item", "Parked"])
    open_max: int = Field(default=6, ge=0)
    #: Open loops created before midnight (in ``now``'s zone) of the day this many days ago
    #: collapse into one line; ``None`` lists them as before.
    open_max_age_days: int | None = Field(default=None, ge=1)
    #: Prefixes listed in Recent when updated within ``recent_days``.
    recent_prefixes: list[str] = Field(
        default_factory=lambda: ["Decision", "Lesson", "Friction", "Resolution"]
    )
    recent_days: int = Field(default=14, ge=1)
    recent_max: int = Field(default=8, ge=0)
    #: Most thoughts the Relevant section adds for the caller's query.
    relevant_max: int = Field(default=6, ge=0)
    #: Prefixes whose thoughts are marked ``unsourced`` when they record no source: the
    #: claims a reader would act on as fact. Every prefix is marked ``recheck due`` once its
    #: ``recheck_after`` date arrives, whatever this holds.
    mark_unsourced_prefixes: list[str] = Field(default_factory=lambda: ["Decision", "Domain"])


class HarvestConfig(BaseModel):
    """Transcript harvest tunables (``harvest:`` block): what a scan proposes.

    Composed into :class:`UserConfig` and surfaced on :class:`EffectiveConfig`.
    """

    model_config = ConfigDict(extra="forbid")

    #: Also read sidechain (subagent) turns for marked paragraphs.
    include_sidechains: bool = False
    #: Most proposals one scan writes; a scan that stops here leaves the rest for the next.
    max_proposals_per_scan: int = Field(default=200, ge=1, le=5000)
    #: Shortest marked paragraph proposed, marker included.
    min_chars: int = Field(default=25, ge=1)
    #: Longest marked paragraph proposed; a longer one is cut and ends with ``[...]``.
    max_chars: int = Field(default=2000, ge=100)

    @model_validator(mode="after")
    def _check_length_bounds(self) -> HarvestConfig:
        """Refuse ``min_chars`` above ``max_chars``: a cut paragraph would fall below it."""
        if self.min_chars > self.max_chars:
            msg = (
                f"harvest.min_chars ({self.min_chars}) is greater than "
                f"harvest.max_chars ({self.max_chars}); set min_chars at or below max_chars"
            )
            raise ValueError(msg)
        return self


#: The portability tiers, spelled as :data:`engram.models.frontmatter.Portability` spells them.
#: Restated here because ``engram.models`` imports this module; a test holds the two equal.
_PortabilityTier = Literal["portable", "sensitive", "block"]


def _withhold_block_only() -> list[_PortabilityTier]:
    return ["block"]


class McpConfig(BaseModel):
    """MCP response tunables (``mcp:`` block): what the tools leave out of what they return.

    Composed into :class:`UserConfig` and surfaced on :class:`EffectiveConfig`.
    """

    model_config = ConfigDict(extra="forbid")

    #: Portability tiers whose thought text no MCP response, and no ``engram brief``, carries.
    #: Tiers stack: a listed tier withholds itself and every stricter one (portable <
    #: sensitive < block), so ``[sensitive]`` also withholds ``block``. A withheld thought
    #: still comes back with its id and metadata, its ``content`` replaced by
    #: ``[withheld: portability=<tier>]``; the session brief leaves it out. The default,
    #: ``[block]``, withholds ``block`` thoughts alone; an explicit ``[]`` withholds nothing.
    withhold_bodies_for: list[_PortabilityTier] = Field(default_factory=_withhold_block_only)
    #: Register the ``memory_files`` tool. Off leaves it out of ``tools/list``; the default stays
    #: on through v1.x (ADR 002).
    serve_memory_files: bool = True
    #: Register the ``search_collections`` tool. Off leaves it out of ``tools/list``; the default
    #: stays on through v1.x (ADR 002).
    serve_search_collections: bool = True


#: A collection name: it is also the index file's name, so it must be a safe file name.
COLLECTION_NAME_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"

#: What a collection indexes when its ``include`` is left out: Markdown and plain text.
DEFAULT_COLLECTION_INCLUDE: tuple[str, ...] = ("**/*.md", "**/*.markdown", "**/*.txt")


def _default_collection_include() -> list[str]:
    return list(DEFAULT_COLLECTION_INCLUDE)


class CollectionConfig(BaseModel):
    """One entry in the per-user ``collections:`` list: a folder engram searches but does not own.

    engram indexes the folder's text files into a separate SQLite file outside it and never
    writes into the folder. A collection is reached only through ``search_collections`` and
    ``engram collections``; its text never becomes a thought. See ADR 014.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=COLLECTION_NAME_PATTERN)
    path: Path
    #: Glob patterns, relative to ``path``, of the files to index (``**`` crosses directories).
    include: list[str] = Field(default_factory=_default_collection_include, min_length=1)
    #: Glob patterns of files to leave out, matched after ``include``.
    exclude: list[str] = Field(default_factory=list)
    #: Governs what reaches the client, through ``mcp.withhold_bodies_for``. ``sensitive`` by
    #: default: collection text is never sent unless the client asks for it.
    portability: _PortabilityTier = "sensitive"
    #: A short description per path prefix (``""`` for the whole collection), returned with
    #: every hit under that prefix so the client knows what the folder holds.
    contexts: dict[str, str] = Field(default_factory=dict)
    #: Where the index lives. Default: ``$XDG_CACHE_HOME/engram/collections/<name>.db``.
    index_path: Path | None = None
    #: Files larger than this are skipped and counted, not indexed.
    max_file_bytes: int = Field(default=1024 * 1024, ge=1, le=64 * 1024 * 1024)
    #: A walk that finds more files than this refuses to index, rather than indexing part.
    max_files: int = Field(default=10000, ge=1, le=1_000_000)


class RoutingRule(BaseModel):
    """Per-prefix routing rule that auto-routes captures to a target vault.

    When ``auto_route: true`` is set in :class:`UserConfig`, a capture
    whose first prefix matches ``prefix`` is routed to the vault aliased
    by ``target_vault`` (unless explicit ``vault:`` arg or
    ``portability: block`` overrides).
    """

    model_config = ConfigDict(extra="forbid")

    prefix: str = Field(min_length=1)
    target_vault: str = Field(min_length=1)
    priority: int | None = None


class VaultMount(BaseModel):
    """One entry in the per-user ``vaults:`` list.

    ``role`` may be ``primary``, ``read-only``, or ``team-write``;
    ``team-write`` mounts carry ``remote_url`` + derived ``vault_id``
    fields for team-vault routing.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    path: Path
    role: Literal["primary", "read-only", "team-write"] = "primary"
    #: Required for ``role: team-write``. Empty for primary / read-only.
    remote_url: str | None = None
    #: Derived from ``remote_url`` at validation time; the canonical
    #: globally-unique vault id.
    vault_id: str | None = None

    @model_validator(mode="after")
    def _check_team_write_requirements(self) -> VaultMount:
        """Refuse ``team-write`` without ``remote_url`` and derive vault_id."""
        if self.role == "team-write":
            if not self.remote_url:
                msg = (
                    f"vault {self.name!r} declares role='team-write' but no "
                    f"remote_url; team-write vaults require a remote where "
                    f"the pre-receive hook lives"
                )
                raise TeamWriteRequiresRemote(msg)
            # Derive vault_id from remote_url for stable cross-machine id.
            object.__setattr__(self, "vault_id", derive_vault_id(self.remote_url))
        elif self.remote_url is not None and self.vault_id is None:
            # Non-team-write vaults may still carry remote_url for sync;
            # derive the vault_id for consistency.
            object.__setattr__(self, "vault_id", derive_vault_id(self.remote_url))
        return self


class UserConfig(BaseModel):
    """Per-user configuration: ``~/.config/engram/config.yaml``.

    ``auto_route`` (off by default) and ``routing_rules`` enable per-prefix
    routing into team-write vaults.
    """

    model_config = ConfigDict(extra="forbid")

    default_user: str | None = None
    vaults: list[VaultMount] = Field(default_factory=list)
    aggregator: AggregatorConfig = Field(default_factory=AggregatorConfig)
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    brief: BriefConfig = Field(default_factory=BriefConfig)
    harvest: HarvestConfig = Field(default_factory=HarvestConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)
    log_level: str = "INFO"
    log_format: Literal["text", "json"] = "text"

    #: Off by default. When True, per-prefix routing rules fire when no
    #: explicit ``vault:`` arg is supplied to ``capture_thought``.
    auto_route: bool = False
    #: Routing rules for ``auto_route``. Empty when ``auto_route`` is off.
    routing_rules: list[RoutingRule] = Field(default_factory=list)
    #: Folders engram searches but does not own (ADR 014). Empty by default.
    collections: list[CollectionConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_collections(self) -> UserConfig:
        """Refuse two collections with one name, and a collection that overlaps a vault.

        The overlap check is repeated, canonically, when a collection is indexed: a path can
        change between config load and then. It is made here as well so the mistake is
        reported when the config is read.
        """
        names = [c.name for c in self.collections]
        duplicates = sorted({n for n in names if names.count(n) > 1})
        if duplicates:
            msg = f"Duplicate collection names in collections list: {duplicates}"
            raise ValueError(msg)
        for collection in self.collections:
            for mount in self.vaults:
                if paths_overlap(collection.path, mount.path):
                    msg = (
                        f"collection {collection.name!r} overlaps vault {mount.name!r}: a "
                        "collection may not contain, or sit inside, a vault"
                    )
                    raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _check_one_primary_vault(self) -> UserConfig:
        """Validation gate over ``vaults``.

        Empty ``vaults`` is permitted (a single vault can be named with
        ``--config`` instead). When ``vaults`` is non-empty, the multi-vault
        rules apply:

        * At most one entry may have ``role: primary``.
        * Names are unique (case-sensitive; substring/prefix matches are
          fine - the aggregator's vault filter is exact-match-only).
        * No two ``path`` values resolve to the same on-disk directory
          via :func:`os.path.realpath`. The registry-side check
          (:class:`engram.multivault.registry.VaultRegistry.__init__`) is
          the canonical enforcement point because symlinks can change
          between config load and serve startup, but failing fast at the
          config layer surfaces the easy mistakes early.
        """
        if not self.vaults:
            return self
        primary_count = sum(1 for v in self.vaults if v.role == "primary")
        if primary_count > 1:
            msg = (
                f"At most one vault may declare role='primary'; "
                f"found {primary_count} in vaults: "
                f"{[v.name for v in self.vaults if v.role == 'primary']}"
            )
            raise ValueError(msg)
        # N team-write vaults are permitted alongside one primary, but
        # two team-write vaults must not share the same vault_id (would
        # mean two aliases pointing at the same remote).
        team_write_ids = [
            v.vault_id for v in self.vaults if v.role == "team-write" and v.vault_id is not None
        ]
        if len(team_write_ids) != len(set(team_write_ids)):
            seen_ids: set[str] = set()
            dupes = sorted(
                {vid for vid in team_write_ids if vid in seen_ids or seen_ids.add(vid)}  # type: ignore[func-returns-value]
            )
            msg = f"Two team-write vaults share the same vault_id (same remote_url): {dupes}"
            raise ValueError(msg)
        names = [v.name for v in self.vaults]
        if len(names) != len(set(names)):
            seen: set[str] = set()
            dupes = sorted({n for n in names if (n in seen) or seen.add(n)})  # type: ignore[func-returns-value]
            msg = f"Duplicate vault names in vaults list: {dupes}"
            raise ValueError(msg)
        # Realpath collision pre-check (advisory; registry re-asserts).
        seen_paths: dict[str, str] = {}
        for mount in self.vaults:
            try:
                resolved = os.path.realpath(mount.path)
            except OSError:  # pragma: no cover - filesystem availability
                continue
            if resolved in seen_paths:
                msg = (
                    f"Vault path collision (after realpath): "
                    f"{mount.name!r} and {seen_paths[resolved]!r} "
                    f"both resolve to {resolved}"
                )
                raise ValueError(msg)
            seen_paths[resolved] = mount.name
        return self


class DaemonConfig(BaseModel):
    """Daemon-mode configuration knobs.

    All knobs live under the per-vault ``daemon:`` block in
    ``engram.config.yaml``. Tune the defaults deliberately.
    See ``docs/DAEMON_MODE.md`` for the full reference.
    """

    model_config = ConfigDict(extra="forbid")

    #: Auto-spawn a daemon when ``engram serve`` finds none. False disables
    #: the spawn-dance and surfaces ``DaemonNotRunningError`` instead.
    auto_spawn: bool = True
    #: Idle-shutdown timeout in seconds; ``0`` means never auto-shutdown.
    idle_shutdown_seconds: int = Field(default=30, ge=0)
    #: Proxy waits this long for ``ready\n`` on the readiness pipe.
    spawn_timeout_seconds: int = Field(default=30, ge=1)
    #: Spawn-flock wait budget before giving up.
    spawn_lock_timeout_seconds: int = Field(default=10, ge=1)
    #: Extra grace added to ``spawn_timeout_seconds`` when the daemon
    #: detects a large WAL file at startup.
    wal_recovery_grace_seconds: int = Field(default=60, ge=0)
    #: Per-connection-task force-cancel budget during shutdown drain.
    shutdown_drain_seconds: int = Field(default=5, ge=1)
    #: ``coordinator.force_flush()`` budget; distinct from the outer
    #: ``engram daemon stop`` wait so long git pushes get their own
    #: time budget.
    coordinator_flush_seconds: int = Field(default=30, ge=1)
    #: Per-connection idle timeout; ``0`` means never time out an idle
    #: proxy connection. Default 24h.
    connection_idle_timeout_seconds: int = Field(default=86400, ge=0)
    #: Max single JSON-RPC frame size in bytes. Default 16 MiB; floor
    #: 64 KiB ensures real MCP responses always fit.
    max_frame_bytes: int = Field(default=16 * 1024 * 1024, ge=65536)
    #: Log rotation threshold (MB). 0 is not permitted; set very large to
    #: disable rotation effectively.
    log_max_size_mb: int = Field(default=100, ge=1)
    #: How long to retain rotated logs.
    log_retention_days: int = Field(default=7, ge=1)
    #: Daemon log level (DEBUG/INFO/WARNING/ERROR).
    log_level: str = Field(default="INFO")
    #: Whether per-request log lines redact thought content. When
    #: ``False``, ``engram daemon logs`` prints a PII warning banner.
    log_redact_thought_content: bool = Field(default=True)


class VaultConfig(BaseModel):
    """Per-vault configuration: ``<vault>/engram.config.yaml``."""

    model_config = ConfigDict(extra="forbid")

    vault_name: str = "default"
    thoughts_dir: Path = Path("thoughts")
    index_dir: Path = Path(".indexes")
    embedding_model: str = DEFAULT_EMBEDDING_MODEL
    sync: SyncConfig = Field(default_factory=SyncConfig)
    #: Daemon-mode settings. Merged into :class:`EffectiveConfig` by
    #: the loader so the runtime view exposes a populated default.
    daemon: DaemonConfig = Field(default_factory=DaemonConfig)


class EffectiveConfig(BaseModel):
    """Final merged config used by the running engram process.

    Built by :func:`engram.config.loader.load_config` after applying all five
    precedence layers. Paths are absolute and resolved.
    """

    model_config = ConfigDict(extra="forbid")

    default_user: str = Field(min_length=1)
    vault_path: Path
    thoughts_dir: Path
    index_dir: Path
    embedding_model: str
    vault_name: str
    sync: SyncConfig
    #: Cross-vault aggregator tunables; copied from
    #: :class:`UserConfig.aggregator` so each per-vault effective config
    #: carries the same values.
    aggregator: AggregatorConfig = Field(default_factory=AggregatorConfig)
    #: ``capture_thought`` dedup and near-duplicate-hint tunables; copied from
    #: :class:`UserConfig.capture`.
    capture: CaptureConfig = Field(default_factory=CaptureConfig)
    #: Session brief tunables; copied from :class:`UserConfig.brief`.
    brief: BriefConfig = Field(default_factory=BriefConfig)
    #: Transcript harvest tunables; copied from :class:`UserConfig.harvest`.
    harvest: HarvestConfig = Field(default_factory=HarvestConfig)
    #: What MCP responses withhold; copied from :class:`UserConfig.mcp`.
    mcp: McpConfig = Field(default_factory=McpConfig)
    #: Vaults discovered on this machine. Multi-vault deployments
    #: populate this from :attr:`UserConfig.vaults` so downstream code
    #: can iterate without re-parsing the user config.
    vaults: list[VaultMount] = Field(default_factory=list)
    #: Opt-in per-prefix routing flag (mirrors :attr:`UserConfig.auto_route`).
    auto_route: bool = False
    #: Per-prefix routing rules (mirrors :attr:`UserConfig.routing_rules`).
    routing_rules: list[RoutingRule] = Field(default_factory=list)
    #: Folders searched but not owned (mirrors :attr:`UserConfig.collections`).
    collections: list[CollectionConfig] = Field(default_factory=list)
    #: Every vault on the per-user list, whether or not it is mounted here: a collection
    #: must not overlap any of them, so the check needs all of them.
    listed_vault_paths: list[Path] = Field(default_factory=list)
    log_level: str = "INFO"
    log_format: Literal["text", "json"] = "text"
    #: Daemon-mode settings; populated by the loader from the
    #: per-vault ``daemon:`` block (or defaulted).
    daemon: DaemonConfig = Field(default_factory=DaemonConfig)


__all__ = [
    "DEFAULT_EMBEDDING_MODEL",
    "AggregatorConfig",
    "BriefConfig",
    "CaptureConfig",
    "CollectionConfig",
    "DaemonConfig",
    "EffectiveConfig",
    "HarvestConfig",
    "McpConfig",
    "RoutingRule",
    "SyncConfig",
    "UserConfig",
    "VaultConfig",
    "VaultMount",
    "derive_vault_id",
    "paths_overlap",
]
