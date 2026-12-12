"""Voice models: downloaded only on request, loaded only from a verified directory.

faster-whisper is replaced by a stub module, so nothing here loads a real model or reaches
the Hugging Face Hub.
"""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path
from typing import Any, ClassVar

import pytest

from engram.errors import IngestError
from engram.ingest import voice
from engram.ingest.voice import (
    MANIFEST_NAME,
    REQUIRED_MODEL_FILES,
    download_voice_model,
    is_audio,
    load_transcriber,
    verify_voice_model,
    voice_model_dir,
)


def _downloader(files: tuple[str, ...] = REQUIRED_MODEL_FILES, *, extra: bool = True) -> Any:
    calls: list[tuple[str, Path]] = []

    def fetch(size: str, target: Path) -> None:
        calls.append((size, target))
        for name in files:
            (target / name).write_bytes(f"{size}:{name}".encode())
        if extra:
            (target / ".cache").mkdir()
            (target / ".cache" / "lock").write_text("hub bookkeeping")

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


class _Segment:
    def __init__(self, text: str) -> None:
        self.text = text


class _StubWhisper:
    instances: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, path: str, **kwargs: Any) -> None:
        self.env = {
            name: os.environ.get(name) for name in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")
        }
        _StubWhisper.instances.append({"path": path, "env": self.env, **kwargs})

    def transcribe(self, audio: Any, **kwargs: Any) -> tuple[list[_Segment], object]:
        assert hasattr(audio, "read")
        assert os.environ.get("HF_HUB_OFFLINE") == "1"
        return [_Segment("  hello "), _Segment("world\n")], object()


@pytest.fixture
def stub_whisper(monkeypatch: pytest.MonkeyPatch) -> type[_StubWhisper]:
    module = types.ModuleType("faster_whisper")
    module.WhisperModel = _StubWhisper  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "faster_whisper", module)
    _StubWhisper.instances = []
    return _StubWhisper


def test_audio_extensions() -> None:
    assert is_audio(".M4A")
    assert is_audio(".wav")
    assert not is_audio(".pdf")


@pytest.mark.parametrize("size", ["../evil", "huge", "", "BASE"])
def test_unknown_sizes_are_refused(size: str, tmp_path: Path) -> None:
    with pytest.raises(IngestError, match="unknown voice model"):
        voice_model_dir(size, root=tmp_path)


def test_download_records_hashes_and_drops_hub_bookkeeping(tmp_path: Path) -> None:
    fetch = _downloader()
    model = download_voice_model("tiny", root=tmp_path, downloader=fetch)
    assert model.path == tmp_path / "tiny"
    assert not (model.path / ".cache").exists()
    manifest = json.loads((model.path / MANIFEST_NAME).read_text())
    assert set(manifest["files"]) == set(REQUIRED_MODEL_FILES)
    assert verify_voice_model("tiny", root=tmp_path) == model
    assert [path.name for path in tmp_path.iterdir()] == ["tiny"]


def test_a_download_missing_the_tokenizer_leaves_nothing(tmp_path: Path) -> None:
    fetch = _downloader(("config.json", "model.bin"))
    with pytest.raises(IngestError, match=r"tokenizer\.json"):
        download_voice_model("tiny", root=tmp_path, downloader=fetch)
    assert list(tmp_path.iterdir()) == []


def test_a_failed_download_keeps_the_previous_model(tmp_path: Path) -> None:
    download_voice_model("tiny", root=tmp_path, downloader=_downloader())

    def broken(size: str, target: Path) -> None:
        (target / "model.bin").write_bytes(b"half")
        raise ConnectionError("dropped")

    with pytest.raises(IngestError, match="could not be downloaded"):
        download_voice_model("tiny", root=tmp_path, downloader=broken)
    verify_voice_model("tiny", root=tmp_path)
    assert [path.name for path in tmp_path.iterdir()] == ["tiny"]


def test_verify_refuses_a_model_never_downloaded(tmp_path: Path) -> None:
    with pytest.raises(IngestError, match="--download-voice-model base"):
        verify_voice_model("base", root=tmp_path)


def test_verify_refuses_a_missing_tokenizer(tmp_path: Path) -> None:
    model = download_voice_model("tiny", root=tmp_path, downloader=_downloader())
    (model.path / "tokenizer.json").unlink()
    with pytest.raises(IngestError, match=r"missing tokenizer\.json"):
        verify_voice_model("tiny", root=tmp_path)


@pytest.mark.parametrize("change", ["tamper", "add", "manifest"])
def test_verify_refuses_a_changed_model(change: str, tmp_path: Path) -> None:
    model = download_voice_model("tiny", root=tmp_path, downloader=_downloader())
    if change == "tamper":
        (model.path / "model.bin").write_bytes(b"swapped weights")
    elif change == "add":
        (model.path / "preprocessor_config.json").write_text("{}")
    else:
        (model.path / MANIFEST_NAME).write_text("not json")
    with pytest.raises(IngestError):
        verify_voice_model("tiny", root=tmp_path)


def test_load_never_downloads(
    tmp_path: Path, stub_whisper: type[_StubWhisper], monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_download(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("loading a model must never download one")

    monkeypatch.setattr(voice, "_hub_download", no_download)
    with pytest.raises(IngestError, match="not downloaded"):
        load_transcriber("tiny", root=tmp_path)
    assert stub_whisper.instances == []


def test_load_is_local_offline_and_restores_the_environment(
    tmp_path: Path, stub_whisper: type[_StubWhisper], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HF_HUB_OFFLINE", raising=False)
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", "0")
    model = download_voice_model("tiny", root=tmp_path, downloader=_downloader())
    transcribe = load_transcriber("tiny", root=tmp_path)
    (call,) = stub_whisper.instances
    assert call["path"] == str(model.path)
    assert call["local_files_only"] is True
    assert call["device"] == "cpu"
    assert call["env"] == {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
    assert transcribe(b"RIFF....", "memo.wav") == "hello world"
    assert "HF_HUB_OFFLINE" not in os.environ
    assert os.environ["TRANSFORMERS_OFFLINE"] == "0"


def test_a_transcription_failure_is_an_ingest_error(
    tmp_path: Path, stub_whisper: type[_StubWhisper], monkeypatch: pytest.MonkeyPatch
) -> None:
    download_voice_model("tiny", root=tmp_path, downloader=_downloader())

    def broken(self: _StubWhisper, audio: Any, **kwargs: Any) -> None:
        raise RuntimeError("bad audio")

    monkeypatch.setattr(_StubWhisper, "transcribe", broken)
    transcribe = load_transcriber("tiny", root=tmp_path)
    with pytest.raises(IngestError, match=r"memo\.wav: could not be transcribed"):
        transcribe(b"x", "memo.wav")


def test_missing_faster_whisper_names_the_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "faster_whisper", None)
    with pytest.raises(IngestError, match=r"engram-mcp-server\[voice\]"):
        load_transcriber("tiny", root=tmp_path)
