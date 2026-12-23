"""Doctor diagnostic checks.

The doctor command runs a series of read-only checks against an engram vault
and reports their status. Each check produces a :class:`CheckResult` with one
of four statuses: ``OK``, ``SKIP``, ``WARN``, or ``FAIL``. The aggregated
:class:`DoctorReport` exposes ``exit_code``:

* ``0`` - all green
* ``1`` - warnings only (degraded but operational)
* ``2`` - any failure (refuse to serve), or a report holding no rows at all

``exit_code`` deliberately treats a skip as clean; ``strict_exit_code``
is the opt-in variant behind ``engram doctor --strict`` that adds:

* ``3`` - nothing was degraded, but at least one row never ran
"""

from __future__ import annotations

import asyncio
import enum
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from engram.config.models import EffectiveConfig
from engram.diagnostics import check_codes
from engram.embedding.fastembed import DOWNLOAD_COMMAND, FastEmbedProvider
from engram.embedding.protocol import EmbeddingProvider
from engram.errors import EmbeddingError
from engram.errors import IndexError as EngramIndexError
from engram.memfiles.store import SOURCE as MEMORY_FILE_SOURCE
from engram.storage.facade import VaultStorage
from engram.storage.markdown import read_thought
from engram.storage.reindex import ReindexMode, reindex_vault
from engram.storage.sqlite import (
    SETTING_EMBEDDING_DIM,
    SETTING_EMBEDDING_MODEL_NAME,
    get_setting,
)
from engram.storage.sqlite_queries import (
    count_fts_rows,
    count_thought_rows,
    count_thoughts_with_fts_row,
    get_stats,
    iter_all_thought_paths,
)
from engram.sync import gitops, startup_probes
from engram.sync.gitops import conflict_marker_scan

_log = logging.getLogger("engram.diagnostics.doctor")


class CheckStatus(enum.StrEnum):
    """Per-check outcome category.

    ``SKIP`` is distinct from ``OK`` on purpose: a check whose precondition
    is absent did not run, and a report that renders those two the same way
    lets "20 checks passed and 14 never ran" read as "34 checks passed".
    It exits 0 like ``OK`` - a skip is not a degradation - but it is
    counted and rendered separately. ``engram doctor --strict`` is the
    opt-in that turns those unanswered questions into a non-zero exit;
    the default stays 0 because the exit code is a published contract
    that wrappers already branch on.
    """

    OK = "ok"
    SKIP = "skip"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """One row of the doctor report."""

    name: str
    status: CheckStatus
    message: str
    detail: str | None = None


@dataclass(slots=True)
class DoctorReport:
    """Aggregated diagnostic output."""

    checks: list[CheckResult] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        """0 if nothing is degraded; 1 if any WARN (no FAILs); 2 if any FAIL.

        OK and SKIP both count as clean: a skipped check is not a
        degradation, only an unanswered question.

        A report holding no rows at all is the exception, and it exits 2 in
        every mode: a diagnostic that examined nothing cannot certify
        anything, so reporting it clean would be success over an empty set.
        """
        if not self.checks:
            return 2
        if any(c.status is CheckStatus.FAIL for c in self.checks):
            return 2
        if any(c.status is CheckStatus.WARN for c in self.checks):
            return 1
        return 0

    @property
    def skipped(self) -> int:
        """How many rows did not run."""
        return sum(1 for c in self.checks if c.status is CheckStatus.SKIP)

    @property
    def strict_exit_code(self) -> int:
        """``exit_code``, except that a row which never ran is a failure.

        Exits 3 - distinct from WARN's 1 and FAIL's 2 - so a caller can tell
        "did not run" from "ran and was unhappy". Reached only through
        ``engram doctor --strict``; any WARN or FAIL still wins, because a
        real degradation is the more useful thing to report.
        """
        code = self.exit_code
        if code != 0:
            return code
        return 3 if self.skipped else 0

    def add(
        self,
        name: str,
        status: CheckStatus,
        message: str,
        detail: str | None = None,
    ) -> None:
        """Append a check result to the report."""
        self.checks.append(CheckResult(name=name, status=status, message=message, detail=detail))


