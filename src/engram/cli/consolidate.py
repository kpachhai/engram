"""``engram consolidate`` - report-then-action curation of the semantic index.

Report mode (default) is zero-vault-mutation: it opens the index read-only
(safe beside a live daemon), runs the detection passes, and writes a JSON
report under ``<vault>/.indexes/consolidate/``. It calls no model and sends
nothing anywhere: candidates are found by similarity and judged by whoever
reads the report.

``--apply`` executes merge proposals only: originals are archived
body-immutably under ``<vault>/archive/`` and the index rows are removed.
It requires the daemon stopped (``engram daemon stop``), holds the vault
lock for the full run, and asks for typed confirmation (``consolidate``).
Stale, recheck-due and contradiction findings are report-only.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import typer

from engram.config.loader import load_config
from engram.config.models import EffectiveConfig
from engram.consolidate.guards import acquire_apply_lock, ensure_vault_applyable
from engram.consolidate.models import (
    ApplyResult,
    ClusterAction,
    ConsolidationReport,
    PassStatus,
)
from engram.consolidate.passes import ReportSettings, generate_report
from engram.consolidate.report import (
    consolidate_state_dir,
    latest_report_path,
    load_report,
    write_report,
)
from engram.errors import (
    ConfigError,
    ConsolidateError,
    VaultReadOnlyError,
)
from engram.errors import IndexError as EngramIndexError
from engram.models.provenance import Provenance
from engram.storage.markdown import read_provenance
from engram.storage.sqlite import open_connection_readonly
from engram.storage.sqlite_queries import list_all_thought_rows

if TYPE_CHECKING:
    import sqlite3

_TYPED_CONFIRMATION_TOKEN = "consolidate"  # noqa: S105 - confirmation word, not a credential

#: Exit codes: 0 complete, 1 error, 2 refused, 3 partially applied.
EXIT_PARTIAL = 3


def _fail(message: str, *, code: int = 2) -> typer.Exit:
    typer.secho(f"engram consolidate: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _load(config_path: Path | None, vault_name: str | None) -> EffectiveConfig:
    try:
        return load_config(explicit_vault_config=config_path, vault_name=vault_name)
    except ConfigError as exc:
        raise _fail(str(exc)) from exc


def _vault_role(config: EffectiveConfig) -> str:
    for mount in config.vaults:
        if mount.name == config.vault_name:
            return mount.role
    if (config.vault_path / ".engram" / "members.yaml").exists():
        # Defense-in-depth: a team vault is a team vault even when the
        # mount metadata is absent (explicit --config path).
        return "team-write"
    return "primary"


def _pass_line(name: str, status: PassStatus) -> str:
    suffix = f" ({status.reason})" if status.reason else ""
    return f"  {name:<16} {status.state.value:<10} {status.done}/{status.total}{suffix}"


def _echo_report_summary(report: ConsolidationReport, report_path: Path) -> None:
    actionable = [c for c in report.clusters if c.action is not ClusterAction.MANUAL_REVIEW]
    reviews = [c for c in report.clusters if c.action is ClusterAction.MANUAL_REVIEW]
    typer.echo(f"Vault: {report.vault_name} (model {report.embedding_model})")
    typer.echo(_pass_line("near-duplicates", report.pass_near_duplicate))
    typer.echo(_pass_line("merge proposals", report.pass_merge))
    typer.echo(_pass_line("stale (age-only)", report.pass_stale))
    typer.echo(_pass_line("contradictions", report.pass_contradiction))
    if report.recheck_candidates:
        typer.echo(
            f"  due for a recheck: {len(report.recheck_candidates)} thought(s) - "
            "confirm each with `engram verify`"
        )
    active_pairs = sum(1 for c in report.contradiction_candidates if c.both_active_decisions)
    if active_pairs:
        typer.echo(
            f"  {active_pairs} contradiction candidate(s) pair two active Decisions; "
            "settle those first"
        )
    exclusions = report.exclusions
    if exclusions.pending_embeddings or exclusions.failed_embeddings:
        typer.echo(
            f"  excluded: {exclusions.pending_embeddings} pending / "
            f"{exclusions.failed_embeddings} failed embeddings - "
            "run `engram doctor --repair` first for full coverage"
        )
    if exclusions.block_thoughts:
        typer.echo(
            f"  excluded from contradiction candidates: {exclusions.block_thoughts} "
            "block-portability thought(s)"
        )
    if exclusions.future_dated:
        typer.echo(
            f"  data quality: {exclusions.future_dated} future-dated thought(s); "
            "check machine clocks"
        )
    if exclusions.prefix_excluded:
        names = ", ".join(report.exclude_prefixes)
        typer.echo(
            f"  excluded from similarity passes: {exclusions.prefix_excluded} "
            f"thought(s) under {names} - override with --prefix or --exclude-prefix"
        )
    typer.echo(
        f"Proposals: {len(actionable)} actionable, {len(reviews)} manual-review, "
        f"{len(report.stale_candidates)} stale candidate(s), "
        f"{len(report.contradiction_candidates)} contradiction candidate(s)"
    )
    typer.echo(f"Report: {report_path}")
    if actionable:
        typer.echo("Review the report, then run `engram consolidate --apply`.")


def register(app: typer.Typer) -> None:
    """Attach the ``consolidate`` subcommand."""

    @app.command(name="consolidate")
    def consolidate_cmd(
        apply: bool = typer.Option(
            False,
            "--apply",
            help=(
                "Execute the merge proposals from a report (default: newest). "
                "Requires the daemon stopped; archives originals under "
                "<vault>/archive/ and curates the index."
            ),
        ),
        report_path_opt: Path | None = typer.Option(  # noqa: B008
            None,
            "--report",
            help="Apply a specific report file instead of the newest one.",
        ),
        threshold: float = typer.Option(
            0.93,
            "--threshold",
            min=0.0,
            max=1.0,
            help=(
                "Near-duplicate similarity threshold. Pairs between "
                "--contradiction-threshold and this value are listed as "
                "contradiction candidates instead of near-duplicates."
            ),
        ),
        contradiction_threshold: float = typer.Option(
            0.75,
            "--contradiction-threshold",
            min=0.0,
            max=1.0,
            help="Lower bound of the contradiction candidate band.",
        ),
        stale_days: int = typer.Option(
            180,
            "--stale-days",
            min=1,
            help="Age threshold for stale candidates (age-only; report-only).",
        ),
        max_cluster_size: int = typer.Option(
            12,
            "--max-cluster-size",
            min=2,
            help="Clusters larger than this become manual-review, never auto-merged.",
        ),
        prefix: str | None = typer.Option(
            None,
            "--prefix",
            help="Scope the run to one prefix (e.g. Lesson).",
        ),
        exclude_prefix: list[str] = typer.Option(  # noqa: B008
            ["Session Summary"],
            "--exclude-prefix",
            help=(
                "Prefix(es) the similarity passes skip (near-dup clustering + "
                "contradiction candidates); exact-duplicate and staleness passes "
                "still cover them. Repeat to extend. Ignored when --prefix "
                "scopes the run explicitly."
            ),
        ),
        yes: bool = typer.Option(
            False,
            "--yes",
            help="Skip the typed-confirmation prompt on --apply (CI/scripts).",
        ),
        config_path: Path | None = typer.Option(  # noqa: B008
            None,
            "--config",
            help="Path to a vault's engram.config.yaml; bypasses per-user vaults: list.",
        ),
        vault_name: str | None = typer.Option(
            None,
            "--vault",
            help="Which vault from the per-user vaults: list to target.",
        ),
    ) -> None:
        """Detect near-duplicates, stale thoughts, and contradictions; curate on --apply.

        Report mode never mutates the vault. --apply executes merge proposals
        only (exact-duplicate keep-newest, plus any merge whose draft was
        written into the report): originals
        move to <vault>/archive/ with their bodies untouched, and only the
        SQLite index is curated. Archiving is NOT deletion - archived content
        stays in archive/ and in git history.
        """
        config = _load(config_path, vault_name)
        if apply:
            _run_apply_mode(config, report_path_opt, yes=yes)
            return
        settings = ReportSettings(
            near_dup_threshold=threshold,
            contradiction_threshold=contradiction_threshold,
            stale_days=stale_days,
            max_cluster_size=max_cluster_size,
            prefix=prefix,
            exclude_prefixes=tuple(exclude_prefix),
        )
        _run_report_mode(config, settings)


def _run_report_mode(config: EffectiveConfig, settings: ReportSettings) -> None:
    db_path = config.index_dir / "engram.db"
    try:
        conn = open_connection_readonly(db_path)
    except EngramIndexError as exc:
        raise _fail(str(exc)) from exc
    try:
        try:
            report = generate_report(
                conn=conn,
                vault_name=config.vault_name,
                configured_model=config.embedding_model,
                now=datetime.now(UTC),
                settings=settings,
                provenance=vault_provenance(conn, config.thoughts_dir, prefix=settings.prefix),
            )
        except ConsolidateError as exc:
            raise _fail(str(exc)) from exc
    finally:
        conn.close()
    report_path = write_report(report, index_dir=config.index_dir)
    _echo_report_summary(report, report_path)


def vault_provenance(
    conn: sqlite3.Connection, thoughts_dir: Path, *, prefix: str | None = None
) -> dict[str, Provenance]:
    """What each indexed thought's frontmatter records about its provenance.

    Reads frontmatter only; a thought whose file is missing or records nothing is left
    out, so the report treats it as having no provenance.
    """
    found: dict[str, Provenance] = {}
    for row in list_all_thought_rows(conn, prefix=prefix):
        record = read_provenance(thoughts_dir / str(row["file_path"]))
        if record is not None and not record.is_empty:
            found[str(row["id"])] = record
    return found


def _run_apply_mode(config: EffectiveConfig, report_path_opt: Path | None, *, yes: bool) -> None:
    from engram.consolidate.apply import apply_report
    from engram.embedding.fastembed import FastEmbedProvider
    from engram.storage.facade import VaultStorage

    try:
        ensure_vault_applyable(role=_vault_role(config), vault_path=config.vault_path)
    except (VaultReadOnlyError, ConsolidateError) as exc:
        raise _fail(str(exc)) from exc

    resolved_report_path = report_path_opt or latest_report_path(config.index_dir)
    if resolved_report_path is None:
        raise _fail("no report found; run `engram consolidate` first")
    try:
        report = load_report(resolved_report_path)
    except ConsolidateError as exc:
        raise _fail(str(exc)) from exc
    if report.vault_name != config.vault_name:
        raise _fail(
            f"report was generated for vault {report.vault_name!r}, "
            f"not {config.vault_name!r}; re-run `engram consolidate`"
        )

    actionable = [c for c in report.clusters if c.action is not ClusterAction.MANUAL_REVIEW]
    if not actionable:
        typer.echo("Nothing to apply: the report has no actionable proposals.")
        raise typer.Exit(0)

    merges = sum(1 for c in actionable if c.action is ClusterAction.MERGE)
    keeps = len(actionable) - merges
    archived_count = sum(
        len(c.members) if c.action is ClusterAction.MERGE else len(c.members) - 1
        for c in actionable
    )
    typer.echo(
        f"About to apply {merges} merge(s) + {keeps} keep-newest cluster(s); "
        f"{archived_count} original(s) will be archived to "
        f"{config.vault_path / 'archive'} (bodies untouched; this is NOT deletion)."
    )
    if not yes:
        typed = typer.prompt(
            "Type 'consolidate' to proceed, or Ctrl-C to abort",
            default="",
            show_default=False,
        )
        if typed != _TYPED_CONFIRMATION_TOKEN:
            typer.secho("Aborted.", fg=typer.colors.YELLOW, err=True)
            raise typer.Exit(1)

    try:
        lock = acquire_apply_lock(config.vault_path)
    except ConsolidateError as exc:
        raise _fail(str(exc)) from exc

    try:
        try:
            storage = VaultStorage(
                thoughts_dir=config.thoughts_dir,
                index_db_path=config.index_dir / "engram.db",
                embedding_dim=FastEmbedProvider(model_name=config.embedding_model).dimension,
                embedding_model_name=config.embedding_model,
                vault_name=config.vault_name,
                vault_root=config.vault_path,
            )
        except EngramIndexError as exc:
            raise _fail(str(exc)) from exc

        embedder = FastEmbedProvider(model_name=config.embedding_model)

        def _embed(content: str) -> list[float]:
            return embedder.embed(content)

        try:
            result = apply_report(
                storage=storage,
                report=report,
                report_path=resolved_report_path,
                archive_dir=storage.archive_dir,
                journal_dir=consolidate_state_dir(config.index_dir),
                embed_fn=_embed,
                now=datetime.now(UTC),
                commit=True,
            )
        finally:
            storage.close()
    finally:
        lock.release()

    typer.echo(
        f"Applied {result.applied} cluster(s); skipped {result.skipped}; failed {result.failed}."
    )
    if result.commit:
        typer.echo(f"Consolidation commit: {result.commit}")
    elif result.applied:
        typer.echo("Vault is not a git repository; archive applied on disk, no commit.")
    for line in unmoved_links_lines(result):
        typer.secho(line, fg=typer.colors.YELLOW, err=True)
    if result.skipped or result.failed:
        typer.echo(
            "Some proposals did not apply (vault changed since the report, or "
            "errors occurred); re-run `engram consolidate` for a fresh report."
        )
        raise typer.Exit(EXIT_PARTIAL)


def unmoved_links_lines(result: ApplyResult) -> list[str]:
    """One line per archived thought whose incoming links could not be re-pointed.

    The cluster is complete and will not be retried, so each line says what to run by hand.
    """
    lines: list[str] = []
    for archived_id, sources in sorted(result.unmoved_links.items()):
        replacement = result.id_map.get(archived_id, "its replacement")
        lines.append(
            f"note: the links of {', '.join(sources)} still point at archived thought "
            f"{archived_id}: their files could not be rewritten. Point them at {replacement} "
            "with link_thoughts (remove the old link, add the new one), or fix the file's "
            "links frontmatter and run `engram reindex`."
        )
    return lines


__all__ = ["register", "unmoved_links_lines"]
