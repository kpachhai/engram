"""The documented MCP tool surface matches what the two server builders serve.

README's "Tools exposed via MCP" section and ARCHITECTURE's MCP table are what a
reader checks before wiring a client, so a tool added to a builder without them,
or a doc naming a tool no builder serves, fails here. The names come from
``fastmcp.Client.list_tools()`` on a real server over a ``tmp_path`` vault. The
doc checks compare against that served set; ``CORE_TOOLS`` and ``LLM_TOOLS``
below are copied lists that only pin which builder serves which tool.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP

from engram.config.models import (
    AggregatorConfig,
    BriefConfig,
    CaptureConfig,
    EffectiveConfig,
    SyncConfig,
)
from engram.mcp.deps import HandlerDeps
from engram.mcp.server import build_multivault_server, build_server
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage

REPO_ROOT = Path(__file__).resolve().parents[2]
README = REPO_ROOT / "README.md"
ARCHITECTURE = REPO_ROOT / "docs" / "ARCHITECTURE.md"
CONTRIBUTING = REPO_ROOT / "CONTRIBUTING.md"

README_SECTION = "## Tools exposed via MCP"
ARCHITECTURE_SECTION = "## MCP API surface"

CORE_TOOLS = frozenset(
    {
        "capture_thought",
        "search_thoughts",
        "list_thoughts",
        "thought_stats",
        "fetch",
        "delete_thought",
        "supersede_thought",
        "link_thoughts",
        "verify_thought",
        "get_context",
        "memory_files",
        "search_collections",
    }
)
#: Tools engram served while it still called a model; it calls none now.
RETIRED_TOOLS = frozenset({"summarize_thought", "synthesize_thoughts"})

#: Number words a doc may open its tool count with.
_NUMBER_WORDS = {
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
}
_WORD_FOR = {number: word for word, number in _NUMBER_WORDS.items()}

#: The sentence README and ARCHITECTURE carry about what `engram serve` serves; the
#: number comes from CORE_TOOLS, so it has one source.
SAME_TOOLS_PHRASE = (
    f"`engram serve` serves the same {_WORD_FOR[len(CORE_TOOLS)]} tools whether or not "
    "a second vault is mounted"
)

#: The condition `extra_vaults_for` in `src/engram/cli/serve.py` implements, as
#: ARCHITECTURE states it; `tests/cli/test_serve_extra_vaults.py` pins the function.
CONDITION_PHRASE = "an entry whose name differs from the served vault's `vault_name`"
LISTED_PHRASE = "the served vault is itself one of the listed vaults"

_README_TOOL = re.compile(r"^- `([a-z_]+)\(", re.MULTILINE)
_TABLE_TOOL = re.compile(r"^\| `([a-z_]+)` \|", re.MULTILINE)
_COUNT_LINE = re.compile(r"^([A-Za-z]+) tools\b")

_DIM = 4


class _Embedder:
    dimension: int = _DIM
    model_name: str = "stub-model"

    def embed(self, text: str) -> list[float]:
        del text
        return [1.0, 0.0, 0.0, 0.0]

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


@pytest.fixture
def vault(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    storage = VaultStorage(
        thoughts_dir=tmp_path / "primary" / "thoughts",
        index_db_path=tmp_path / "primary" / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name="primary",
    )
    yield storage
    storage.close()


def _single(storage: VaultStorage) -> FastMCP[Any]:
    return build_server(
        storage,
        _Embedder(),
        default_user="surface-tester",
        index_dir=storage.thoughts_dir.parent / ".indexes",
    )


def _multi(storage: VaultStorage) -> FastMCP[Any]:
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    root = storage.thoughts_dir.parent
    config = EffectiveConfig(
        default_user="surface-tester",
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
    deps = HandlerDeps(
        registry=registry,
        embedder=embedder,
        config=config,
    )
    return build_multivault_server(registry, embedder, deps, default_user="surface-tester")


async def _served(build: Callable[[VaultStorage], FastMCP[Any]], storage: VaultStorage) -> set[str]:
    async with Client(build(storage)) as client:
        return {tool.name for tool in await client.list_tools()}


def _section(path: Path, heading: str) -> str:
    """The text under ``heading`` up to the next level-2 heading."""
    text = path.read_text(encoding="utf-8")
    start = text.index(f"\n{heading}\n") + len(heading) + 2
    end = text.find("\n## ", start)
    return text[start:] if end == -1 else text[start:end]


def _stated_count(section: str) -> int:
    """The number word the section's first paragraph opens with ("Eleven tools ...")."""
    first_line = section.strip().splitlines()[0]
    match = _COUNT_LINE.match(first_line)
    assert match, f"no '<number> tools' opening in: {first_line!r}"
    word = match.group(1).lower()
    assert word in _NUMBER_WORDS, f"unknown number word {word!r} in: {first_line!r}"
    return _NUMBER_WORDS[word]