# === individual checks ===

#: An angle-bracketed value is the quickstart's fill-me-in convention
#: (``<your-username>``), never a plausible real username.
_PLACEHOLDER_USER_RE = re.compile(r"^<.*>$")


def _check_default_user(report: DoctorReport, config: EffectiveConfig) -> None:
    """WARN when ``default_user`` is an unfilled angle-bracket placeholder.

    The quickstart config example ships ``default_user: <your-username>``;
    pasted verbatim, the placeholder passes validation and gets stamped
    into every capture's frontmatter ``source:``, which is never
    rewritten. A missing config fails loudly at load time; the pasted
    placeholder is silent everywhere but here.
    """
    value = config.default_user
    if _PLACEHOLDER_USER_RE.fullmatch(value):
        report.add(
            check_codes.DEFAULT_USER_PLACEHOLDER,
            CheckStatus.WARN,
            f"default_user is the unfilled placeholder {value!r}",
            detail=(
                "Every capture stamps this value into frontmatter source:. "
                "Set default_user in ~/.config/engram/config.yaml to a real "
                "username, or delete the line to use the documented fallback "
                "chain (devkit identity.json, then $USER)."
            ),
        )
        return
    report.add(
        check_codes.DEFAULT_USER_PLACEHOLDER,
        CheckStatus.OK,
        f"default_user {value!r}",
    )


def _check_thoughts_dir(report: DoctorReport, config: EffectiveConfig) -> None:
    path = config.thoughts_dir
    if not path.exists():
        report.add(
            "thoughts_dir",
            CheckStatus.FAIL,
            f"thoughts directory does not exist: {path}",
        )
        return
    if not os.access(path, os.R_OK | os.W_OK):
        report.add(
            "thoughts_dir",
            CheckStatus.FAIL,
            f"thoughts directory not readable+writable: {path}",
        )
        return
    report.add("thoughts_dir", CheckStatus.OK, f"readable+writable at {path}")


def _check_index_dir(report: DoctorReport, config: EffectiveConfig) -> None:
    path = config.index_dir
    if not path.exists():
        report.add(
            "index_dir",
            CheckStatus.FAIL,
            f"index directory does not exist: {path}",
        )
        return
    if not os.access(path, os.R_OK | os.W_OK):
        report.add(
            "index_dir",
            CheckStatus.FAIL,
            f"index directory not readable+writable: {path}",
        )
        return
    report.add("index_dir", CheckStatus.OK, f"readable+writable at {path}")


def _check_sqlite_and_vec(
    report: DoctorReport,
    config: EffectiveConfig,
) -> VaultStorage | None:
    """Open SQLite + sqlite-vec; return the storage handle if successful."""
    try:
        storage = VaultStorage(
            thoughts_dir=config.thoughts_dir,
            index_db_path=config.index_dir / "engram.db",
            embedding_dim=384,
            embedding_model_name=config.embedding_model,
            vault_name=config.vault_name,
            vault_root=config.vault_path,
        )
    except EngramIndexError as exc:
        report.add(
            "sqlite_vec",
            CheckStatus.FAIL,
            "SQLite index failed to initialize (sqlite-vec, FTS5 or stored settings; see detail)",
            detail=str(exc),
        )
        return None
    except Exception as exc:
        report.add(
            "sqlite_vec",
            CheckStatus.FAIL,
            "SQLite open raised unexpectedly",
            detail=str(exc),
        )
        return None
    report.add("sqlite_vec", CheckStatus.OK, "SQLite + sqlite-vec extension loaded")
    return storage


