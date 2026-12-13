"""Turn a file, a URL or an inbox file into thoughts (ADR 015).

Preparing a document reads it, converts it to markdown (or transcribes it, for a voice
memo) and splits it into parts; it writes nothing. Capturing sends each part to
``capture_thought`` through a :class:`~engram.harvest.apply.CaptureSink`, which the CLI
backs with ``engram serve``, so every write goes through the same server path as any other
capture. Only the converted markdown is stored, never the original file.

Every part is captured with the ``ingest`` source, the ``ingested`` tag, the portability
the caller chose (``sensitive`` unless told otherwise) and one provenance source: the file
name with the sha256 of its bytes, or the URL the page was served from. Parts after the
first link to the first, and each part names its place (``part 2 of 5``). The same
document ingested again yields the same parts, which the vault recognises as duplicates.
"""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from engram.errors import HarvestError, IngestError
from engram.ingest.convert import (
    DOCUMENT_TYPES,
    check_unpacked_size,
    convert_bytes,
    extension_for,
    extension_for_media,
)
from engram.ingest.fetch import fetch_url
from engram.ingest.reading import read_regular
from engram.ingest.split import DEFAULT_MAX_PARTS, DEFAULT_PART_CHARS, split_markdown
from engram.ingest.voice import DEFAULT_VOICE_MODEL, Transcriber, is_audio
from engram.models.frontmatter import Portability
from engram.models.provenance import MAX_REF_CHARS

if TYPE_CHECKING:
    from markitdown import MarkItDown

    from engram.harvest.apply import CaptureSink

#: Every ingested thought carries this tag, and voice memos ``voice`` as well.
INGEST_TAG: Final[str] = "ingested"
VOICE_TAG: Final[str] = "voice"
INGEST_SOURCE: Final[str] = "ingest"
#: Largest file or fetched page read unless the caller sets another cap: 50 MiB.
DEFAULT_MAX_BYTES: Final[int] = 50 * 1024 * 1024
#: A zip-based document may unpack to at most this many times ``max_bytes``.
MAX_UNPACK_FACTOR: Final[int] = 10
#: Longest title kept; a longer one is cut.
MAX_TITLE_CHARS: Final[int] = 200

_H1 = re.compile(r"^#[ \t]+(.+?)[ \t#]*$", re.MULTILINE)

SourceKind = Literal["file", "url"]


@dataclass
class IngestOptions:
    """What a run may read and how it splits what it reads."""

    max_bytes: int = DEFAULT_MAX_BYTES
    max_parts: int = DEFAULT_MAX_PARTS
    part_chars: int = DEFAULT_PART_CHARS
    voice_model: str = DEFAULT_VOICE_MODEL


@dataclass(frozen=True)
class Prepared:
    """A document ready to capture: what it was, its title and its parts, in order."""

    label: str
    title: str
    prefix: str
    source_ref: str
    source_kind: SourceKind
    parts: tuple[str, ...]
    voice: bool = False

    @property
    def total_chars(self) -> int:
        """Characters across every part, headers included."""
        return sum(len(part) for part in self.parts)


@dataclass
class IngestResult:
    """What one run did with one document."""

    label: str
    title: str | None = None
    parts: int = 0
    thought_ids: list[str] = field(default_factory=list)
    deduplicated: int = 0
    error: str | None = None
    #: The capture failed because ``engram serve`` could not be used, not because of this
    #: document; an inbox leaves the file where it is so a later pass tries it again.
    serve_failed: bool = False

    @property
    def ok(self) -> bool:
        """Whether every part was captured."""
        return self.error is None and self.parts > 0 and len(self.thought_ids) == self.parts


class Converters:
    """The converter and transcriber a run needs, each built the first time it is used.

    ``transcriber_factory`` replaces the on-device model, for tests; so does ``converter``.
    """

    def __init__(
        self,
        *,
        voice_model: str = DEFAULT_VOICE_MODEL,
        converter: MarkItDown | None = None,
        transcriber_factory: Callable[[str], Transcriber] | None = None,
    ) -> None:
        """Build nothing yet."""
        self._voice_model = voice_model
        self._converter = converter
        self._built: dict[str, MarkItDown] = {}
        self._transcriber: Transcriber | None = None
        self._transcriber_factory = transcriber_factory

    def converter(self, extension: str) -> MarkItDown:
        """The markitdown instance holding only the converter for ``extension``."""
        if self._converter is not None:
            return self._converter
        if extension not in self._built:
            from engram.ingest.convert import build_converter

            self._built[extension] = build_converter(extension)
        return self._built[extension]

    def transcriber(self) -> Transcriber:
        """The voice transcriber, loaded from its verified directory."""
        if self._transcriber is None:
            if self._transcriber_factory is not None:
                self._transcriber = self._transcriber_factory(self._voice_model)
            else:
                from engram.ingest.voice import load_transcriber

                self._transcriber = load_transcriber(self._voice_model)
        return self._transcriber