def _flat(text: str) -> str:
    return " ".join(text.split())


async def test_single_vault_server_serves_the_core_tools(vault: VaultStorage) -> None:
    assert await _served(_single, vault) == CORE_TOOLS


async def test_multivault_server_serves_the_same_tools(vault: VaultStorage) -> None:
    single = await _served(_single, vault)
    multi = await _served(_multi, vault)
    assert multi == single == CORE_TOOLS
    assert not multi & RETIRED_TOOLS


async def test_readme_lists_every_served_tool_and_no_other(vault: VaultStorage) -> None:
    served = await _served(_multi, vault)
    documented = _README_TOOL.findall(_section(README, README_SECTION))
    assert sorted(served - set(documented)) == [], "served but missing from README"
    assert sorted(set(documented) - served) == [], "named in README but not served"
    assert len(documented) == len(set(documented)), f"a tool is listed twice: {documented}"


async def test_architecture_table_lists_every_served_tool_and_no_other(vault: VaultStorage) -> None:
    served = await _served(_multi, vault)
    documented = _TABLE_TOOL.findall(_section(ARCHITECTURE, ARCHITECTURE_SECTION))
    assert sorted(served - set(documented)) == [], "served but missing from ARCHITECTURE"
    assert sorted(set(documented) - served) == [], "named in ARCHITECTURE but not served"
    assert len(documented) == len(set(documented)), f"a tool is listed twice: {documented}"


async def test_both_docs_state_the_served_count(vault: VaultStorage) -> None:
    served = await _served(_multi, vault)
    readme_count = _stated_count(_section(README, README_SECTION))
    architecture_count = _stated_count(_section(ARCHITECTURE, ARCHITECTURE_SECTION))
    assert readme_count == architecture_count == len(served)


@pytest.mark.parametrize(
    ("path", "heading"),
    [
        pytest.param(README, README_SECTION, id="README"),
        pytest.param(ARCHITECTURE, ARCHITECTURE_SECTION, id="ARCHITECTURE"),
    ],
)
def test_docs_say_serve_serves_the_same_tools_with_one_vault_or_more(
    path: Path, heading: str
) -> None:
    text = _flat(_section(path, heading))
    assert SAME_TOOLS_PHRASE in text, f"{path.name} lacks: {SAME_TOOLS_PHRASE}"


def test_architecture_states_when_a_second_vault_is_mounted() -> None:
    text = _flat(_section(ARCHITECTURE, ARCHITECTURE_SECTION))
    assert CONDITION_PHRASE in text, f"ARCHITECTURE.md lacks: {CONDITION_PHRASE}"
    assert LISTED_PHRASE in text, f"ARCHITECTURE.md lacks: {LISTED_PHRASE}"


def test_contributing_states_the_core_count() -> None:
    """CONTRIBUTING's "keep the core stable" rule names the core by its size."""
    text = _flat(CONTRIBUTING.read_text(encoding="utf-8"))
    phrase = f"Keep the {_WORD_FOR[len(CORE_TOOLS)]}-tool core stable"
    assert phrase in text, f"CONTRIBUTING.md lacks: {phrase}"


def test_architecture_names_the_function_that_decides() -> None:
    assert "`extra_vaults_for`" in _section(ARCHITECTURE, ARCHITECTURE_SECTION)