def _check_embedding_dimension_recorded(
    report: DoctorReport,
    storage: VaultStorage,
    expected_model: str,
) -> None:
    recorded_dim = get_setting(storage.conn, SETTING_EMBEDDING_DIM)
    recorded_model = get_setting(storage.conn, SETTING_EMBEDDING_MODEL_NAME)
    if recorded_dim is None:
        report.add(
            "embedding_settings",
            CheckStatus.WARN,
            "no embedding dimension recorded yet (fresh vault?)",
        )
        return
    if int(recorded_dim) != storage.embedding_dim:
        report.add(
            "embedding_settings",
            CheckStatus.FAIL,
            (
                f"index dimension {recorded_dim} != configured {storage.embedding_dim}; "
                "align `embedding.model` in the vault config, then run "
                "`engram reindex --full`"
            ),
        )
        return
    if recorded_model is not None and recorded_model != expected_model:
        report.add(
            "embedding_settings",
            CheckStatus.FAIL,
            (
                f"index model {recorded_model!r} != configured {expected_model!r}; "
                f"set `embedding.model` to {expected_model!r} in the vault config, "
                f"then run `engram reindex --full`"
            ),
        )
        return
    report.add(
        "embedding_settings",
        CheckStatus.OK,
        f"dim {recorded_dim} model {recorded_model or expected_model}",
    )


def _check_embedding_cache_integrity(
    report: DoctorReport,
    config: EffectiveConfig,
) -> None:
    """Surface FastEmbed cache snapshots that are present but incomplete.

    Counters a silent half-failure mode: when a previous download was
    interrupted (sleep, network blip, process kill), the snapshot dir
    can end up with the symlinks but not the blobs they point at. The
    next ``engram serve`` brings up an embedding provider that loads
    fine until the first search call - then ONNX runtime fails with a
    cryptic ``NO_SUCHFILE``. This check makes that state visible during
    ``engram doctor`` without triggering a re-download. A model that was never fetched
    is a WARN too: engram downloads it only on ``engram doctor --download-model``.
    """
    provider = FastEmbedProvider(model_name=config.embedding_model)
    integrity = provider.check_cache_integrity()

    if integrity.cache_dir is None or not integrity.has_snapshot:
        report.add(
            "embedding_cache_integrity",
            CheckStatus.WARN,
            (
                f"embedding model {config.embedding_model!r} is not on this machine, and "
                f"engram never downloads it by itself: search falls back to keywords and "
                f"captures wait for embeddings. Run `{DOWNLOAD_COMMAND}` to fetch it."
            ),
        )
        return
    if not integrity.manifest_populated:
        report.add(
            "embedding_cache_integrity",
            CheckStatus.OK,
            (
                f"snapshot present at {integrity.snapshot_dir} but model has no pinned "
                f"manifest; skipping presence check (trust-on-first-use)"
            ),
        )
        return
    if integrity.is_intact:
        report.add(
            "embedding_cache_integrity",
            CheckStatus.OK,
            (
                f"FastEmbed snapshot intact "
                f"({len(integrity.expected_files)} files present at {integrity.snapshot_dir})"
            ),
        )
        return

    missing_count = len(integrity.missing_files)
    expected_count = len(integrity.expected_files)
    report.add(
        "embedding_cache_integrity",
        CheckStatus.WARN,
        (
            f"FastEmbed snapshot incomplete ({missing_count} of {expected_count} files "
            f"missing or broken-symlink); embedding load will fail at first use. "
            f"Remediation: delete {integrity.snapshot_dir} and rerun "
            f"`engram doctor --download-model` to re-fetch."
        ),
        detail=", ".join(integrity.missing_files),
    )


def _check_embedding_model(
    report: DoctorReport,
    config: EffectiveConfig,
    *,
    download: bool,
) -> EmbeddingProvider | None:
    """Verify the embedding model; with ``download``, fetch it first if it is missing."""
    provider = FastEmbedProvider(model_name=config.embedding_model, allow_download=download)
    if not download:
        report.add(
            "embedding_model",
            CheckStatus.OK,
            f"model {config.embedding_model!r} configured (lazy load on first use)",
        )
        return provider
    try:
        # Force a load + small probe.
        provider.embed("doctor probe")
    except EmbeddingError as exc:
        report.add(
            "embedding_model",
            CheckStatus.FAIL,
            "embedding model failed to load",
            detail=str(exc),
        )
        return None
    except ImportError as exc:
        report.add(
            "embedding_model",
            CheckStatus.FAIL,
            "fastembed not importable",
            detail=str(exc),
        )
        return None
    except Exception as exc:
        report.add(
            "embedding_model",
            CheckStatus.FAIL,
            "embedding model load raised unexpectedly",
            detail=str(exc),
        )
        return None
    report.add(
        "embedding_model",
        CheckStatus.OK,
        f"model {config.embedding_model!r} loaded; dim {provider.dimension}",
    )
    return provider


