"""Convert a local document to markdown with markitdown's local converters only (ADR 015).

markitdown ships converters that call web services: audio transcription through a speech
API, image captions through a model client, YouTube transcripts, Bing and Wikipedia pages,
and two Azure document services. None of them is registered here. A :class:`MarkItDown` is
built with its built-ins and plugins off, then given the one converter
:data:`CONVERTER_FOR` names for the file's type; it parses the bytes it is handed and
nothing else. Conversion
is always from bytes already read (``convert_stream``), never from a path or a URI, so
markitdown never opens a file or a connection of its own.

markitdown is an optional dependency (``engram-mcp-server[ingest]``). Nothing outside
:mod:`engram.ingest` imports this module, and it imports markitdown only when a document is
converted, so the base install never loads it.
"""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Final

from engram.errors import IngestError

if TYPE_CHECKING:
    from markitdown import MarkItDown

#: The one markitdown converter each file type is handed to. Every one reads only the bytes
#: it is given. Adding a type or a converter here is a decision recorded in ADR 015, and
#: ``tests/ingest/test_convert.py`` runs each one offline. One converter per type, alone in its
#: instance, so a file that fails its own converter fails: no other converter, plain text
#: least of all, gets to take it instead and store its raw bytes as text.
CONVERTER_FOR: Final[dict[str, str]] = {
    ".md": "PlainTextConverter",
    ".markdown": "PlainTextConverter",
    ".txt": "PlainTextConverter",
    ".text": "PlainTextConverter",
    ".json": "PlainTextConverter",
    ".html": "HtmlConverter",
    ".htm": "HtmlConverter",
    ".xhtml": "HtmlConverter",
    ".rss": "RssConverter",
    ".atom": "RssConverter",
    ".docx": "DocxConverter",
    ".xlsx": "XlsxConverter",
    ".xls": "XlsConverter",
    ".pptx": "PptxConverter",
    ".ipynb": "IpynbConverter",
    ".pdf": "PdfConverter",
    ".msg": "OutlookMsgConverter",
    ".epub": "EpubConverter",
    ".csv": "CsvConverter",
}

#: Every markitdown converter engram ever registers.
LOCAL_CONVERTERS: Final[frozenset[str]] = frozenset(CONVERTER_FOR.values())

#: markitdown converters that reach a network service or run an outside program, never
#: registered. Listed so a test can prove the allowlist and this list do not meet.
EXCLUDED_CONVERTERS: Final[frozenset[str]] = frozenset(
    {
        "AudioConverter",
        "ImageConverter",
        "YouTubeConverter",
        "WikipediaConverter",
        "BingSerpConverter",
        "ZipConverter",
        "DocumentIntelligenceConverter",
        "ContentUnderstandingConverter",
    }
)

#: File extensions engram converts, each with the media type it is handed to markitdown as.
DOCUMENT_TYPES: Final[dict[str, str]] = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".text": "text/plain",
    ".json": "application/json",
    ".html": "text/html",
    ".htm": "text/html",
    ".xhtml": "application/xhtml+xml",
    ".rss": "application/rss+xml",
    ".atom": "application/atom+xml",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".ipynb": "application/x-ipynb+json",
    ".pdf": "application/pdf",
    ".msg": "application/vnd.ms-outlook",
    ".epub": "application/epub+zip",
    ".csv": "text/csv",
}

#: Types that are zip archives inside: :func:`check_unpacked_size` sums their members before
#: a converter unpacks them.
ZIP_TYPES: Final[frozenset[str]] = frozenset({".docx", ".xlsx", ".pptx", ".epub"})

#: Media types a fetched page may carry, each with the extension it is converted as.
_MEDIA_EXTENSIONS: Final[dict[str, str]] = {
    "text/html": ".html",
    "application/xhtml+xml": ".xhtml",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/x-markdown": ".md",
    "text/csv": ".csv",
    "application/json": ".json",
    "application/pdf": ".pdf",
    "application/rss+xml": ".rss",
    "application/atom+xml": ".atom",
    "application/epub+zip": ".epub",
    **{
        media: extension
        for extension, media in DOCUMENT_TYPES.items()
        if extension in {".docx", ".xlsx", ".xls", ".pptx"}
    },
}

_INSTALL_HINT = (
    "document conversion needs the ingest extra: "
    "install engram-mcp-server[ingest] (for example `uv tool install "
    "'engram-mcp-server[ingest]'`)"
)