def read_file(path: Path, *, max_bytes: int) -> bytes:
    """The bytes of the regular file at ``path``, which the user named.

    Raises:
        IngestError: when the path is missing, not a regular file, or over ``max_bytes``.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        msg = f"{path}: could not be opened ({exc.strerror or exc})"
        raise IngestError(msg) from exc
    return read_regular(fd, str(path), max_bytes=max_bytes)


def file_ref(name: str, data: bytes) -> str:
    """The provenance reference for a file: its name, never its path, and its sha256."""
    return f"{name}#sha256={hashlib.sha256(data).hexdigest()}"


def _title(found: str | None, markdown: str, fallback: str) -> str:
    title = found
    if not title:
        heading = _H1.search(markdown)
        title = heading.group(1) if heading else None
    flat = " ".join((title or fallback).split()) or fallback
    return flat[: MAX_TITLE_CHARS - 3] + "..." if len(flat) > MAX_TITLE_CHARS else flat


def _fallback_title(name: str) -> str:
    stem = Path(name).stem if "." in name else name
    words = re.sub(r"[_\-]+", " ", stem).strip()
    return words or name


def compose_parts(title: str, bodies: Sequence[str]) -> tuple[str, ...]:
    """Each body under a heading naming the document, and its place when there are several.

    The first body's own top heading is dropped when it repeats the title.
    """
    total = len(bodies)
    composed: list[str] = []
    for index, body in enumerate(bodies, start=1):
        text = body
        if index == 1:
            first, _, rest = text.partition("\n")
            if _H1.fullmatch(first) and " ".join(first.lstrip("#").split()) == title:
                text = rest.strip()
        head = f"# {title}" if total == 1 else f"# {title} (part {index} of {total})"
        composed.append(f"{head}\n\n{text}" if text else head)
    return tuple(composed)


def _split(label: str, markdown: str, options: IngestOptions) -> list[str]:
    bodies = split_markdown(markdown, max_chars=options.part_chars)
    if not bodies:
        msg = f"{label}: has no text to ingest"
        raise IngestError(msg)
    if len(bodies) > options.max_parts:
        msg = (
            f"{label}: would become {len(bodies)} parts, more than --max-parts "
            f"{options.max_parts}; raise it to ingest the whole document"
        )
        raise IngestError(msg)
    return bodies


def prepare_bytes(
    data: bytes,
    *,
    name: str,
    options: IngestOptions,
    converters: Converters,
    source_ref: str | None = None,
    source_kind: SourceKind = "file",
    extension: str | None = None,
    url: str | None = None,
) -> Prepared:
    """Convert or transcribe ``data``, a document called ``name``, and split it.

    Raises:
        IngestError: for a type engram does not take, a conversion or transcription that
            failed or found no text, or a document over ``options.max_parts`` parts.
    """
    ext = extension if extension is not None else extension_for(name)
    ref = source_ref if source_ref is not None else file_ref(name, data)
    if len(ref) > MAX_REF_CHARS:
        msg = f"{name}: its reference is longer than {MAX_REF_CHARS} characters"
        raise IngestError(msg)
    if is_audio(ext) and source_kind == "file":
        words = converters.transcriber()(data, name)
        if not words:
            msg = f"{name}: the transcription found no speech"
            raise IngestError(msg)
        title = _title(None, "", f"Voice memo {_fallback_title(name)}")
        bodies = _split(name, words, options)
        return Prepared(
            label=name,
            title=title,
            prefix="Note",
            source_ref=ref,
            source_kind=source_kind,
            parts=compose_parts(title, bodies),
            voice=True,
        )
    if ext not in DOCUMENT_TYPES:
        known = ", ".join(sorted(DOCUMENT_TYPES))
        msg = f"{name}: {ext or 'no extension'} is not a type engram ingests ({known}, or audio)"
        raise IngestError(msg)
    check_unpacked_size(
        data, filename=name, extension=ext, limit=options.max_bytes * MAX_UNPACK_FACTOR
    )
    converted = convert_bytes(
        data, filename=name, extension=ext, url=url, converter=converters.converter(ext)
    )
    title = _title(converted.title, converted.markdown, _fallback_title(name))
    bodies = _split(name, converted.markdown, options)
    return Prepared(
        label=name,
        title=title,
        prefix="Artifact",
        source_ref=ref,
        source_kind=source_kind,
        parts=compose_parts(title, bodies),
    )


def prepare_file(path: Path, *, options: IngestOptions, converters: Converters) -> Prepared:
    """Read the file the user named at ``path`` and prepare it."""
    data = read_file(path, max_bytes=options.max_bytes)
    return prepare_bytes(data, name=path.name, options=options, converters=converters)


def prepare_url(
    raw: str, *, options: IngestOptions, converters: Converters, transport: Any = None
) -> Prepared:
    """Fetch the page the user named and prepare it; the fetch is the run's one network call."""
    fetched = fetch_url(raw, max_bytes=options.max_bytes, transport=transport)
    extension = extension_for_media(fetched.content_type, fetched.path)
    if extension is None:
        served = fetched.content_type or "no media type"
        msg = f"{fetched.url}: served as {served}, which engram does not ingest"
        raise IngestError(msg)
    tail = fetched.path.rstrip("/").rpartition("/")[2]
    name = tail if extension_for(tail) == extension else f"{tail or 'page'}{extension}"
    return prepare_bytes(
        fetched.data,
        name=name,
        options=options,
        converters=converters,
        source_ref=fetched.url,
        source_kind="url",
        extension=extension,
        url=fetched.url,
    )