def _check_index_disk_consistency(
    report: DoctorReport,
    storage: VaultStorage,
) -> None:
    """Compare SQLite row count against on-disk markdown count + report drift."""
    stats = get_stats(storage.conn)
    sqlite_count = int(stats["total_count"])
    on_disk = list(storage.thoughts_dir.rglob("*.md"))
    on_disk_count = len(on_disk)

    if sqlite_count == on_disk_count:
        report.add(
            "index_consistency",
            CheckStatus.OK,
            f"{sqlite_count} thoughts indexed; matches on-disk count",
        )
        return

    drift = abs(sqlite_count - on_disk_count)
    direction = "fewer" if sqlite_count < on_disk_count else "more"
    report.add(
        "index_consistency",
        CheckStatus.WARN,
        (
            f"index has {sqlite_count} rows but disk has {on_disk_count} markdown files "
            f"({drift} {direction} in index); run `engram reindex` to reconcile"
        ),
    )


def _check_orphan_sqlite_rows(
    report: DoctorReport,
    storage: VaultStorage,
) -> None:
    orphans: list[str] = []
    for thought_id, file_path_rel in iter_all_thought_paths(storage.conn):
        abs_path = (storage.thoughts_dir / Path(file_path_rel)).resolve()
        if not abs_path.exists():
            orphans.append(str(thought_id))
    if not orphans:
        report.add("orphan_rows", CheckStatus.OK, "no orphan SQLite rows")
        return
    report.add(
        "orphan_rows",
        CheckStatus.WARN,
        (
            f"{len(orphans)} SQLite rows reference missing markdown files; "
            f"run `engram doctor --repair --remove-orphans` to clean up"
        ),
        detail=", ".join(orphans[:10]) + ("..." if len(orphans) > 10 else ""),
    )


def _check_orphan_markdown_files(
    report: DoctorReport,
    storage: VaultStorage,
) -> None:
    """Inverse of `_check_orphan_sqlite_rows`: markdown files with no SQLite row.

    Markdown SoT can drift "above" SQLite when the SQLite insert raises but
    the markdown write succeeds - the capture path is intentionally
    log-and-continue, so the operator gets no
    signal at write time. Over a multi-day window of disk pressure /
    transient I/O errors, these silent failures accumulate until
    ``engram reindex`` recovers them.

    This check surfaces the count so the operator can run reindex
    proactively. The MCP ``CaptureOutput.index_state`` field carries the
    same signal at write time for clients that read it; this is the
    backstop for accumulated drift that escaped the in-the-moment signal
    (vaults imported from another tool, vaults that ran on an older
    engram before the field existed, etc.).
    """
    orphans: list[str] = []
    for md_path in sorted(storage.thoughts_dir.rglob("*.md")):
        if not md_path.is_file():
            continue
        result = read_thought(md_path)
        if result is None:
            continue
        thought, _drifts = result
        if thought is None:
            continue
        if storage.get_by_id(thought.id) is None:
            rel = md_path.relative_to(storage.thoughts_dir)
            orphans.append(f"{thought.id} -> {rel}")
    if not orphans:
        report.add("orphan_markdown", CheckStatus.OK, "no orphan markdown files")
        return
    report.add(
        "orphan_markdown",
        CheckStatus.WARN,
        (
            f"{len(orphans)} markdown file(s) have no SQLite row; "
            "run `engram reindex` to recover (or `engram reindex --full` "
            "to fully rebuild the index)"
        ),
        detail=", ".join(orphans[:10]) + ("..." if len(orphans) > 10 else ""),
    )


