"""Ingest documents, web pages, an inbox folder and voice memos as thoughts (ADR 015).

``engram ingest`` converts a file the user names, a URL the user types, the files dropped
into the inbox folder, or a voice memo into markdown, splits it into parts and captures
each part through ``engram serve``. Only the converted markdown is stored.

Everything here is optional. Document conversion needs ``engram-mcp-server[ingest]``
(markitdown) and voice memos ``engram-mcp-server[voice]`` (faster-whisper); this package
imports neither until a document or memo is converted, so the base install never loads
them, and ``import engram`` never imports this package at all.
"""

from __future__ import annotations
