"""Transcribe a voice memo on this machine with faster-whisper (ADR 015).

faster-whisper is an optional dependency (``engram-mcp-server[voice]``). Its model is
fetched only by :func:`download_voice_model`, which ``engram ingest
--download-voice-model`` calls; transcribing never downloads anything. A model is loaded
from its own directory and nowhere else: the directory must hold the files a load needs
(without ``tokenizer.json`` faster-whisper would fetch a tokenizer from the Hugging Face
Hub), every file must still match the hashes written when it was downloaded, and the Hub
client is told it is offline while the model loads. The audio is decoded in this process
from bytes engram has already read; nothing about it leaves the machine.

engram runs the model; it never calls one over the network. Like the embedder, this is an
on-device model: its weights are on disk and its output is the memo's words.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from engram.embedding.fastembed import default_fastembed_cache_dir
from engram.errors import IngestError
from engram.utils.atomic_write import atomic_write_text

#: Model size used when the caller names none: multilingual, about 145 MB on disk.
DEFAULT_VOICE_MODEL: Final[str] = "base"
#: Sizes engram will download, each one a faster-whisper model name.
VOICE_MODEL_SIZES: Final[tuple[str, ...]] = (
    "tiny",
    "tiny.en",
    "base",
    "base.en",
    "small",
    "small.en",
    "medium",
    "medium.en",
    "large-v3",
    "turbo",
)
#: Audio file extensions sent to the transcriber.
AUDIO_EXTENSIONS: Final[frozenset[str]] = frozenset(
    {".m4a", ".mp3", ".wav", ".ogg", ".oga", ".opus", ".flac", ".webm", ".aac"}
)
#: Files a model directory must hold before engram will load it.
REQUIRED_MODEL_FILES: Final[tuple[str, ...]] = ("config.json", "model.bin", "tokenizer.json")
#: Written beside the model by a download: the size and each file's sha256.
MANIFEST_NAME: Final[str] = "engram-model.json"

_SIZE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9.-]{0,31}$")
_OFFLINE_ENV: Final[dict[str, str]] = {"HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}
_INSTALL_HINT = (
    "voice memos need the voice extra: install engram-mcp-server[voice] "
    "(for example `uv tool install 'engram-mcp-server[voice]'`)"
)

#: Turns a memo's bytes and its file name into its words.
Transcriber = Callable[[bytes, str], str]
#: Fetches the files of model ``size`` into a directory; replaced in tests.
Downloader = Callable[[str, Path], None]


@dataclass(frozen=True)
class VoiceModel:
    """A downloaded model: its size and the directory it lives in."""

    size: str
    path: Path


def voice_available() -> bool:
    """Whether faster-whisper can be imported, without importing it here."""
    import importlib.util

    return importlib.util.find_spec("faster_whisper") is not None


def is_audio(extension: str) -> bool:
    """Whether a file with ``extension`` is a voice memo."""
    return extension.lower() in AUDIO_EXTENSIONS


def voice_models_root() -> Path:
    """Where voice models live: ``whisper/`` under the directory engram keeps models in."""
    return default_fastembed_cache_dir() / "whisper"


def _checked_size(size: str) -> str:
    if size not in VOICE_MODEL_SIZES or not _SIZE_PATTERN.match(size):
        msg = f"unknown voice model {size!r}; choose one of {', '.join(VOICE_MODEL_SIZES)}"
        raise IngestError(msg)
    return size


def voice_model_dir(size: str = DEFAULT_VOICE_MODEL, *, root: Path | None = None) -> Path:
    """The directory model ``size`` is downloaded to and loaded from."""
    return (root if root is not None else voice_models_root()) / _checked_size(size)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(1 << 20):
            digest.update(block)
    return digest.hexdigest()


def _model_files(directory: Path) -> dict[str, str]:
    """Each regular file directly in ``directory`` but the manifest, with its sha256."""
    return {
        entry.name: _sha256(entry)
        for entry in sorted(directory.iterdir())
        if entry.is_file() and not entry.is_symlink() and entry.name != MANIFEST_NAME
    }


def _hub_download(size: str, target: Path) -> None:
    """Fetch model ``size`` from the Hugging Face Hub into ``target``. The one download."""
    try:
        from faster_whisper.utils import download_model
    except ImportError as exc:
        raise IngestError(_INSTALL_HINT) from exc
    download_model(size, output_dir=str(target))


def download_voice_model(
    size: str = DEFAULT_VOICE_MODEL,
    *,
    root: Path | None = None,
    downloader: Downloader | None = None,
) -> VoiceModel:
    """Download model ``size`` and record its files' hashes. Called only on request.

    The files land in a temporary directory beside the final one and replace it only once
    every required file is there and the manifest is written, so an interrupted download
    leaves the previous model, or none, never half of one.

    Raises:
        IngestError: for an unknown size, a failed download, or a download missing a file
            a load needs.
    """
    final = voice_model_dir(size, root=root)
    final.parent.mkdir(parents=True, exist_ok=True)
    fetch = downloader if downloader is not None else _hub_download
    staging = Path(tempfile.mkdtemp(prefix=f".{size}.", dir=final.parent))
    try:
        try:
            fetch(size, staging)
        except IngestError:
            raise
        except Exception as exc:
            msg = f"voice model {size} could not be downloaded ({type(exc).__name__}: {exc})"
            raise IngestError(msg) from exc
        # The Hub client keeps its own bookkeeping in a hidden folder; the model is the files.
        shutil.rmtree(staging / ".cache", ignore_errors=True)
        missing = [name for name in REQUIRED_MODEL_FILES if not (staging / name).is_file()]
        if missing:
            msg = f"voice model {size} downloaded without {', '.join(missing)}"
            raise IngestError(msg)
        manifest = {
            "size": size,
            "downloaded_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "files": _model_files(staging),
        }
        atomic_write_text(staging / MANIFEST_NAME, json.dumps(manifest, indent=2) + "\n")
        if final.exists():
            shutil.rmtree(final)
        staging.rename(final)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return VoiceModel(size=size, path=final)


def verify_voice_model(size: str = DEFAULT_VOICE_MODEL, *, root: Path | None = None) -> VoiceModel:
    """The model directory for ``size``, checked against its manifest.

    Raises:
        IngestError: when the model was never downloaded, lacks a required file, has no
            manifest, or a file differs from the hash recorded at download.
    """
    directory = voice_model_dir(size, root=root)
    hint = f"run `engram ingest --download-voice-model {size}`"
    if not directory.is_dir():
        msg = f"voice model {size} is not downloaded; {hint}"
        raise IngestError(msg)
    missing = [name for name in REQUIRED_MODEL_FILES if not (directory / name).is_file()]
    if missing:
        msg = f"voice model {size} is missing {', '.join(missing)}; {hint}"
        raise IngestError(msg)
    try:
        manifest = json.loads((directory / MANIFEST_NAME).read_text())
        recorded = manifest["files"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        msg = f"voice model {size} has no readable {MANIFEST_NAME}; {hint}"
        raise IngestError(msg) from exc
    if not isinstance(recorded, dict) or _model_files(directory) != recorded:
        msg = f"voice model {size} no longer matches the files it was downloaded with; {hint}"
        raise IngestError(msg)
    return VoiceModel(size=size, path=directory)


@contextlib.contextmanager
def _hub_offline() -> Iterator[None]:
    """Tell the Hugging Face client it is offline, and put the environment back after."""
    saved = {name: os.environ.get(name) for name in _OFFLINE_ENV}
    os.environ.update(_OFFLINE_ENV)
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def load_transcriber(size: str = DEFAULT_VOICE_MODEL, *, root: Path | None = None) -> Transcriber:
    """A transcriber for model ``size``, loaded from its verified directory on this machine.

    Raises:
        IngestError: when faster-whisper is not installed or the model fails
            :func:`verify_voice_model` or does not load.
    """
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise IngestError(_INSTALL_HINT) from exc
    model = verify_voice_model(size, root=root)
    try:
        with _hub_offline():
            whisper: Any = WhisperModel(
                str(model.path), device="cpu", compute_type="int8", local_files_only=True
            )
    except Exception as exc:
        msg = f"voice model {size} did not load ({type(exc).__name__}: {exc})"
        raise IngestError(msg) from exc

    def transcribe(data: bytes, filename: str) -> str:
        try:
            with _hub_offline():
                segments, _info = whisper.transcribe(io.BytesIO(data), vad_filter=True)
                words = " ".join(segment.text.strip() for segment in segments)
        except Exception as exc:
            msg = f"{filename}: could not be transcribed ({type(exc).__name__}: {exc})"
            raise IngestError(msg) from exc
        return " ".join(words.split())

    return transcribe


__all__ = [
    "AUDIO_EXTENSIONS",
    "DEFAULT_VOICE_MODEL",
    "MANIFEST_NAME",
    "REQUIRED_MODEL_FILES",
    "VOICE_MODEL_SIZES",
    "Downloader",
    "Transcriber",
    "VoiceModel",
    "download_voice_model",
    "is_audio",
    "load_transcriber",
    "verify_voice_model",
    "voice_available",
    "voice_model_dir",
    "voice_models_root",
]