def _check_orphan_tempfiles(
    report: DoctorReport,
    config: EffectiveConfig,
) -> None:
    """A14: surface .tmp files left behind by an interrupted atomic write."""
    tempfiles = list(config.thoughts_dir.rglob("*.tmp"))
    if not tempfiles:
        report.add("orphan_tempfiles", CheckStatus.OK, "no orphan .tmp files")
        return
    report.add(
        "orphan_tempfiles",
        CheckStatus.WARN,
        f"{len(tempfiles)} orphan .tmp file(s) from interrupted atomic writes",
        detail=", ".join(str(p) for p in tempfiles[:5]) + ("..." if len(tempfiles) > 5 else ""),
    )


def _check_pending_embeddings(
    report: DoctorReport,
    storage: VaultStorage,
) -> int:
    """Count rows with embedding_status='pending'; report as WARN if >0."""
    cursor = storage.conn.execute(
        "SELECT COUNT(*) FROM thoughts WHERE embedding_status = 'pending'"
    )
    pending_count = int(cursor.fetchone()[0])
    if pending_count == 0:
        report.add("pending_embeddings", CheckStatus.OK, "no pending embeddings")
        return 0
    report.add(
        "pending_embeddings",
        CheckStatus.WARN,
        f"{pending_count} thought(s) awaiting embedding regeneration; run `engram doctor --repair`",
    )
    return pending_count


def _check_fts_index_consistency(
    report: DoctorReport,
    storage: VaultStorage,
) -> None:
    """Compare the keyword index with the thoughts, by row count and by thought id.

    Every thought should have exactly one ``thought_fts`` row. A gap means
    keyword search misses thoughts or returns ones that are gone. Drift that keeps
    the counts equal (a row left by a deleted thought standing in for the row
    another thought lacks) is not seen by the row count, so the check also counts
    the thoughts that have a row. ``engram reindex`` repairs both by thought id
    (adding missing rows, dropping stray ones) without re-embedding anything.
    ``engram reindex --full`` rewrites every row from the markdown.
    """
    keyword_rows = count_fts_rows(storage.conn)
    thought_rows = count_thought_rows(storage.conn)
    if keyword_rows != thought_rows:
        report.add(
            check_codes.FTS_INDEX_CONSISTENCY,
            CheckStatus.WARN,
            (
                f"keyword index has {keyword_rows} rows but the index holds {thought_rows} "
                "thoughts; run `engram reindex` to repair it (a thought whose markdown is "
                "missing or unparseable cannot be indexed)"
            ),
        )
        return
    indexed_thoughts = count_thoughts_with_fts_row(storage.conn)
    if indexed_thoughts != thought_rows:
        unindexed = thought_rows - indexed_thoughts
        unindexed_text = "1 thought has" if unindexed == 1 else f"{unindexed} thoughts have"
        report.add(
            check_codes.FTS_INDEX_CONSISTENCY,
            CheckStatus.WARN,
            (
                f"keyword index has {keyword_rows} rows, as many as the {thought_rows} "
                f"thoughts, but {unindexed_text} no keyword row and as many rows are "
                "strays or repeats; run `engram reindex` to repair "
                "it (a thought whose markdown is missing or unparseable cannot be indexed)"
            ),
        )
        return
    report.add(
        check_codes.FTS_INDEX_CONSISTENCY,
        CheckStatus.OK,
        f"{thought_rows} thoughts keyword-indexed; matches the index row count",
    )


def _check_link_index_consistency(report: DoctorReport, storage: VaultStorage) -> None:
    """Compare each thought's link rows with the links its markdown records.

    A hand edit or a file pulled from another machine changes the links the markdown
    records without touching the rows. This walks every file (doctor is not
    latency-bound) and counts the thoughts whose rows differ, plus rows left by a thought
    that is gone. Only the known link types count; a type a later release writes has no
    row by design.

    It also counts the links that name a thought archived by supersede or consolidation
    which has a live replacement: a supersede that stopped between archiving the original
    and re-pointing its links leaves them, and since their rows match their markdown only
    the archive shows them. ``engram reindex`` repairs all three. A file that cannot be
    read is left to the other index checks.
    """
    recording, out_of_step = storage.link_index_check()
    superseded = storage.superseded_link_targets()
    stale_links = sum(len(storage.links_for(archived_id)[1]) for archived_id in superseded)
    problems: list[str] = []
    if out_of_step:
        count_text = (
            "1 thought has" if len(out_of_step) == 1 else f"{len(out_of_step)} thoughts have"
        )
        problems.append(
            f"{count_text} link rows that differ from the links their markdown records "
            "(or rows left by a thought that is gone)"
        )
    if stale_links:
        link_text = "1 link names" if stale_links == 1 else f"{stale_links} links name"
        problems.append(f"{link_text} a superseded thought instead of its replacement")
    if problems:
        report.add(
            check_codes.LINK_INDEX_CONSISTENCY,
            CheckStatus.WARN,
            f"{'; '.join(problems)}; run `engram reindex` to repair them",
        )
        return
    recording_text = "1 thought records" if recording == 1 else f"{recording} thoughts record"
    report.add(
        check_codes.LINK_INDEX_CONSISTENCY,
        CheckStatus.OK,
        f"{recording_text} links; the link index matches their markdown",
    )


