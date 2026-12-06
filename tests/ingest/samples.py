"""Small documents of every type engram converts, built in memory for the ingest tests.

Each builder returns the bytes of a real file holding the word :data:`MARKER`, so a test can
check that conversion found the text rather than merely that it returned something. No file
is downloaded; formats with a writer installed in the dev environment use it (openpyxl,
python-pptx), and the rest are assembled by hand from their published structure.
"""

from __future__ import annotations

import io
import json
import zipfile
from collections.abc import Callable

MARKER = "Quokkaledger"


def _zip(files: dict[str, str], *, first: tuple[str, str] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        if first is not None:
            archive.writestr(zipfile.ZipInfo(first[0]), first[1], compress_type=zipfile.ZIP_STORED)
        for name, body in files.items():
            archive.writestr(name, body, compress_type=zipfile.ZIP_DEFLATED)
    return buffer.getvalue()


def docx() -> bytes:
    """A one-paragraph Word document."""
    return _zip(
        {
            "[Content_Types].xml": (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" '
                'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/>'
                '<Override PartName="/word/document.xml" ContentType="application/'
                'vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
                "</Types>"
            ),
            "_rels/.rels": (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
                'relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/'
                'officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
                "</Relationships>"
            ),
            "word/document.xml": (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/'
                f'main"><w:body><w:p><w:r><w:t>{MARKER} memo body</w:t></w:r></w:p>'
                "</w:body></w:document>"
            ),
        }
    )


def xlsx() -> bytes:
    """A one-sheet workbook."""
    from openpyxl import Workbook

    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.append(["name", "amount"])
    sheet.append([MARKER, 42])
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def pptx() -> bytes:
    """A one-slide deck."""
    from pptx import Presentation

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = f"{MARKER} deck"
    buffer = io.BytesIO()
    deck.save(buffer)
    return buffer.getvalue()


def pdf() -> bytes:
    """A one-page PDF with one line of text, cross-reference table computed here."""
    stream = f"BT /F1 18 Tf 72 720 Td ({MARKER} report) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


def epub() -> bytes:
    """A one-chapter EPUB."""
    return _zip(
        {
            "META-INF/container.xml": (
                '<?xml version="1.0"?><container version="1.0" '
                'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                '<rootfile full-path="OEBPS/content.opf" '
                'media-type="application/oebps-package+xml"/></rootfiles></container>'
            ),
            "OEBPS/content.opf": (
                '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" '
                'version="3.0" unique-identifier="id"><metadata '
                'xmlns:dc="http://purl.org/dc/elements/1.1/">'
                '<dc:identifier id="id">x</dc:identifier>'
                "<dc:title>Field notes</dc:title><dc:language>en</dc:language></metadata>"
                '<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>'
                '</manifest><spine><itemref idref="c1"/></spine></package>'
            ),
            "OEBPS/c1.xhtml": (
                '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head>'
                f"<title>One</title></head><body><p>{MARKER} chapter</p></body></html>"
            ),
        },
        first=("mimetype", "application/epub+zip"),
    )


def ipynb() -> bytes:
    """A notebook with one markdown cell and one code cell."""
    notebook = {
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": [f"# {MARKER} notebook"]},
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": ["print(1)"],
            },
        ],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    return json.dumps(notebook).encode()


def rss() -> bytes:
    """An RSS 2.0 feed with one item."""
    return (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>Feed</title>'
        "<link>https://example.invalid/</link><description>d</description>"
        f"<item><title>{MARKER} item</title><description>body</description></item>"
        "</channel></rss>"
    ).encode()


def atom() -> bytes:
    """An Atom feed with one entry."""
    return (
        '<?xml version="1.0" encoding="utf-8"?><feed xmlns="http://www.w3.org/2005/Atom">'
        "<title>Feed</title><id>urn:x</id><updated>2026-01-01T00:00:00Z</updated>"
        f"<entry><title>{MARKER} entry</title><id>urn:y</id>"
        "<updated>2026-01-01T00:00:00Z</updated><summary>body</summary></entry></feed>"
    ).encode()


def html() -> bytes:
    """A page whose links and image would each be a fetch, if anything fetched them."""
    return (
        "<html><head><title>Page title</title>"
        '<link rel="stylesheet" href="https://example.invalid/style.css">'
        '<script src="https://example.invalid/app.js"></script></head><body>'
        f'<h1>{MARKER} page</h1><p>See <a href="https://example.invalid/a">this</a>.</p>'
        '<img src="https://example.invalid/pic.png" alt="pic"></body></html>'
    ).encode()


SAMPLES: dict[str, Callable[[], bytes]] = {
    ".docx": docx,
    ".xlsx": xlsx,
    ".pptx": pptx,
    ".pdf": pdf,
    ".epub": epub,
    ".ipynb": ipynb,
    ".rss": rss,
    ".atom": atom,
    ".html": html,
    ".htm": html,
    ".xhtml": html,
    ".csv": lambda: f"name,amount\n{MARKER},42\n".encode(),
    ".txt": lambda: f"{MARKER} plain text\n".encode(),
    ".text": lambda: f"{MARKER} plain text\n".encode(),
    ".md": lambda: f"# Heading\n\n{MARKER} markdown\n".encode(),
    ".markdown": lambda: f"# Heading\n\n{MARKER} markdown\n".encode(),
    ".json": lambda: json.dumps({"name": MARKER}).encode(),
}

#: Types the dev environment has no writer for; their tests feed them broken bytes.
NO_SAMPLE: frozenset[str] = frozenset({".xls", ".msg"})
