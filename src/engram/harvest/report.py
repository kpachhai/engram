"""Harvest review reports under ``<vault>/.indexes/harvest/``.

Reports hold transcript excerpts, so they live in the per-machine index directory, which
every vault's ``.gitignore`` ignores wholesale: a report can never be committed or synced.
Each report is one JSON file named after its id; ids open with a UTC timestamp, so file
names sort oldest to newest.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Collection
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from engram.errors import HarvestError
from engram.harvest.extract import Proposal
from engram.utils.atomic_write import atomic_write_text

_log = logging.getLogger(__name__)

_REPORT_PREFIX: Final[str] = "report-"
_REPORT_SUFFIX: Final[str] = ".json"
#: A report id is a plain file-name part: no separators, no leading dot.
_REPORT_ID = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]*")
#: Most validation problems one error line names; the rest are counted.
_MAX_PROBLEMS: Final[int] = 3
#: Stands in for a location part that came from the file: a dict key or an unknown field.
_FILE_KEY: Final[str] = "<key>"


class HarvestReport(BaseModel):
    """One scan's proposals, waiting for review and ``engram harvest apply``."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    report_id: str
    created_at: datetime
    #: The vault's name.
    vault: str
    #: File names of the transcripts the scan read.
    sources: list[str]
    proposals: list[Proposal]
    #: Transcript lines the scan could not parse.
    skipped_lines: int
    #: Proposals the duplicate check did not reach before its time limit; apply checks them.
    duplicates_unchecked: int = 0


#: Every field name in a report; any other location part in a validation error is the file's.
_REPORT_FIELDS: Final[frozenset[str]] = frozenset(
    {*HarvestReport.model_fields, *Proposal.model_fields}
)


def harvest_dir(index_dir: Path) -> Path:
    """The per-machine harvest state directory: reports and the scan state."""
    return index_dir / "harvest"


def new_report_id(created_at: datetime) -> str:
    """A fresh report id: the UTC time to the microsecond, then 4 random hex characters."""
    stamp = created_at.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return f"{stamp}-{secrets.token_hex(2)}"


def report_path(index_dir: Path, report_id: str) -> Path:
    """Where the report with ``report_id`` is stored.

    Raises:
        HarvestError: when ``report_id`` is not a plain name.
    """
    if _REPORT_ID.fullmatch(report_id) is None:
        msg = f"{report_id!r} is not a report id"
        raise HarvestError(msg)
    return harvest_dir(index_dir) / f"{_REPORT_PREFIX}{report_id}{_REPORT_SUFFIX}"


def write_report(report: HarvestReport, *, index_dir: Path) -> Path:
    """Write ``report`` atomically and return its path."""
    path = report_path(index_dir, report.report_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    save_report(report, path)
    return path


def save_report(report: HarvestReport, path: Path) -> None:
    """Write ``report`` atomically over the file at ``path``, the one it was loaded from."""
    atomic_write_text(path, report.model_dump_json(indent=2) + "\n")


def load_report(path: Path) -> HarvestReport:
    """Load and validate the report at ``path``.

    Raises:
        HarvestError: when the file is missing, unreadable or not a valid report.
    """
    if not path.is_file():
        msg = f"report not found at {path}; run `engram harvest scan` first"
        raise HarvestError(msg)
    try:
        return HarvestReport.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError) as exc:
        reason = file_error_reason(exc, _REPORT_FIELDS)
        msg = f"report at {path} is unreadable or invalid: {reason}"
        raise HarvestError(msg) from exc


def file_error_reason(exc: Exception, field_names: Collection[str]) -> str:
    """Why a harvest file failed to load, in words that quote nothing inside the file.

    Harvest files hold transcript excerpts and paths, and a validation error's own text
    quotes the input, so it is never used. A validation error becomes each problem's
    location and message, the first ``_MAX_PROBLEMS`` of them; a location part that is not
    one of ``field_names`` or a list index came from the file and shows as ``<key>``.
    """
    if isinstance(exc, ValidationError):
        problems = [
            _problem(error["loc"], error["msg"], field_names)
            for error in exc.errors(include_input=False, include_url=False)
        ]
        reason = "; ".join(problems[:_MAX_PROBLEMS])
        more = len(problems) - _MAX_PROBLEMS
        return f"{reason}; and {more} more" if more > 0 else reason
    if isinstance(exc, UnicodeDecodeError):
        return "not UTF-8 text"
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return type(exc).__name__


def _problem(location: tuple[int | str, ...], message: str, field_names: Collection[str]) -> str:
    parts = [
        str(part) if isinstance(part, int) or part in field_names else _FILE_KEY
        for part in location
    ]
    return f"{'.'.join(parts)}: {message}" if parts else message


def list_reports(index_dir: Path) -> list[Path]:
    """Every report on disk, newest first; empty when there are none."""
    state_dir = harvest_dir(index_dir)
    if not state_dir.is_dir():
        return []
    return sorted(state_dir.glob(f"{_REPORT_PREFIX}*{_REPORT_SUFFIX}"), reverse=True)


def count_pending_proposals(index_dir: Path, *, vault_name: str) -> int:
    """How many proposals still wait for review in the reports for ``vault_name``.

    0 with no reports. A proposal counts when its status is ``pending`` and it duplicates no
    stored thought: ``apply`` skips duplicates by default, so they need no action. Only
    reports scanned for ``vault_name`` count, since ``apply`` refuses any other; a renamed
    vault leaves its old reports uncounted. A report that cannot be read or parsed is
    skipped with one warning, so harvest state never fails a caller such as the session
    brief.
    """
    pending = 0
    for path in list_reports(index_dir):
        try:
            report = load_report(path)
        except HarvestError as exc:
            _log.warning("harvest: skipped a report: %s", exc)
            continue
        if report.vault != vault_name:
            continue
        pending += sum(
            1
            for proposal in report.proposals
            if proposal.status == "pending" and proposal.duplicate_of is None
        )
    return pending


__all__ = [
    "HarvestReport",
    "count_pending_proposals",
    "file_error_reason",
    "harvest_dir",
    "list_reports",
    "load_report",
    "new_report_id",
    "report_path",
    "save_report",
    "write_report",
]