def _check_optional_tools(
    report: DoctorReport, config: EffectiveConfig, storage: VaultStorage
) -> None:
    """WARN about an optional tool whose store is in use here but whose flag was never set.

    Both tools were on by default before 2.0, so an upgrade drops them without an error.
    """
    unset: list[str] = []
    if "serve_memory_files" not in config.mcp.model_fields_set:
        row = storage.conn.execute(
            "SELECT 1 FROM thoughts WHERE source = ? LIMIT 1", (MEMORY_FILE_SOURCE,)
        ).fetchone()
        if row is not None:
            unset.append("mcp.serve_memory_files")
    if config.collections and "serve_search_collections" not in config.mcp.model_fields_set:
        unset.append("mcp.serve_search_collections")
    if not unset:
        return
    report.add(
        check_codes.OPTIONAL_TOOLS,
        CheckStatus.WARN,
        f"in use here but not served to MCP clients (off by default since 2.0): set "
        f"{' and '.join(unset)} to true to serve, or false to keep off",
    )


def _maybe_repair(
    report: DoctorReport,
    storage: VaultStorage,
    embedder: EmbeddingProvider | None,
    *,
    remove_orphans: bool,
) -> None:
    """If --repair: regenerate pending embeddings + optionally prune orphans."""
    if embedder is None:
        report.add(
            "repair",
            CheckStatus.WARN,
            "skipping repair: embedding model not available",
        )
        return
    repair_report = reindex_vault(
        storage,
        mode=ReindexMode.REPAIR,
        embed_fn=embedder.embed,
    )
    msg = (
        f"repair regenerated {repair_report.embeddings_repaired} pending embedding(s); "
        f"{repair_report.embedding_failures} failure(s)"
    )
    status = CheckStatus.WARN if repair_report.embedding_failures else CheckStatus.OK
    report.add("repair", status, msg)

    if remove_orphans:
        orphan_report = reindex_vault(storage, mode=ReindexMode.REMOVE_ORPHANS)
        report.add(
            "remove_orphans",
            CheckStatus.OK,
            (f"detected {orphan_report.orphans_detected}; removed {orphan_report.orphans_removed}"),
        )


# === Sync checks ===


_PROBE_CODE_TO_STATUS_DEFAULT: dict[str, CheckStatus] = {
    # Codes whose probe surfaces them as WARN map to WARN in the doctor;
    # codes whose probe surfaces them as FAIL map to FAIL.
    check_codes.GIT_VERSION_FLOOR: CheckStatus.FAIL,
    check_codes.BRANCH_ALIGNMENT: CheckStatus.WARN,
    check_codes.CONFLICT_MARKERS_PRESENT: CheckStatus.FAIL,
    check_codes.CLOUD_SYNC_UNDER_DOTGIT: CheckStatus.FAIL,
    check_codes.GITIGNORE_INDEXES: CheckStatus.FAIL,
    check_codes.SIGNED_COMMITS_REQUIRED: CheckStatus.WARN,
    check_codes.LFS_DRIFT: CheckStatus.WARN,
    check_codes.AUTOCRLF_DRIFT: CheckStatus.FAIL,
    check_codes.SUBMODULE_UNDER_VAULT: CheckStatus.FAIL,
    check_codes.GPG_AGENT_REACHABLE: CheckStatus.WARN,
    check_codes.VAULT_IDENTITY_REMOTE_MATCH: CheckStatus.WARN,
    check_codes.SYNC_USER_IDENTITY_SET: CheckStatus.WARN,
    check_codes.WORKING_TREE_DIRTY_AT_STARTUP: CheckStatus.WARN,  # WARN at runtime
    check_codes.READ_ONLY_ROLE_CONTRADICTS_AUTO_PUSH: CheckStatus.FAIL,
}


