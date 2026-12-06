"""Harvest: read agent session transcripts, propose memories from them, apply the accepted."""

from __future__ import annotations

from engram.harvest.apply import (
    ApplyResult,
    CaptureSink,
    McpClientSink,
    McpServeSink,
    ProposalOutcome,
    apply_report,
    serve_command,
)
from engram.harvest.extract import (
    Proposal,
    extract_capture_calls,
    extract_marked,
    proposal_id_for,
    propose,
)
from engram.harvest.ground import (
    ClientProposal,
    ProposeOutcome,
    load_client_proposals,
    propose_from_client,
)
from engram.harvest.redact import redact
from engram.harvest.report import (
    HarvestReport,
    count_pending_proposals,
    harvest_dir,
    list_reports,
    load_report,
    new_report_id,
    report_path,
    save_report,
    write_report,
)
from engram.harvest.scan import (
    DuplicateLookup,
    ScanOutcome,
    scan_transcripts,
    vault_duplicate_lookup,
)
from engram.harvest.state import ScannedFile, ScanState, apply_lock, scan_lock
from engram.harvest.transcripts import (
    CaptureCall,
    ParsedTranscript,
    Turn,
    detect_format,
    iter_transcript_files,
    parse_transcript,
)

__all__ = [
    "ApplyResult",
    "CaptureCall",
    "CaptureSink",
    "ClientProposal",
    "DuplicateLookup",
    "HarvestReport",
    "McpClientSink",
    "McpServeSink",
    "ParsedTranscript",
    "Proposal",
    "ProposalOutcome",
    "ProposeOutcome",
    "ScanOutcome",
    "ScanState",
    "ScannedFile",
    "Turn",
    "apply_lock",
    "apply_report",
    "count_pending_proposals",
    "detect_format",
    "extract_capture_calls",
    "extract_marked",
    "harvest_dir",
    "iter_transcript_files",
    "list_reports",
    "load_client_proposals",
    "load_report",
    "new_report_id",
    "parse_transcript",
    "proposal_id_for",
    "propose",
    "propose_from_client",
    "redact",
    "report_path",
    "save_report",
    "scan_lock",
    "scan_transcripts",
    "serve_command",
    "vault_duplicate_lookup",
    "write_report",
]
