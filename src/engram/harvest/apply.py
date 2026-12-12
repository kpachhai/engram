"""Apply a harvest report: capture the accepted proposals and record each outcome in it.

Captures go through the ``capture_thought`` tool of an MCP server, never through a writable
connection of this process: the CLI runs ``engram serve``, which reaches the vault's daemon
or spawns one. Each capture names the vault the report was scanned for, so routing rules
never send it elsewhere. A proposal is marked ``applied`` only with the thought id the server
answered; any other result marks it ``failed`` with a one-line error and the run goes on. The
report is rewritten after every proposal that changed, so an interrupted run leaves statuses
that match what the vault was given, and only one apply runs on a report at a time.

A scan's duplicate marks are as old as the scan. Before the first capture, the proposals the
run would send are marked again against the vault as it is then: a capture of content the
vault already holds would tighten the stored thought's tier and add the harvest tag to it.
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any, Final, Literal, Protocol

import anyio
import httpx
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from mcp.shared.exceptions import McpError
from mcp.types import CONNECTION_CLOSED

from engram.errors import HarvestError
from engram.harvest.extract import Proposal
from engram.harvest.report import HarvestReport, load_report, save_report
from engram.harvest.scan import DuplicateLookup, stored_duplicate
from engram.harvest.state import apply_lock

#: Longest an apply waits for another apply of the same report to end.
APPLY_LOCK_TIMEOUT_SECONDS: Final[float] = 30.0
#: Longest ``engram serve`` may take to start (spawning a daemon included), and separately
#: to answer one capture; a server that hangs fails the proposal instead of holding the
#: report forever.
SERVE_TIMEOUT_SECONDS: Final[float] = 120.0
#: Every harvested thought is captured with this tag and this source.
HARVEST_TAG: Final[str] = "harvested"
HARVEST_SOURCE: Final[str] = "harvest"

_CAPTURE_TOOL: Final[str] = "capture_thought"
_SERVE_PREFIX: Final[str] = "engram serve: "
_REDACTED_TEXT: Final[str] = "<proposal text>"
#: Longest error line kept in a report, cut lines included.
_ERROR_MAX_CHARS: Final[int] = 300
_CUT_MARK: Final[str] = "..."

OutcomeKind = Literal["applied", "failed", "skipped", "rejected"]


class CaptureSink(Protocol):
    """Where accepted proposals are captured."""

    async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
        """Capture ``content`` with ``metadata``; return the ``capture_thought`` response."""
        ...


@dataclass(frozen=True)
class ProposalOutcome:
    """What one run did with one proposal."""

    proposal_id: str
    outcome: OutcomeKind
    #: The thought id when applied, the error when failed, the reason when skipped.
    detail: str | None = None
    #: The vault already held this content; the id is the stored thought's.
    deduplicated: bool = False


@dataclass(frozen=True)
class ApplyResult:
    """The outcome of every proposal a run touched, in report order, and the report path."""

    report_path: Path
    outcomes: tuple[ProposalOutcome, ...]

    @property
    def applied(self) -> int:
        """Proposals captured by this run, duplicates of stored thoughts included."""
        return self._count("applied")

    @property
    def failed(self) -> int:
        """Proposals whose capture failed; the next run tries them again."""
        return self._count("failed")

    @property
    def skipped(self) -> int:
        """Selected proposals left alone: applied or rejected before, or duplicates."""
        return self._count("skipped")

    @property
    def rejected(self) -> int:
        """Proposals this run marked rejected."""
        return self._count("rejected")

    def _count(self, kind: OutcomeKind) -> int:
        return sum(1 for outcome in self.outcomes if outcome.outcome == kind)


@dataclass(frozen=True)
class _Selection:
    accept: tuple[str, ...]
    accept_all: bool
    reject: tuple[str, ...]
    include_duplicates: bool

    def wants(self, proposal_id: str) -> bool:
        return self.accept_all or proposal_id in self.accept


async def apply_report(
    report_path: Path,
    *,
    accept: Sequence[str] | None = None,
    accept_all: bool = False,
    reject: Sequence[str] = (),
    include_duplicates: bool = False,
    sink: CaptureSink,
    find_duplicate: DuplicateLookup | None = None,
    on_outcome: Callable[[ProposalOutcome], None] | None = None,
) -> ApplyResult:
    """Capture the selected proposals of the report at ``report_path`` through ``sink``.

    ``accept_all`` selects every proposal not rejected and ``accept`` the listed ids, a
    rejected one included. An applied proposal is never sent again, a failed one is tried
    again, and a duplicate of a stored thought is skipped unless ``include_duplicates``.
    ``reject`` marks proposals rejected without capturing them. Every id is checked against
    the report before anything is captured. With ``find_duplicate``, each proposal the run
    would send is marked again with it before the first capture, and the fresh marks are
    written to the report; without it the scan's marks stand. ``on_outcome`` is called with
    each outcome as soon as the report on disk records it.

    Raises:
        HarvestError: when the selection is invalid or names an id the report lacks, the
            report cannot be read, or another apply still holds the report after
            ``APPLY_LOCK_TIMEOUT_SECONDS``; nothing is captured or rewritten then. Also when
            the report cannot be rewritten mid-run; outcomes reported before it stand.
    """
    selection = _selection(accept or (), accept_all, reject, include_duplicates)
    # Nothing else runs on the event loop before the lock is held, so its blocking wait
    # holds nothing up.
    with apply_lock(report_path, timeout=APPLY_LOCK_TIMEOUT_SECONDS):
        report = load_report(report_path)
        _check_known(report, selection)
        if find_duplicate is not None and _mark_again(report, selection, find_duplicate):
            _rewrite(report, report_path)
        outcomes: list[ProposalOutcome] = []
        for index, proposal in enumerate(report.proposals):
            if proposal.proposal_id in selection.reject:
                outcome = _reject(report, index)
            elif selection.wants(proposal.proposal_id):
                named = proposal.proposal_id in selection.accept
                outcome = await _accept(report, index, selection.include_duplicates, named, sink)
            else:
                continue
            if report.proposals[index] is not proposal:
                _rewrite(report, report_path)
            outcomes.append(outcome)
            if on_outcome is not None:
                on_outcome(outcome)
    return ApplyResult(report_path=report_path, outcomes=tuple(outcomes))


def _rewrite(report: HarvestReport, path: Path) -> None:
    try:
        save_report(report, path)
    except OSError as exc:
        msg = f"could not rewrite the report {path}: {exc.strerror or exc}"
        raise HarvestError(msg) from exc


def _selection(
    accept: Sequence[str], accept_all: bool, reject: Sequence[str], include_duplicates: bool
) -> _Selection:
    accepted = tuple(dict.fromkeys(accept))
    rejected = tuple(dict.fromkeys(reject))
    if accepted and accept_all:
        msg = "give --accept or --all, not both"
        raise HarvestError(msg)
    if not (accepted or accept_all or rejected):
        msg = "give --accept ID[,ID...] or --all, or --reject ID[,ID...] alone"
        raise HarvestError(msg)
    both = [pid for pid in accepted if pid in rejected]
    if both:
        msg = f"{', '.join(both)} given to both --accept and --reject"
        raise HarvestError(msg)
    return _Selection(accepted, accept_all, rejected, include_duplicates)


def _check_known(report: HarvestReport, selection: _Selection) -> None:
    known = {proposal.proposal_id for proposal in report.proposals}
    named = dict.fromkeys([*selection.accept, *selection.reject])
    unknown = [pid for pid in named if pid not in known]
    if unknown:
        msg = f"report {report.report_id} has no proposal {', '.join(unknown)}"
        raise HarvestError(msg)


def _mark_again(
    report: HarvestReport, selection: _Selection, find_duplicate: DuplicateLookup
) -> bool:
    """Mark each proposal the run would send against the vault now; True when one changed."""
    changed = False
    for index, proposal in enumerate(report.proposals):
        if not _would_send(proposal, selection):
            continue
        fresh = stored_duplicate(proposal, find_duplicate)
        if fresh != proposal.duplicate_of:
            report.proposals[index] = proposal.model_copy(update={"duplicate_of": fresh})
            changed = True
    return changed


def _would_send(proposal: Proposal, selection: _Selection) -> bool:
    """Whether the run sends ``proposal`` unless it duplicates a stored thought."""
    pid = proposal.proposal_id
    if pid in selection.reject or not selection.wants(pid):
        return False
    named = pid in selection.accept
    return _skip_reason(proposal, include_duplicates=True, named=named) is None


def _reject(report: HarvestReport, index: int) -> ProposalOutcome:
    proposal = report.proposals[index]
    if proposal.status == "applied":
        reason = f"already applied as {proposal.applied_id}; not rejected"
        return ProposalOutcome(proposal.proposal_id, "skipped", reason)
    if proposal.status != "rejected":
        report.proposals[index] = proposal.model_copy(update={"status": "rejected", "error": None})
    return ProposalOutcome(proposal.proposal_id, "rejected")


async def _accept(
    report: HarvestReport, index: int, include_duplicates: bool, named: bool, sink: CaptureSink
) -> ProposalOutcome:
    proposal = report.proposals[index]
    reason = _skip_reason(proposal, include_duplicates=include_duplicates, named=named)
    if reason is not None:
        return ProposalOutcome(proposal.proposal_id, "skipped", reason)
    try:
        response = await sink.capture(proposal.content, _metadata(proposal, report.vault))
        thought_id = _thought_id(response)
    except Exception as exc:  # a failed capture is that proposal's failure; the run goes on
        error = _error_line(exc, proposal.content)
        report.proposals[index] = proposal.model_copy(update={"status": "failed", "error": error})
        return ProposalOutcome(proposal.proposal_id, "failed", error)
    report.proposals[index] = proposal.model_copy(
        update={"status": "applied", "applied_id": thought_id, "error": None}
    )
    deduplicated = response.get("deduplicated") is True
    return ProposalOutcome(proposal.proposal_id, "applied", thought_id, deduplicated)


def _skip_reason(proposal: Proposal, *, include_duplicates: bool, named: bool) -> str | None:
    """Why a selected proposal is not captured; ``named`` when ``--accept`` listed it."""
    if proposal.status == "applied":
        return f"already applied as {proposal.applied_id}; not sent again"
    if proposal.status == "rejected" and not named:
        return "rejected earlier"
    if proposal.duplicate_of is not None and not include_duplicates:
        return (
            f"duplicate of stored thought {proposal.duplicate_of}; "
            "pass --include-duplicates to capture it anyway"
        )
    if proposal.grounded is False and not named:
        return "quote not found in the transcript; name it with --accept to capture it anyway"
    return None


def _metadata(proposal: Proposal, vault: str) -> dict[str, Any]:
    """The capture metadata: the proposal's prefix and tier, the harvest marks, the vault.

    ``vault`` is the report's: an explicit target wins over routing rules, so a harvested
    thought lands in the vault the scan ran for. The transcript the proposal came from is
    recorded as its source; with no ``checked_at`` the server stamps the capture time, since
    accepting a proposal in review is the check. A grounded proposal's quote goes on that
    source, so the thought keeps the passage it rests on.
    """
    source: dict[str, Any] = {"ref": transcript_ref(proposal), "kind": "transcript"}
    if proposal.grounded is True and proposal.quote:
        source["quote"] = proposal.quote
    return {
        "prefix": proposal.prefix,
        "portability": proposal.portability,
        "tags": [HARVEST_TAG],
        "source": HARVEST_SOURCE,
        "vault": vault,
        "sources": [source],
    }


def transcript_ref(proposal: Proposal) -> str:
    """Where in a transcript a proposal came from: the file name, then session and message.

    ``<file>#session=<id>&message=<id>``, each part left out when the transcript gave none.
    Only the file name is kept, as the report keeps it, so no local path leaves the machine.
    """
    parts = [
        f"{key}={value}"
        for key, value in (("session", proposal.session_id), ("message", proposal.message_id))
        if value
    ]
    return f"{proposal.transcript}#{'&'.join(parts)}" if parts else proposal.transcript


def _thought_id(response: dict[str, Any]) -> str:
    """The thought id in a ``capture_thought`` response.

    Raises:
        HarvestError: when the response has no id or the id is not a UUID.
    """
    raw = response.get("id")
    if not isinstance(raw, str):
        msg = f"{_CAPTURE_TOOL} answered without a thought id"
        raise HarvestError(msg)
    try:
        uuid.UUID(raw)
    except ValueError as exc:
        msg = f"{_CAPTURE_TOOL} answered with an id that is not a UUID"
        raise HarvestError(msg) from exc
    return raw


def _error_line(exc: Exception, content: str) -> str:
    """``exc``'s message as one capped line, its type name when it has none.

    The report keeps the proposal's text in its own field; an error that quoted it would
    hold a second copy where no one reviews it. The guard is an exact match: the whole of
    ``content``, whitespace collapsed, is replaced, and a fragment of it is not recognised.
    The cap at ``_ERROR_MAX_CHARS`` keeps such a fragment, or any long message, short.
    """
    return _clean_line(str(exc), content) or type(exc).__name__


def _clean_line(text: str, content: str) -> str:
    """``text`` on one line, ``content`` replaced, cut to ``_ERROR_MAX_CHARS`` with ``...``."""
    line = " ".join(text.split())
    flat = " ".join(content.split())
    if flat:
        line = line.replace(flat, _REDACTED_TEXT)
    if len(line) > _ERROR_MAX_CHARS:
        line = line[: _ERROR_MAX_CHARS - len(_CUT_MARK)] + _CUT_MARK
    return line


def serve_command(*, config_path: Path | None, vault_name: str | None) -> list[str]:
    """The ``engram serve`` command line for this engram, with the vault flags passed on.

    ``python -m engram`` with this interpreter runs the engram this process imported, not
    whichever ``engram`` is first on PATH; the proxy's daemon spawn follows the same rule.
    """
    command = [sys.executable, "-m", "engram", "serve"]
    if config_path is not None:
        command += ["--config", str(config_path)]
    if vault_name is not None:
        command += ["--vault", vault_name]
    return command


class McpClientSink:
    """Captures through the ``capture_thought`` tool of a connected MCP client."""

    def __init__(self, client: Client[Any], *, timeout: float | None = None) -> None:
        """Capture through ``client``, which the caller connects and closes.

        ``timeout`` bounds each call; None leaves the client's own.
        """
        self._client = client
        self._timeout = timeout

    async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
        """Call ``capture_thought``; a tool error raises, as the client reports it."""
        arguments = {"content": content, "metadata": metadata}
        result = await self._client.call_tool(_CAPTURE_TOOL, arguments, timeout=self._timeout)
        data = result.structured_content
        if not isinstance(data, dict):
            msg = f"{_CAPTURE_TOOL} answered without a structured result"
            raise HarvestError(msg)
        return data


class McpServeSink:
    """Captures through ``engram serve`` over stdio, started on the first capture.

    ``command`` runs serve with its arguments; :func:`serve_command` builds it. Serve gets
    this process's environment, so it resolves the same per-user config and a daemon it
    spawns finds the same model cache. Once serve fails to start, or stops answering (a
    call times out or the connection closes), that capture fails and so does every later
    one, at once and with the same message, without calling serve again. Leaving the
    ``async with`` block stops serve; a daemon it spawned keeps running.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        timeout: float = SERVE_TIMEOUT_SECONDS,
        init_timeout: float = SERVE_TIMEOUT_SECONDS,
    ) -> None:
        """Run ``command`` on the first capture.

        ``init_timeout`` bounds serve's start, its handshake included, and ``timeout`` each
        call after it.
        """
        if not command:
            msg = "the engram serve command is empty"
            raise ValueError(msg)
        self._command = list(command)
        self._timeout = timeout
        self._init_timeout = init_timeout
        self._stack = contextlib.AsyncExitStack()
        self._sink: McpClientSink | None = None
        self._stderr: IO[str] | None = None
        #: Why serve cannot be used any more; every capture fails with it once set.
        self._unusable: str | None = None

    async def __aenter__(self) -> McpServeSink:
        """Start nothing yet; serve starts on the first capture."""
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        """Stop serve, if it was started."""
        await self._stack.aclose()

    async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
        """Capture through serve, starting it first when this is the first capture."""
        sink = await self._started()
        try:
            return await sink.capture(content, metadata)
        except Exception as exc:
            stall = _stall_kind(exc)
            if stall is None:  # the server answered with an error: this proposal's alone
                raise
            cause = self._last_stderr_line(content) or self._quiet_cause(stall)
            self._unusable = f"engram serve stopped answering: {cause}"
            raise HarvestError(self._unusable) from exc

    async def _started(self) -> McpClientSink:
        if self._unusable is not None:
            raise HarvestError(self._unusable)
        if self._sink is not None:
            return self._sink
        # The exit stack closes the file when serve is stopped.
        stderr_file = tempfile.TemporaryFile("w+", encoding="utf-8")  # noqa: SIM115
        self._stderr = self._stack.enter_context(stderr_file)
        transport = StdioTransport(
            self._command[0],
            self._command[1:],
            env=dict(os.environ),
            keep_alive=False,
            log_file=self._stderr,
        )
        # The client sets no read timeout of its own: one would bound the handshake too,
        # which ``init_timeout`` bounds alone. Each capture call gets ``timeout``.
        client = Client(transport, init_timeout=self._init_timeout)
        try:
            await self._stack.enter_async_context(client)
        except Exception as exc:  # whatever stopped serve starting fails every capture
            self._unusable = self._start_failure(exc)
            raise HarvestError(self._unusable) from exc
        self._sink = McpClientSink(client, timeout=self._timeout)
        return self._sink

    def _start_failure(self, exc: Exception) -> str:
        """Why serve did not start: its last stderr line, a timeout, or the client's error."""
        line = self._last_stderr_line("")
        if line:
            return f"engram serve did not start: {line}"
        if _is_timeout(exc):
            return f"engram serve did not answer within {self._init_timeout:g} s"
        return f"engram serve did not start: {_error_line(exc, '')}"

    def _quiet_cause(self, stall: _StallKind) -> str:
        """Why serve stopped answering when it wrote nothing to stderr."""
        if stall == "timeout":
            return f"no answer within {self._timeout:g} s"
        return "connection closed"

    def _last_stderr_line(self, content: str) -> str | None:
        """Serve's last non-empty stderr line, cleaned like an error; None when it wrote none."""
        if self._stderr is None:
            return None
        self._stderr.seek(0)
        lines = [line.strip() for line in self._stderr.read().splitlines() if line.strip()]
        if not lines:
            return None
        return _clean_line(lines[-1].removeprefix(_SERVE_PREFIX), content)


_StallKind = Literal["timeout", "closed"]


def _stall_kind(exc: BaseException) -> _StallKind | None:
    """Whether ``exc`` means serve stopped answering: a call timed out or the pipe closed."""
    if isinstance(exc, McpError):
        if exc.error.code == httpx.codes.REQUEST_TIMEOUT:
            return "timeout"
        return "closed" if exc.error.code == CONNECTION_CLOSED else None
    if isinstance(exc, TimeoutError):
        return "timeout"
    closed = (anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream)
    return "closed" if isinstance(exc, closed) else None


def _is_timeout(exc: BaseException) -> bool:
    """Whether a timeout is ``exc`` or anywhere in its chain of causes."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if _stall_kind(current) == "timeout":
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


__all__ = [
    "APPLY_LOCK_TIMEOUT_SECONDS",
    "HARVEST_SOURCE",
    "HARVEST_TAG",
    "SERVE_TIMEOUT_SECONDS",
    "ApplyResult",
    "CaptureSink",
    "McpClientSink",
    "McpServeSink",
    "OutcomeKind",
    "ProposalOutcome",
    "apply_report",
    "serve_command",
]