def _check_conflict_markers_present(
    report: DoctorReport,
    config: EffectiveConfig,
) -> None:
    """Refuse vaults with merge-conflict markers in any markdown file."""
    found = conflict_marker_scan(config.thoughts_dir)
    if not found:
        report.add(
            check_codes.CONFLICT_MARKERS_PRESENT,
            CheckStatus.OK,
            "no conflict markers in any thought file",
        )
        return
    report.add(
        check_codes.CONFLICT_MARKERS_PRESENT,
        CheckStatus.FAIL,
        f"{len(found)} thought file(s) contain conflict markers; resolve before serving",
        detail=", ".join(str(p) for p in found[:5]) + ("..." if len(found) > 5 else ""),
    )


def _is_git_vault(vault_path: Path) -> bool:
    """Cheap check: does the vault have a ``.git`` entry?"""
    git_marker = vault_path / ".git"
    return git_marker.exists()


def run_sync_diagnostics(
    report: DoctorReport,
    config: EffectiveConfig,
) -> None:
    """Append the 14 sync checks to ``report``.

    Most checks reuse the probe logic from
    :mod:`engram.sync.startup_probes`. The ``conflict_markers_present``
    check is doctor-specific (the startup probe runs identical logic via
    its own pathway during ``engram serve`` startup).

    When the vault is NOT a git working tree, the entire sync-check
    sweep is skipped (returning SKIP for every code) - non-git vaults
    are a valid local-only configuration, but a skipped signing or
    attribution probe must not read as one that ran and passed.
    """
    # Conflict-marker scan first - it is the highest-priority FAIL.
    _check_conflict_markers_present(report, config)

    if not _is_git_vault(config.vault_path):
        for code in check_codes.ALL_SYNC_CHECK_CODES:
            if code == check_codes.CONFLICT_MARKERS_PRESENT:
                continue
            report.add(
                code,
                CheckStatus.SKIP,
                f"{code}: skipped (vault is not a git working tree)",
            )
        return

    # Run the probes synchronously so doctor stays a sync API.
    probe_report = asyncio.run(
        startup_probes.run_startup_probes(
            config.sync,
            config.vault_path,
            thoughts_dir=config.thoughts_dir,
        )
    )

    seen_codes: set[str] = set()

    for failure in probe_report.failures:
        seen_codes.add(failure.code)
        report.add(
            failure.code,
            CheckStatus.FAIL,
            failure.message,
            detail=failure.detail,
        )

    for warning in probe_report.warnings:
        if warning.code in seen_codes:
            continue
        seen_codes.add(warning.code)
        report.add(
            warning.code,
            CheckStatus.WARN,
            warning.message,
            detail=warning.detail,
        )

    # Codes that did NOT surface from probes are silently OK; advertise
    # them as OK rows so doctor output is comprehensive.
    for code in check_codes.ALL_SYNC_CHECK_CODES:
        if code in seen_codes:
            continue
        if code == check_codes.CONFLICT_MARKERS_PRESENT:
            continue  # already added above
        report.add(
            code,
            CheckStatus.OK,
            f"{code}: ok",
        )


