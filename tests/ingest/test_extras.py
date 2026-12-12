"""The ingest and voice extras add nothing to the base install, and nothing that calls out.

markitdown's own extras include converters that send a file to a web service (speech
recognition, YouTube transcripts, Azure document services). engram names only the extras
whose converters read local bytes; this test fails the lock if any other one, or a package
only those would pull in, appears.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())
LOCK = tomllib.loads((ROOT / "uv.lock").read_text())

#: markitdown extras whose converters read only the bytes they are given.
LOCAL_EXTRAS = {"docx", "outlook", "pdf", "pptx", "xls", "xlsx"}
#: Packages that exist only to reach a speech, video or cloud document service.
CALLING_PACKAGES = {
    "speechrecognition",
    "pydub",
    "youtube-transcript-api",
    "azure-ai-documentintelligence",
    "azure-identity",
    "azure-core",
    "openai",
}


def _name(requirement: str) -> str:
    return re.split(r"[\[<>=!~; ]", requirement, maxsplit=1)[0].strip().lower()


def _packages() -> dict[str, dict[str, Any]]:
    return {str(entry["name"]).lower(): entry for entry in LOCK["package"]}


def test_base_dependencies_do_not_include_the_extras() -> None:
    base = {_name(requirement) for requirement in PYPROJECT["project"]["dependencies"]}
    assert not base & {"markitdown", "faster-whisper", "ctranslate2", "av"}


def test_extras_are_declared_as_documented() -> None:
    extras = PYPROJECT["project"]["optional-dependencies"]
    ingest = extras["ingest"]
    assert [_name(requirement) for requirement in ingest] == ["markitdown"]
    named = set(re.search(r"\[([^\]]*)\]", ingest[0]).group(1).split(","))  # type: ignore[union-attr]
    assert named == LOCAL_EXTRAS
    assert [_name(requirement) for requirement in extras["voice"]] == ["faster-whisper"]


def test_the_lock_resolves_markitdown_with_local_extras_only() -> None:
    package = _packages()["markitdown"]
    optional = package.get("optional-dependencies", {})
    assert isinstance(optional, dict)
    engram = _packages()["engram-mcp-server"]
    wanted = engram["optional-dependencies"]["ingest"]
    requested = {extra for entry in wanted for extra in entry.get("extra", [])}
    assert requested == LOCAL_EXTRAS


def test_no_calling_package_is_locked() -> None:
    locked = set(_packages())
    assert not locked & CALLING_PACKAGES, sorted(locked & CALLING_PACKAGES)
