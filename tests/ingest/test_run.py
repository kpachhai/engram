"""Preparing and capturing ingested documents (ADR 015).

A fake sink records what each capture would send; the last tests capture through an
in-process engram server and read back what the vault stored.
"""

from __future__ import annotations

import hashlib
import io
import os
import uuid
import zipfile
from collections.abc import Callable, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP

from engram.config.models import (
    AggregatorConfig,
    BriefConfig,
    CaptureConfig,
    EffectiveConfig,
    SyncConfig,
)
from engram.errors import HarvestError, IngestError
from engram.harvest.apply import McpClientSink
from engram.ingest.run import (
    INGEST_SOURCE,
    INGEST_TAG,
    VOICE_TAG,
    Converters,
    IngestOptions,
    Prepared,
    capture_metadata,
    capture_prepared,
    file_ref,
    prepare_bytes,
    prepare_file,
    prepare_url,
    read_file,
)
from engram.ingest.voice import Transcriber
from engram.mcp.deps import HandlerDeps
from engram.mcp.server import build_multivault_server
from engram.models.provenance import MAX_REF_CHARS
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage
from tests.ingest.samples import MARKER, SAMPLES

_DIM = 4
_VECTOR = [1.0, 0.0, 0.0, 0.0]
CHECKED = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)


def _id() -> str:
    return str(uuid.uuid4())