def run_diagnostics(
    config: EffectiveConfig,
    *,
    download_model: bool = False,
    repair: bool = False,
    remove_orphans: bool = False,
    embedder_factory: Callable[[EffectiveConfig], EmbeddingProvider] | None = None,
    skip_sync_checks: bool = False,
) -> DoctorReport:
    """Run all diagnostic checks against the configured vault.

    Args:
        config: Resolved :class:`EffectiveConfig` from
            :func:`engram.config.loader.load_config`.
        download_model: If True, fetch the embedding model when it is missing and
            load it. The only path that downloads model weights.
        repair: If True, regenerate pending embeddings via reindex --repair.
        remove_orphans: If True (and ``repair`` is True), prune SQLite rows
            whose markdown file is missing.
        embedder_factory: Optional override that returns an :class:`EmbeddingProvider`
            given the config. Defaults to building a :class:`FastEmbedProvider`.
            Tests inject a stub here.
        skip_sync_checks: If True, skip the sync diagnostics. Useful for
            unit tests that target single-vault behavior on non-git vaults.

    Returns:
        :class:`DoctorReport` with one :class:`CheckResult` per check and an
        ``exit_code`` derived from the worst status.
    """
    report = DoctorReport()
    _check_default_user(report, config)
    _check_thoughts_dir(report, config)
    _check_index_dir(report, config)

    storage = _check_sqlite_and_vec(report, config)
    if storage is None:
        return report

    try:
        _check_embedding_dimension_recorded(report, storage, config.embedding_model)
        if embedder_factory is not None:
            try:
                embedder: EmbeddingProvider | None = embedder_factory(config)
                report.add(
                    "embedding_model",
                    CheckStatus.OK,
                    f"model {config.embedding_model!r} (custom factory)",
                )
            except Exception as exc:
                report.add(
                    "embedding_model",
                    CheckStatus.FAIL,
                    "embedder factory raised",
                    detail=str(exc),
                )
                embedder = None
        else:
            embedder = _check_embedding_model(report, config, download=download_model)
        # After the model row, so a --download-model run reports the snapshot it just fetched.
        _check_embedding_cache_integrity(report, config)
        _check_index_disk_consistency(report, storage)
        _check_orphan_sqlite_rows(report, storage)
        _check_orphan_markdown_files(report, storage)
        _check_orphan_tempfiles(report, config)
        _check_pending_embeddings(report, storage)
        _check_fts_index_consistency(report, storage)
        _check_link_index_consistency(report, storage)
        _check_optional_tools(report, config, storage)

        if repair:
            _maybe_repair(report, storage, embedder, remove_orphans=remove_orphans)
    finally:
        storage.close()

    if not skip_sync_checks:
        try:
            run_sync_diagnostics(report, config)
        except Exception as exc:
            _log.exception("sync diagnostics raised: %s", exc)
            report.add(
                "sync_checks_internal",
                CheckStatus.FAIL,
                "sync diagnostics raised an unexpected error",
                detail=str(exc),
            )

    try:
        # Imported lazily: consolidate_checks uses CheckStatus from this module.
        from engram.diagnostics.consolidate_checks import run_consolidate_checks

        run_consolidate_checks(report, config)
    except Exception as exc:
        _log.exception("consolidate diagnostics raised: %s", exc)
        report.add(
            "consolidate_checks_internal",
            CheckStatus.FAIL,
            "consolidate diagnostics raised an unexpected error",
            detail=str(exc),
        )

    try:
        # Imported lazily: daemon_checks uses CheckStatus from this module.
        from engram.diagnostics.daemon_checks import run_daemon_checks

        run_daemon_checks(report, config)
    except Exception as exc:
        _log.exception("daemon diagnostics raised: %s", exc)
        report.add(
            "daemon_checks_internal",
            CheckStatus.FAIL,
            "daemon diagnostics raised an unexpected error",
            detail=str(exc),
        )

    try:
        # Imported lazily: collections_checks uses CheckStatus from this module.
        from engram.diagnostics.collections_checks import check_collection_indexes

        check_collection_indexes(report, config)
    except Exception as exc:
        _log.exception("collection diagnostics raised: %s", exc)
        report.add(
            "collection_checks_internal",
            CheckStatus.FAIL,
            "collection diagnostics raised an unexpected error",
            detail=str(exc),
        )

    return report


# Suppress unused-import lint - gitops is referenced through public
# helpers run inside run_sync_diagnostics.
_ = gitops


__all__ = [
    "CheckResult",
    "CheckStatus",
    "DoctorReport",
    "run_diagnostics",
    "run_sync_diagnostics",
]