@dataclass(frozen=True)
class Converted:
    """A document as markdown, with the title the converter found, if any."""

    markdown: str
    title: str | None


def extension_for(name: str) -> str:
    """The lower-cased extension of ``name``'s last path component, ``""`` when it has none."""
    return PurePosixPath(name).suffix.lower()


def extension_for_media(content_type: str | None, url_path: str) -> str | None:
    """The extension a fetched body is converted as, or None when engram does not take it.

    The media type the server sent decides; with none, or a generic one, the URL path's
    extension does, when it is one :data:`DOCUMENT_TYPES` names.
    """
    media = (content_type or "").split(";", 1)[0].strip().lower()
    if media in _MEDIA_EXTENSIONS:
        return _MEDIA_EXTENSIONS[media]
    if media in {"", "application/octet-stream", "binary/octet-stream"}:
        extension = extension_for(url_path)
        return extension if extension in DOCUMENT_TYPES else None
    return None


def markitdown_available() -> bool:
    """Whether markitdown can be imported, without importing it here."""
    import importlib.util

    return importlib.util.find_spec("markitdown") is not None


def build_converter(extension: str) -> MarkItDown:
    """A markitdown instance holding only the converter named for ``extension``.

    The name comes from :data:`CONVERTER_FOR`.

    Raises:
        IngestError: when markitdown is not installed or ``extension`` is not a type
            engram converts.
    """
    name = CONVERTER_FOR.get(extension)
    if name is None:
        msg = f"{extension or 'no extension'} is not a type engram converts"
        raise IngestError(msg)
    try:
        import markitdown
        import markitdown.converters as converters
    except ImportError as exc:
        raise IngestError(_INSTALL_HINT) from exc
    instance = markitdown.MarkItDown(enable_builtins=False, enable_plugins=False)
    converter_class: Any = getattr(converters, name)
    instance.register_converter(converter_class())
    return instance


def check_unpacked_size(data: bytes, *, filename: str, extension: str, limit: int) -> None:
    """Refuse a zip-based document whose members add up to more than ``limit`` bytes.

    The sizes come from the archive's directory. The converters unpack with :mod:`zipfile`,
    which stops each member at its stated size, so the sum bounds what they can inflate.
    Bytes that are not a zip archive pass untouched; their converter refuses them.

    Raises:
        IngestError: when the members' uncompressed sizes add up to more than ``limit``.
    """
    if extension not in ZIP_TYPES:
        return
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            total = sum(member.file_size for member in archive.infolist())
    except zipfile.BadZipFile:
        return
    if total > limit:
        msg = (
            f"{filename}: unpacks to {total} bytes uncompressed, more than the {limit}-byte "
            "limit; refused before it is unpacked"
        )
        raise IngestError(msg)


def convert_bytes(
    data: bytes,
    *,
    filename: str,
    extension: str,
    url: str | None = None,
    converter: MarkItDown | None = None,
) -> Converted:
    """Convert ``data``, a document of type ``extension``, to markdown.

    ``filename`` and ``url`` only describe the bytes to the converters; neither is opened.

    Raises:
        IngestError: when markitdown is missing, the type is not one engram converts, or
            the conversion fails or yields no text.
    """
    if extension not in DOCUMENT_TYPES:
        known = ", ".join(sorted(DOCUMENT_TYPES))
        msg = f"{filename}: {extension or 'no extension'} is not a type engram converts ({known})"
        raise IngestError(msg)
    instance = converter if converter is not None else build_converter(extension)
    from markitdown import MarkItDownException, StreamInfo

    info = StreamInfo(
        mimetype=DOCUMENT_TYPES[extension], extension=extension, filename=filename, url=url
    )
    try:
        result = instance.convert_stream(io.BytesIO(data), stream_info=info)
    except MarkItDownException as exc:
        msg = f"{filename}: could not be converted ({' '.join(str(exc).split())[:300]})"
        raise IngestError(msg) from exc
    markdown = result.markdown.strip()
    if not markdown:
        msg = f"{filename}: converted to no text"
        raise IngestError(msg)
    title = " ".join((result.title or "").split()) or None
    return Converted(markdown=markdown, title=title)


__all__ = [
    "CONVERTER_FOR",
    "DOCUMENT_TYPES",
    "EXCLUDED_CONVERTERS",
    "LOCAL_CONVERTERS",
    "ZIP_TYPES",
    "Converted",
    "build_converter",
    "check_unpacked_size",
    "convert_bytes",
    "extension_for",
    "extension_for_media",
    "markitdown_available",
]