class FakeSink:
    """Records each capture and answers with a fresh id, or what ``answer`` returns."""

    def __init__(self, answer: Callable[[int], dict[str, Any]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._answer = answer

    async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((content, metadata))
        if self._answer is not None:
            return self._answer(len(self.calls))
        return {"id": _id()}


def _prepared(parts: int = 1, *, voice: bool = False, ref: str = "notes.md#sha256=00") -> Prepared:
    return Prepared(
        label="notes.md",
        title="Notes",
        prefix="Note" if voice else "Artifact",
        source_ref=ref,
        source_kind="file",
        parts=tuple(f"# Notes (part {i} of {parts})\n\nbody {i}" for i in range(1, parts + 1)),
        voice=voice,
    )


def _converters(words: str = "") -> Converters:
    def factory(size: str) -> Transcriber:
        del size

        def transcribe(data: bytes, name: str) -> str:
            del data, name
            return words

        return transcribe

    return Converters(transcriber_factory=factory)


# --- metadata ---------------------------------------------------------------------------


def test_metadata_defaults_carry_source_tag_and_provenance() -> None:
    meta = capture_metadata(
        _prepared(),
        portability="sensitive",
        tags=(),
        vault=None,
        first_id=None,
        checked_at=CHECKED,
    )
    assert meta == {
        "prefix": "Artifact",
        "portability": "sensitive",
        "source": INGEST_SOURCE,
        "tags": [INGEST_TAG],
        "sources": [
            {"ref": "notes.md#sha256=00", "kind": "file", "checked_at": "2026-03-04T05:06:07+00:00"}
        ],
    }


def test_metadata_adds_voice_tag_dedups_tags_and_links_later_parts() -> None:
    first = _id()
    meta = capture_metadata(
        _prepared(voice=True),
        portability="block",
        tags=("voice", "ingested", "trip"),
        vault="work",
        first_id=first,
        checked_at=CHECKED,
    )
    assert meta["tags"] == [INGEST_TAG, VOICE_TAG, "trip"]
    assert meta["vault"] == "work"
    assert meta["links"] == [{"to": first, "type": "relates_to"}]
    assert meta["prefix"] == "Note"


# --- capture_prepared -------------------------------------------------------------------


async def test_capture_defaults_to_sensitive_and_links_each_part_to_the_first() -> None:
    sink = FakeSink()
    result = await capture_prepared(_prepared(3), sink)
    assert result.ok
    assert len(result.thought_ids) == 3
    metas = [meta for _content, meta in sink.calls]
    assert {meta["portability"] for meta in metas} == {"sensitive"}
    assert "links" not in metas[0]
    first = result.thought_ids[0]
    assert metas[1]["links"] == metas[2]["links"] == [{"to": first, "type": "relates_to"}]
    assert {meta["sources"][0]["checked_at"] for meta in metas} == {
        metas[0]["sources"][0]["checked_at"]
    }


async def test_capture_counts_duplicates() -> None:
    sink = FakeSink(lambda n: {"id": _id(), "deduplicated": n != 2})
    result = await capture_prepared(_prepared(3), sink)
    assert result.ok
    assert result.deduplicated == 2


async def test_a_serve_failure_is_marked_so_the_inbox_keeps_the_file() -> None:
    class Dead:
        async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
            raise HarvestError("engram serve exited before it answered")

    result = await capture_prepared(_prepared(2), Dead())
    assert result.serve_failed
    assert not result.ok
    assert result.error is not None
    assert result.error.startswith("part 1 of 2: ")


async def test_a_refused_part_stops_the_document_without_blaming_serve() -> None:
    calls = 0

    class Refusing:
        async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls == 2:
                raise ValueError("capture_thought refused: too long")
            return {"id": _id()}

    result = await capture_prepared(_prepared(3), Refusing())
    assert calls == 2
    assert not result.serve_failed
    assert len(result.thought_ids) == 1
    assert result.error == "part 2 of 3: capture_thought refused: too long"


@pytest.mark.parametrize("answer", [{}, {"id": 7}, {"id": "not-a-uuid"}])
async def test_an_answer_without_a_thought_id_is_an_error(answer: dict[str, Any]) -> None:
    result = await capture_prepared(_prepared(), FakeSink(lambda _n: answer))
    assert not result.ok
    assert not result.serve_failed
    assert result.error is not None
    assert "capture_thought" in result.error


async def test_a_long_error_is_cut_to_one_line() -> None:
    class Loud:
        async def capture(self, content: str, metadata: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("x\n" * 400)

    result = await capture_prepared(_prepared(), Loud())
    assert result.error is not None
    assert "\n" not in result.error
    assert len(result.error) == 300
    assert result.error.endswith("...")


# --- preparing --------------------------------------------------------------------------


def test_file_ref_names_the_file_never_its_path() -> None:
    data = b"hello"
    assert file_ref("a.md", data) == f"a.md#sha256={hashlib.sha256(data).hexdigest()}"


def test_prepare_file_refs_the_name_and_hash(tmp_path: Path) -> None:
    folder = tmp_path / "private-folder-name"
    folder.mkdir()
    path = folder / "report.md"
    path.write_bytes(b"# Quarterly report\n\nRevenue rose.\n")
    prepared = prepare_file(path, options=IngestOptions(), converters=Converters())
    assert prepared.source_ref == file_ref("report.md", path.read_bytes())
    assert "private-folder-name" not in prepared.source_ref
    assert prepared.title == "Quarterly report"
    assert prepared.prefix == "Artifact"
    assert prepared.parts == ("# Quarterly report\n\nRevenue rose.",)


@pytest.mark.parametrize("extension", sorted(SAMPLES))
def test_every_sample_type_prepares(tmp_path: Path, extension: str) -> None:
    path = tmp_path / f"sample{extension}"
    path.write_bytes(SAMPLES[extension]())
    prepared = prepare_file(path, options=IngestOptions(), converters=Converters())
    assert any(MARKER in part for part in prepared.parts)
    assert prepared.source_kind == "file"


def test_a_long_document_splits_and_numbers_its_parts() -> None:
    text = "\n\n".join(f"Paragraph {i} " + "word " * 40 for i in range(40)).encode()
    options = IngestOptions(part_chars=1000)
    prepared = prepare_bytes(text, name="long_notes.txt", options=options, converters=Converters())
    total = len(prepared.parts)
    assert total > 1
    assert prepared.title == "long notes"
    for index, part in enumerate(prepared.parts, start=1):
        assert part.startswith(f"# long notes (part {index} of {total})\n")


def test_too_many_parts_is_refused_naming_the_flag() -> None:
    text = ("word " * 400).encode()
    options = IngestOptions(part_chars=200, max_parts=2)
    with pytest.raises(IngestError, match="--max-parts 2"):
        prepare_bytes(text, name="n.txt", options=options, converters=Converters())


def test_an_overlong_reference_is_refused() -> None:
    with pytest.raises(IngestError, match=str(MAX_REF_CHARS)):
        prepare_bytes(
            b"hi",
            name="n.txt",
            options=IngestOptions(),
            converters=Converters(),
            source_ref="x" * (MAX_REF_CHARS + 1),
        )


@pytest.mark.parametrize("name", ["archive.zip", "binary.exe", "noextension"])
def test_an_unknown_type_is_refused(name: str) -> None:
    with pytest.raises(IngestError, match="is not a type engram ingests"):
        prepare_bytes(b"data", name=name, options=IngestOptions(), converters=Converters())


@pytest.mark.parametrize("extension", [".docx", ".xlsx", ".pptx", ".epub"])
def test_a_zip_document_that_expands_past_its_cap_is_refused(extension: str) -> None:
    """A small archive of zeros inflates far past --max-bytes; it is refused before parsing."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("content.xml", b"\x00" * 200_000)
    data = buffer.getvalue()
    options = IngestOptions(max_bytes=10_000)
    assert len(data) < options.max_bytes
    with pytest.raises(IngestError, match="uncompressed"):
        prepare_bytes(data, name=f"bomb{extension}", options=options, converters=Converters())


def test_a_zip_document_under_its_cap_still_converts() -> None:
    data = SAMPLES[".docx"]()
    prepared = prepare_bytes(
        data, name="small.docx", options=IngestOptions(max_bytes=len(data)), converters=Converters()
    )
    assert any(MARKER in part for part in prepared.parts)


def test_whitespace_only_text_is_refused() -> None:
    with pytest.raises(IngestError):
        prepare_bytes(b"  \n\n ", name="n.md", options=IngestOptions(), converters=Converters())


def test_a_voice_memo_is_transcribed_as_a_note() -> None:
    prepared = prepare_bytes(
        b"\x00audio",
        name="walk_home.m4a",
        options=IngestOptions(),
        converters=_converters("  Buy   gaskets\nfor the north gate  "),
    )
    assert prepared.voice
    assert prepared.prefix == "Note"
    assert prepared.title == "Voice memo walk home"
    assert prepared.parts == ("# Voice memo walk home\n\nBuy   gaskets\nfor the north gate",)
    meta = capture_metadata(
        prepared, portability="sensitive", tags=(), vault=None, first_id=None, checked_at=CHECKED
    )
    assert meta["tags"] == [INGEST_TAG, VOICE_TAG]


def test_a_memo_with_no_speech_is_refused() -> None:
    with pytest.raises(IngestError, match="no speech"):
        prepare_bytes(
            b"\x00", name="silence.wav", options=IngestOptions(), converters=_converters("")
        )


def test_the_transcriber_is_built_once() -> None:
    built: list[str] = []

    def factory(size: str) -> Transcriber:
        built.append(size)
        return lambda data, name: "words"

    converters = Converters(voice_model="tiny", transcriber_factory=factory)
    for name in ("a.mp3", "b.ogg"):
        prepare_bytes(b"\x00", name=name, options=IngestOptions(), converters=converters)
    assert built == ["tiny"]


def test_audio_from_a_url_is_not_transcribed() -> None:
    def factory(size: str) -> Transcriber:
        raise AssertionError("a URL never reaches the voice model")

    with pytest.raises(IngestError, match="is not a type engram ingests"):
        prepare_bytes(
            b"\x00",
            name="talk.mp3",
            options=IngestOptions(),
            converters=Converters(transcriber_factory=factory),
            source_ref="https://example.invalid/talk.mp3",
            source_kind="url",
        )


# --- reading files ----------------------------------------------------------------------


def test_read_file_refuses_a_directory(tmp_path: Path) -> None:
    with pytest.raises(IngestError, match="not a regular file"):
        read_file(tmp_path, max_bytes=100)


def test_read_file_refuses_a_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.md"
    os.mkfifo(fifo)
    with pytest.raises(IngestError, match="not a regular file"):
        read_file(fifo, max_bytes=100)


def test_read_file_refuses_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(IngestError, match="could not be opened"):
        read_file(tmp_path / "gone.md", max_bytes=100)


def test_read_file_enforces_the_cap(tmp_path: Path) -> None:
    path = tmp_path / "big.md"
    path.write_bytes(b"x" * 101)
    with pytest.raises(IngestError, match="over the 100-byte cap"):
        read_file(path, max_bytes=100)
    path.write_bytes(b"x" * 100)
    assert read_file(path, max_bytes=100) == b"x" * 100


# --- URLs -------------------------------------------------------------------------------


def _transport(body: bytes, content_type: str | None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"content-type": content_type} if content_type else {}
        return httpx.Response(200, headers=headers, content=body)

    return httpx.MockTransport(handler)


def test_prepare_url_refs_the_served_url_and_names_the_page() -> None:
    html = SAMPLES[".html"]()
    prepared = prepare_url(
        "https://example.invalid/posts/gaskets#top",
        options=IngestOptions(),
        converters=Converters(),
        transport=_transport(html, "text/html; charset=utf-8"),
    )
    assert prepared.source_kind == "url"
    assert prepared.source_ref == "https://example.invalid/posts/gaskets"
    assert prepared.label == "gaskets.html"
    assert prepared.title == "Page title"
    assert any(MARKER in part for part in prepared.parts)


def test_prepare_url_keeps_a_matching_file_name() -> None:
    prepared = prepare_url(
        "https://example.invalid/docs/readme.md",
        options=IngestOptions(),
        converters=Converters(),
        transport=_transport(f"# Read me\n\n{MARKER}\n".encode(), "text/markdown"),
    )
    assert prepared.label == "readme.md"


def test_prepare_url_refuses_a_media_type_it_does_not_take() -> None:
    with pytest.raises(IngestError, match="which engram does not ingest"):
        prepare_url(
            "https://example.invalid/clip",
            options=IngestOptions(),
            converters=Converters(),
            transport=_transport(b"\x00", "video/mp4"),
        )


# --- through a real server --------------------------------------------------------------


class _Embedder:
    dimension: int = _DIM
    model_name: str = "stub-model"

    def embed(self, text: str) -> list[float]:
        del text
        return list(_VECTOR)

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


@pytest.fixture
def storage(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    vault = VaultStorage(
        thoughts_dir=tmp_path / "vault" / "thoughts",
        index_db_path=tmp_path / "vault" / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="primary",
    )
    yield vault
    vault.close()


def _server(storage: VaultStorage) -> FastMCP[Any]:
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    root = storage.thoughts_dir.parent
    config = EffectiveConfig(
        default_user="ingest-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=CaptureConfig(),
        brief=BriefConfig(),
    )
    embedder = _Embedder()
    deps = HandlerDeps(registry=registry, embedder=embedder, config=config)
    return build_multivault_server(registry, embedder, deps, default_user="ingest-tester")


async def test_a_document_captured_through_engram_is_stored_as_ingested(
    storage: VaultStorage,
) -> None:
    text = "\n\n".join(f"Paragraph {i} {MARKER} " + "word " * 40 for i in range(12)).encode()
    prepared = prepare_bytes(
        text,
        name="field_notes.txt",
        options=IngestOptions(part_chars=1000),
        converters=Converters(),
    )
    assert len(prepared.parts) > 1
    async with Client(_server(storage)) as client:
        tools = {tool.name for tool in await client.list_tools()}
        result = await capture_prepared(
            prepared, McpClientSink(client), tags=("trip",), vault="primary"
        )
        again = await capture_prepared(prepared, McpClientSink(client), vault="primary")
    assert not any("ingest" in name for name in tools)
    assert result.ok, result.error
    assert again.ok
    assert again.thought_ids == result.thought_ids
    assert again.deduplicated == len(prepared.parts)
    first = result.thought_ids[0]
    for index, thought_id in enumerate(result.thought_ids):
        stored = storage.get_by_id(thought_id)
        assert stored is not None
        assert stored.portability == "sensitive"
        assert stored.source == INGEST_SOURCE
        assert stored.prefix == "Artifact"
        assert set(stored.tags) >= {INGEST_TAG, "trip"}
        assert stored.sources is not None
        [source] = stored.sources
        assert (source.ref, source.kind) == (prepared.source_ref, "file")
        if index:
            links = storage.recorded_links(thought_id)
            assert [(str(link.to), link.type) for link in links] == [(first, "relates_to")]
    stored_files = list(storage.thoughts_dir.rglob("*.md"))
    assert len(stored_files) == len(prepared.parts)
    assert not list(storage.thoughts_dir.rglob("*.txt"))
