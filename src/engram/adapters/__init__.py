"""Optional adapters between engram and the clients it serves.

The core of engram names no client. What is particular to one - the shape of its
session transcripts, how it packages a server - lives here or outside the package,
and reaches the core only through an interface the core defines.

Transcript readers implement :class:`engram.harvest.transcripts.TranscriptReader` and
are registered under the ``engram.transcript_readers`` entry-point group. engram finds
every installed reader through that group, so a reader for another client can ship in
its own package and needs no change here. :mod:`.claude_code` and :mod:`.codex` each
expose one ``READER``.

:mod:`.memory_tool` runs Anthropic's client-side memory tool (``memory_20250818``)
against a vault's memory files (:mod:`engram.memfiles`), for a program that calls the
model API itself rather than through an MCP client. It imports no SDK.
"""
