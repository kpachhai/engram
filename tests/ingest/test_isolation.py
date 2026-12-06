"""The base install never loads markitdown or faster-whisper.

Each check runs in a fresh interpreter, so modules an earlier test imported do not count.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

OPTIONAL = ("markitdown", "faster_whisper", "ctranslate2", "av", "magika")


def _loaded_after(statement: str) -> list[str]:
    code = (
        f"import json, sys\n{statement}\n"
        f"print(json.dumps(sorted(m for m in {OPTIONAL!r} "
        "if m in sys.modules or any(k.startswith(m + '.') for k in sys.modules))))"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
    )
    loaded: list[str] = json.loads(result.stdout.strip().splitlines()[-1])
    return loaded


@pytest.mark.parametrize(
    "statement",
    [
        "import engram",
        "import engram.cli",
        "from engram.cli import app",
        "import engram.mcp.server",
        "import engram.ingest.run",
        "import engram.cli.ingest",
    ],
)
def test_optional_packages_are_not_imported(statement: str) -> None:
    assert _loaded_after(statement) == []


def test_ingest_run_does_not_load_the_server_stack() -> None:
    code = (
        "import sys\nimport engram.ingest.run\n"
        "print(sorted(m for m in ('mcp', 'fastmcp') if m in sys.modules))"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
    )
    assert result.stdout.strip() == "[]"
