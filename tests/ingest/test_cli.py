"""``engram ingest`` through the Typer app, with a stand-in for ``engram serve``.

The stand-in records every ``capture_thought`` call it receives, so each test can read
back exactly what the command sent.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from typer.testing import CliRunner

from engram.cli import app
from engram.cli import ingest as ingest_cli
from engram.ingest import run as run_module
from engram.ingest.fetch import Fetched
from tests.harvest.test_apply import _STUB_SERVE
from tests.ingest.samples import MARKER, SAMPLES

EXITS_AT_ONCE = [sys.executable, "-c", "raise SystemExit(3)"]


@dataclass(frozen=True)
class Setup:
    """A vault named ``primary``, the stand-in serve's record, and an inbox."""

    config: Path
    record: Path
    inbox: Path
    tmp: Path

    def sent(self) -> list[dict[str, Any]]:
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text().splitlines()]


def serve_with(monkeypatch: pytest.MonkeyPatch, command: list[str]) -> None:
    monkeypatch.setattr(ingest_cli._Capture, "command", lambda self: list(command))


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_config_home: Path) -> Setup:
    del user_config_home
    vault = tmp_path / "vault"
    (vault / "thoughts").mkdir(parents=True)
    config = vault / "engram.config.yaml"
    config.write_text("vault_name: primary\n", encoding="utf-8")
    script = tmp_path / "stub_serve.py"
    script.write_text(_STUB_SERVE, encoding="utf-8")
    record = tmp_path / "record.jsonl"
    serve_with(monkeypatch, [sys.executable, str(script), str(record)])
    return Setup(config=config, record=record, inbox=tmp_path / "inbox", tmp=tmp_path)


def _invoke(setup: Setup, *args: str) -> Result:
    return CliRunner().invoke(app, ["ingest", *args, "--config", str(setup.config)])


def _doc(folder: Path, name: str, data: bytes) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


# --- sources ----------------------------------------------------------------------------


def test_files_are_captured_as_sensitive_with_their_tags(setup: Setup) -> None:
    notes = _doc(setup.tmp / "docs", "notes.md", f"# Gate notes\n\n{MARKER} rose.\n".encode())
    deck = _doc(setup.tmp / "docs", "deck.pptx", SAMPLES[".pptx"]())
    result = _invoke(setup, str(notes), str(deck), "--tag", "trip")
    assert result.exit_code == 0, result.output
    sent = setup.sent()
    assert len(sent) == 2
    for call in sent:
        meta = call["metadata"]
        assert meta["portability"] == "sensitive"
        assert meta["source"] == "ingest"
        assert meta["tags"] == ["ingested", "trip"]
        assert meta["vault"] == "primary"
        [source] = meta["sources"]
        assert source["kind"] == "file"
        assert "/" not in source["ref"].partition("#")[0]
        assert MARKER in call["content"]
    assert sent[0]["content"] == f"# Gate notes\n\n{MARKER} rose."
    assert result.stdout.count("ingested  ") == 2


def test_portability_and_json_output(setup: Setup) -> None:
    notes = _doc(setup.tmp, "notes.txt", b"Plain words.\n")
    result = _invoke(setup, str(notes), "--portability", "block", "--json")
    assert result.exit_code == 0, result.output
    [row] = json.loads(result.stdout)
    assert row["status"] == "ingested"
    assert row["parts"] == 1
    assert len(row["thought_ids"]) == 1
    assert setup.sent()[0]["metadata"]["portability"] == "block"


def test_a_failing_source_does_not_stop_the_rest_and_exits_1(setup: Setup) -> None:
    good = _doc(setup.tmp, "good.md", b"# Good\n\nkept\n")
    bad = _doc(setup.tmp, "bad.zip", b"PK\x03\x04")
    missing = setup.tmp / "missing.md"
    result = _invoke(setup, str(bad), str(missing), str(good))
    assert result.exit_code == 1, result.output
    assert [call["content"] for call in setup.sent()] == ["# Good\n\nkept"]
    assert "failed    " in result.stdout
    assert "not a type engram ingests" in result.stdout


def test_a_document_too_long_is_refused_naming_the_flag(setup: Setup) -> None:
    long = _doc(setup.tmp, "long.txt", ("word " * 20000).encode())
    result = _invoke(setup, str(long), "--max-parts", "1")
    assert result.exit_code == 1
    assert "--max-parts 1" in result.stdout
    assert setup.sent() == []


def test_a_serve_that_will_not_start_fails_every_source(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_with(monkeypatch, EXITS_AT_ONCE)
    notes = _doc(setup.tmp, "notes.md", b"# Notes\n\nwords\n")
    result = _invoke(setup, str(notes), "--json")
    assert result.exit_code == 1, result.output
    [row] = json.loads(result.stdout)
    assert row["status"] == "failed"
    assert "engram serve" in row["error"]


def test_dry_run_captures_nothing_and_needs_no_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_config_home: Path
) -> None:
    del user_config_home
    serve_with(monkeypatch, EXITS_AT_ONCE)
    notes = _doc(tmp_path, "notes.md", f"# Notes\n\n{MARKER}\n".encode())
    result = CliRunner().invoke(app, ["ingest", str(notes), "--dry-run", "--json"])
    assert result.exit_code == 0, result.output
    [row] = json.loads(result.stdout)
    assert row["status"] == "dry-run"
    assert row["parts"] == [f"# Notes\n\n{MARKER}"]


