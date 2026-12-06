"""engram depends on no model vendor's SDK, directly or through another package.

engram is vendor neutral: an AI reaches it only from outside, as an MCP client, and
nothing in engram calls a model provider. This reads the lock file, so a vendor SDK
pulled in by a dependency fails here as surely as one added to ``pyproject.toml``, and
it reads ``src/`` for imports, so a vendored copy fails too.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

#: Client libraries whose purpose is calling a hosted model or a model gateway.
FORBIDDEN_PACKAGES = frozenset(
    {
        "anthropic",
        "openai",
        "google-genai",
        "google-generativeai",
        "google-cloud-aiplatform",
        "vertexai",
        "cohere",
        "mistralai",
        "groq",
        "together",
        "voyageai",
        "replicate",
        "fireworks-ai",
        "ai21",
        "ollama",
        "litellm",
        "langchain",
        "langchain-core",
        "llama-index",
        "llama-index-core",
    }
)

_FORBIDDEN_IMPORT = re.compile(
    r"^\s*(?:import|from)\s+("
    + "|".join(re.escape(name.replace("-", "_")) for name in sorted(FORBIDDEN_PACKAGES))
    + r")(?:[.\s]|$)",
    re.MULTILINE,
)


def _normalise(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def test_lock_file_holds_no_vendor_sdk() -> None:
    lock = tomllib.loads((REPO / "uv.lock").read_text(encoding="utf-8"))
    names = {_normalise(package["name"]) for package in lock["package"]}
    assert names, "uv.lock lists no packages; this check examined nothing"
    assert names & FORBIDDEN_PACKAGES == set()


def test_source_imports_no_vendor_sdk() -> None:
    files = sorted((REPO / "src" / "engram").rglob("*.py"))
    assert files, "no source files found; this check examined nothing"
    offenders = [
        f"{path.relative_to(REPO)}: {match.group(1)}"
        for path in files
        for match in _FORBIDDEN_IMPORT.finditer(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
