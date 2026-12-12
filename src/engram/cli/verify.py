"""``engram verify`` - record that a thought's evidence was checked.

engram reads no source. Whoever runs this has checked that the thought's sources still say
what it says; the command records it by moving their ``checked_at`` to now. It can add a
source, set a new ``recheck_after`` or ``recheck_when``, and set a Decision's ``status``.
The MCP tool ``verify_thought`` does the same from a client.

Only the provenance frontmatter is rewritten: the claim did not change, so ``updated_at``,
the content and the index stay as they are.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import get_args
from uuid import UUID

import typer
from pydantic import ValidationError

from engram.config.loader import load_config
from engram.embedding.fastembed import FastEmbedProvider
from engram.errors import ConfigError, ThoughtNotFoundError, VaultError
from engram.errors import IndexError as EngramIndexError
from engram.models.provenance import (
    MAX_RECHECK_WHEN_CHARS,
    DecisionStatus,
    RecordedSource,
    SourceInput,
    SourceKind,
)
from engram.storage.facade import VaultStorage
from engram.utils.lock import serve_lock_metadata

_KINDS = get_args(SourceKind)
_STATUSES = get_args(DecisionStatus)
_ADD_HELP = f"Record a source that was checked; KIND is one of {', '.join(_KINDS)}."
_STATUS_HELP = f"A Decision's status: {', '.join(_STATUSES)}."


def _fail(message: str, code: int = 2) -> typer.Exit:
    typer.secho(f"engram verify: {message}", fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def _parse_added(values: list[str], now: datetime) -> list[RecordedSource]:
    """``KIND=REF`` values as sources checked ``now``."""
    added: list[RecordedSource] = []
    for value in values:
        kind, sep, ref = value.partition("=")
        if not sep or kind not in _KINDS:
            msg = f"--add takes KIND=REF with KIND one of {', '.join(_KINDS)}: {value!r}"
            raise _fail(msg)
        try:
            source = SourceInput.model_validate({"ref": ref, "kind": kind})
        except ValidationError as exc:
            raise _fail(f"--add {value!r}: {exc.errors()[0]['msg']}") from exc
        added.append(source.recorded(now))
    return added


def _parse_date(value: str | None) -> date | None:
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise _fail(f"--recheck-after takes a date, YYYY-MM-DD: {value!r}") from exc


def register(app: typer.Typer) -> None:
    """Attach the ``verify`` subcommand."""

    @app.command(name="verify")
    def verify_cmd(
        thought_id: str = typer.Argument(..., metavar="ID", help="UUID of the thought."),
        refs: list[str] = typer.Option(  # noqa: B008
            [],
            "--ref",
            help="A recorded source that was checked; repeatable. Default: all of them.",
        ),
        added: list[str] = typer.Option(  # noqa: B008
            [],
            "--add",
            metavar="KIND=REF",
            help=_ADD_HELP,
        ),
        recheck_after: str | None = typer.Option(
            None, "--recheck-after", metavar="YYYY-MM-DD", help="When to check again."
        ),
        recheck_when: str | None = typer.Option(
            None, "--recheck-when", help="A condition for checking again, in words."
        ),
        status: str | None = typer.Option(None, "--status", help=_STATUS_HELP),
        config_path: Path | None = typer.Option(  # noqa: B008
            None,
            "--config",
            help="Path to a vault's engram.config.yaml; bypasses per-user vaults: list.",
        ),
        vault_name: str | None = typer.Option(
            None, "--vault", help="Which vault from the per-user vaults: list to target."
        ),
    ) -> None:
        """Record that a thought's sources were checked and still say what it says."""
        try:
            parsed_id = UUID(thought_id)
        except ValueError as exc:
            raise _fail(f"invalid UUID: {thought_id!r}") from exc
        if status is not None and status not in _STATUSES:
            raise _fail(f"--status takes one of {', '.join(_STATUSES)}: {status!r}")
        if recheck_when is not None and not (
            0 < len(recheck_when.strip()) <= MAX_RECHECK_WHEN_CHARS
        ):
            raise _fail(f"--recheck-when takes 1 to {MAX_RECHECK_WHEN_CHARS} characters")
        now = datetime.now(UTC)
        sources = _parse_added(added, now)
        after = _parse_date(recheck_after)

        try:
            config = load_config(explicit_vault_config=config_path, vault_name=vault_name)
        except ConfigError as exc:
            raise _fail(str(exc)) from exc

        # The serve loop owns the index while it holds the lock; a client reaches the same
        # write through the verify_thought tool instead.
        lock_meta = serve_lock_metadata(config.vault_path)
        if lock_meta is not None:
            msg = (
                f"vault lock at {config.index_dir / 'engram.lock'} is held "
                f"(pid={lock_meta.get('pid', '?')}); stop the serve loop first "
                "(`engram daemon stop`), or call the verify_thought tool from a client."
            )
            raise _fail(msg)

        embedder = FastEmbedProvider(model_name=config.embedding_model)
        try:
            storage = VaultStorage(
                thoughts_dir=config.thoughts_dir,
                index_db_path=config.index_dir / "engram.db",
                embedding_dim=embedder.dimension,
                embedding_model_name=config.embedding_model,
                vault_name=config.vault_name,
                vault_root=config.vault_path,
            )
        except EngramIndexError as exc:
            raise _fail(str(exc)) from exc

        try:
            result = storage.verify(
                parsed_id,
                refs=refs,
                sources=sources,
                recheck_after=after,
                recheck_when=recheck_when.strip() if recheck_when else None,
                status=status,
                now=now,
            )
        except ThoughtNotFoundError as exc:
            raise _fail(f"not found: no thought with id={parsed_id}", 1) from exc
        except (ValueError, VaultError) as exc:
            raise _fail(str(exc)) from exc
        finally:
            storage.close()

        provenance = result.provenance
        checked = ", ".join(result.checked) or "no source"
        typer.echo(f"Verified {result.thought_id}: checked {checked}.")
        typer.echo(f"freshness: {provenance.freshness(now.date())}")
        if provenance.recheck_after is not None:
            typer.echo(f"recheck_after: {provenance.recheck_after.isoformat()}")
        if provenance.recheck_when is not None:
            typer.echo(f"recheck_when: {provenance.recheck_when}")
        if provenance.status is not None:
            typer.echo(f"status: {provenance.status}")


__all__ = ["register"]