def test_a_url_is_fetched_once_and_its_ref_is_the_served_url(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    fetched: list[str] = []

    def fake_fetch(raw: str, **_: Any) -> Fetched:
        fetched.append(raw)
        return Fetched(
            url="https://example.invalid/posts/gaskets",
            content_type="text/html",
            data=SAMPLES[".html"](),
        )

    monkeypatch.setattr(run_module, "fetch_url", fake_fetch)
    result = _invoke(setup, "https://example.invalid/posts/gaskets#top")
    assert result.exit_code == 0, result.output
    assert fetched == ["https://example.invalid/posts/gaskets#top"]
    [call] = setup.sent()
    [source] = call["metadata"]["sources"]
    assert (source["ref"], source["kind"]) == ("https://example.invalid/posts/gaskets", "url")


# --- the inbox --------------------------------------------------------------------------


def test_the_inbox_moves_each_file_by_its_outcome(setup: Setup) -> None:
    _doc(setup.inbox, "good.md", b"# Good\n\nkept\n")
    _doc(setup.inbox, "bad.zip", b"PK\x03\x04")
    _doc(setup.inbox, "half.pdf.crdownload", b"%PDF")
    result = _invoke(setup, "--inbox", "--inbox-dir", str(setup.inbox), "--settle", "0")
    assert result.exit_code == 1, result.output
    assert [call["content"] for call in setup.sent()] == ["# Good\n\nkept"]
    assert (setup.inbox / ".ingested" / "good.md").is_file()
    assert (setup.inbox / ".failed" / "bad.zip").is_file()
    note = (setup.inbox / ".failed" / "bad.zip.error.txt").read_text()
    assert "not a type engram ingests" in note
    assert (setup.inbox / "half.pdf.crdownload").is_file()
    again = _invoke(setup, "--inbox", "--inbox-dir", str(setup.inbox), "--settle", "0")
    assert again.exit_code == 0, again.output
    assert len(setup.sent()) == 1


def test_the_inbox_keeps_a_file_when_serve_cannot_be_used(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_with(monkeypatch, EXITS_AT_ONCE)
    _doc(setup.inbox, "a.md", b"# A\n\nwords\n")
    _doc(setup.inbox, "b.md", b"# B\n\nwords\n")
    result = _invoke(setup, "--inbox", "--inbox-dir", str(setup.inbox), "--settle", "0")
    assert result.exit_code == 1, result.output
    assert "left in the inbox" in result.stdout
    assert sorted(p.name for p in setup.inbox.iterdir() if p.is_file()) == ["a.md", "b.md"]
    assert not (setup.inbox / ".failed").exists()


def test_the_inbox_dry_run_moves_nothing(setup: Setup, monkeypatch: pytest.MonkeyPatch) -> None:
    serve_with(monkeypatch, EXITS_AT_ONCE)
    _doc(setup.inbox, "a.md", b"# A\n\nwords\n")
    args = ("--inbox", "--inbox-dir", str(setup.inbox), "--settle", "0", "--dry-run")
    result = _invoke(setup, *args)
    assert result.exit_code == 0, result.output
    assert "would ingest  a.md" in result.stdout
    assert (setup.inbox / "a.md").is_file()
    assert not (setup.inbox / ".ingested").exists()


def test_an_inbox_inside_the_vault_is_refused(setup: Setup) -> None:
    inside = setup.config.parent / "thoughts" / "drop"
    result = _invoke(setup, "--inbox", "--inbox-dir", str(inside))
    assert result.exit_code == 2
    assert "overlaps the vault" in result.stderr
    assert not inside.exists()


# --- usage ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "give at least one SOURCE"),
        (("x.md", "--inbox"), "not both"),
        (("x.md", "--watch"), "go with --inbox"),
        (("x.md", "--inbox-dir", "somewhere"), "go with --inbox"),
        (("--inbox", "--watch", "--dry-run"), "cannot --watch"),
        (("x.md", "--download-voice-model", "base"), "does nothing else"),
        (("--download-voice-model", "enormous"), "unknown voice model"),
    ],
)
def test_usage_errors_exit_2(setup: Setup, args: tuple[str, ...], message: str) -> None:
    result = _invoke(setup, *args)
    assert result.exit_code == 2, result.output
    assert message in result.stderr
    assert setup.sent() == []


def test_the_download_is_the_only_path_to_the_voice_model(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    import engram.ingest.voice as voice

    asked: list[tuple[str, Path | None]] = []

    def fake_download(size: str, *, root: Path | None = None) -> voice.VoiceModel:
        asked.append((size, root))
        return voice.VoiceModel(size=size, path=setup.tmp / "models" / size)

    monkeypatch.setattr(voice, "download_voice_model", fake_download)
    folder = setup.tmp / "models"
    result = _invoke(setup, "--download-voice-model", "tiny", "--voice-model-dir", str(folder))
    assert result.exit_code == 0, result.output
    assert asked == [("tiny", folder)]
    assert "one network call" in result.stdout


def test_a_memo_without_a_downloaded_model_fails_and_says_how(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("faster_whisper")
    memo = _doc(setup.tmp, "memo.m4a", b"\x00\x00")
    folder = setup.tmp / "no-models"
    result = _invoke(setup, str(memo), "--voice-model-dir", str(folder))
    assert result.exit_code == 1, result.output
    assert "engram ingest --download-voice-model base" in result.stdout
    assert not folder.exists() or not any(folder.iterdir())
    assert setup.sent() == []