def capture_metadata(
    prepared: Prepared,
    *,
    portability: Portability,
    tags: Sequence[str],
    vault: str | None,
    first_id: str | None,
    checked_at: datetime,
) -> dict[str, Any]:
    """The ``capture_thought`` metadata for one part of ``prepared``."""
    all_tags = [INGEST_TAG, *([VOICE_TAG] if prepared.voice else []), *tags]
    metadata: dict[str, Any] = {
        "prefix": prepared.prefix,
        "portability": portability,
        "source": INGEST_SOURCE,
        "tags": list(dict.fromkeys(all_tags)),
        "sources": [
            {
                "ref": prepared.source_ref,
                "kind": prepared.source_kind,
                "checked_at": checked_at.isoformat(timespec="seconds"),
            }
        ],
    }
    if vault is not None:
        metadata["vault"] = vault
    if first_id is not None:
        metadata["links"] = [{"to": first_id, "type": "relates_to"}]
    return metadata


def _error_text(exc: Exception) -> str:
    line = " ".join(str(exc).split())
    return (line[:297] + "...") if len(line) > 300 else (line or type(exc).__name__)


async def capture_prepared(
    prepared: Prepared,
    sink: CaptureSink,
    *,
    portability: Portability = "sensitive",
    tags: Sequence[str] = (),
    vault: str | None = None,
) -> IngestResult:
    """Capture every part of ``prepared`` in order; stop at the first part that fails.

    Parts captured before a failure stay; ingesting the document again finds them as
    duplicates and captures the rest.
    """
    from engram.harvest.apply import _thought_id

    result = IngestResult(label=prepared.label, title=prepared.title, parts=len(prepared.parts))
    checked_at = datetime.now(UTC)
    first_id: str | None = None
    for index, content in enumerate(prepared.parts, start=1):
        metadata = capture_metadata(
            prepared,
            portability=portability,
            tags=tags,
            vault=vault,
            first_id=first_id,
            checked_at=checked_at,
        )
        where = f"part {index} of {len(prepared.parts)}: " if len(prepared.parts) > 1 else ""
        try:
            response = await sink.capture(content, metadata)
        except HarvestError as exc:  # the sink raises this only when serve cannot be used
            result.error = where + _error_text(exc)
            result.serve_failed = True
            return result
        except Exception as exc:  # the server refused this part; the run goes on
            result.error = where + _error_text(exc)
            return result
        try:
            thought_id = _thought_id(response)
        except HarvestError as exc:
            result.error = where + _error_text(exc)
            return result
        result.thought_ids.append(thought_id)
        if response.get("deduplicated"):
            result.deduplicated += 1
        if first_id is None:
            first_id = thought_id
    return result


__all__ = [
    "DEFAULT_MAX_BYTES",
    "INGEST_SOURCE",
    "INGEST_TAG",
    "MAX_UNPACK_FACTOR",
    "VOICE_TAG",
    "Converters",
    "IngestOptions",
    "IngestResult",
    "Prepared",
    "capture_metadata",
    "capture_prepared",
    "compose_parts",
    "file_ref",
    "prepare_bytes",
    "prepare_file",
    "prepare_url",
    "read_file",
]
