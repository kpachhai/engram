"""Every allowlisted markitdown converter, run on a real document, with the network refused.

The suite-wide offline guard refuses and records every internet socket and name lookup, and
fails any test that made one. Each case here converts a real file through the instance
engram builds, so a converter that reached for the network, even one that swallowed the
refusal, fails its own case.
"""

from __future__ import annotations

import socket

import pytest

from engram.errors import IngestError
from engram.ingest.convert import (
    CONVERTER_FOR,
    DOCUMENT_TYPES,
    EXCLUDED_CONVERTERS,
    LOCAL_CONVERTERS,
    build_converter,
    convert_bytes,
    extension_for,
    extension_for_media,
)
from tests._offline import engram_offline_guard as offline_guard
from tests.ingest.samples import MARKER, NO_SAMPLE, SAMPLES

pytest.importorskip("markitdown")


def test_offline_guard_is_active(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cases below prove nothing unless the guard refuses connections in this process."""
    assert offline_guard.enabled
    # Keep this deliberate attempt out of the log the conftest reads after the test.
    monkeypatch.delenv(offline_guard.LOG_ENV)
    seen = len(offline_guard.attempts)
    with pytest.raises(OSError, match="offline guard"):
        socket.getaddrinfo("example.invalid", 443)
    assert len(offline_guard.attempts) == seen + 1
    del offline_guard.attempts[seen:]


def test_every_document_type_has_a_sample_or_is_named_as_missing() -> None:
    assert set(SAMPLES) | NO_SAMPLE == set(DOCUMENT_TYPES)
    assert not set(SAMPLES) & NO_SAMPLE


@pytest.mark.parametrize("extension", sorted(SAMPLES))
def test_each_type_converts_offline(extension: str) -> None:
    result = convert_bytes(SAMPLES[extension](), filename=f"sample{extension}", extension=extension)
    assert MARKER in result.markdown


def test_xls_converts_through_the_locked_pandas() -> None:
    """markitdown reads .xls through pandas' xlrd engine, which pandas deprecates.

    A pandas that drops the engine breaks .xls ingest; this fails on that upgrade instead of
    a user's file failing later. See docs/INGEST.md.
    """
    result = convert_bytes(SAMPLES[".xls"](), filename="sample.xls", extension=".xls")
    assert MARKER in result.markdown


def test_html_links_and_images_stay_as_text() -> None:
    result = convert_bytes(SAMPLES[".html"](), filename="p.html", extension=".html")
    assert "https://example.invalid/a" in result.markdown
    assert result.title == "Page title"


@pytest.mark.parametrize("extension", sorted(NO_SAMPLE))
def test_broken_bytes_of_an_unsampled_type_raise_ingest_error(
    extension: str,
) -> None:
    with pytest.raises(IngestError):
        convert_bytes(b"not a real file", filename=f"x{extension}", extension=extension)


@pytest.mark.parametrize("extension", [".docx", ".pdf", ".xlsx", ".pptx", ".epub"])
def test_corrupt_documents_raise_ingest_error(extension: str) -> None:
    with pytest.raises(IngestError):
        convert_bytes(b"PK\x03\x04garbage", filename=f"x{extension}", extension=extension)


def test_empty_text_is_refused() -> None:
    with pytest.raises(IngestError, match="no text"):
        convert_bytes(b"   \n", filename="blank.txt", extension=".txt")


def test_unknown_type_is_refused_before_markitdown_runs() -> None:
    with pytest.raises(IngestError, match="not a type engram converts"):
        convert_bytes(b"x", filename="a.png", extension=".png", converter=None)


def test_allowlist_and_exclusions_never_meet() -> None:
    assert LOCAL_CONVERTERS
    assert not LOCAL_CONVERTERS & EXCLUDED_CONVERTERS
    assert set(CONVERTER_FOR) == set(DOCUMENT_TYPES)


@pytest.mark.parametrize("extension", sorted(CONVERTER_FOR))
def test_each_instance_holds_only_its_types_converter(extension: str) -> None:
    instance = build_converter(extension)
    registered = [type(entry.converter).__name__ for entry in instance._converters]
    assert registered == [CONVERTER_FOR[extension]]


def test_build_converter_refuses_an_unknown_type() -> None:
    with pytest.raises(IngestError):
        build_converter(".zip")


def test_every_markitdown_converter_is_classified() -> None:
    """A converter a new markitdown adds is allowed or excluded by a decision, never by default."""
    import markitdown.converters as converters

    shipped = {
        name
        for name in dir(converters)
        if name.endswith("Converter") and isinstance(getattr(converters, name), type)
    }
    classified = LOCAL_CONVERTERS | EXCLUDED_CONVERTERS
    assert shipped <= classified, sorted(shipped - classified)


def test_a_corrupt_file_is_never_stored_as_its_raw_bytes() -> None:
    """Plain text accepts anything; it must never take a file its own converter refused."""
    for extension in (".docx", ".pdf", ".xlsx", ".pptx", ".epub", ".xls", ".msg"):
        with pytest.raises(IngestError):
            convert_bytes(b"PK\x03\x04garbage", filename=f"x{extension}", extension=extension)


def test_html_converter_is_given_the_page_not_a_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Conversion always runs from bytes: markitdown's path and URI entry points are unused."""
    instance = build_converter(".html")

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("conversion must go through convert_stream")

    monkeypatch.setattr(instance, "convert_local", refuse)
    monkeypatch.setattr(instance, "convert_uri", refuse)
    monkeypatch.setattr(instance, "convert_response", refuse)
    result = convert_bytes(
        SAMPLES[".html"](), filename="p.html", extension=".html", converter=instance
    )
    assert MARKER in result.markdown


@pytest.mark.parametrize(
    ("content_type", "path", "expected"),
    [
        ("text/html; charset=utf-8", "/a", ".html"),
        ("application/pdf", "/x", ".pdf"),
        ("application/octet-stream", "/report.docx", ".docx"),
        (None, "/notes.md", ".md"),
        (None, "/image.png", None),
        ("image/png", "/a.html", None),
        ("APPLICATION/JSON", "/", ".json"),
    ],
)
def test_extension_for_media(content_type: str | None, path: str, expected: str | None) -> None:
    assert extension_for_media(content_type, path) == expected


def test_extension_for_reads_the_last_component() -> None:
    assert extension_for("dir.v2/Report.PDF") == ".pdf"
    assert extension_for("README") == ""
