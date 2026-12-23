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
import subprocess
from collections.abc import Callable, Generator, Iterable
from pathlib import Path
from typing import Any

import pytest
from fastmcp import Client, FastMCP

from engram.config.models import (
    AggregatorConfig,
    BriefConfig,
    CaptureConfig,
    EffectiveConfig,
    McpConfig,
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
QUICKSTART = REPO_ROOT / "docs" / "QUICKSTART.md"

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
    }
)
#: Tools served only when their ``mcp.serve_*`` flag is set to true.
OPTIONAL_TOOLS = frozenset({"memory_files", "search_collections"})
#: The sentence that opens a doc's list of the optional tools, after the default ones.
OPTIONAL_LEAD = "Two more are off by default"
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
#: Any "<number word> tools" phrase; number words only, so another product's digit
#: count (COMPARISONS' "25 tools") is never read as engram's.
_ANY_COUNT = re.compile(
    r"\b(" + "|".join(_NUMBER_WORDS) + r")[ -](?:core |MCP |engram )?tools?\b",
    re.IGNORECASE,
)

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


#: Both optional tools switched on, so a server lists everything the docs may name.
ALL_ON = McpConfig(serve_memory_files=True, serve_search_collections=True)


def _single(storage: VaultStorage, mcp_config: McpConfig | None = None) -> FastMCP[Any]:
    return build_server(
        storage,
        _Embedder(),
        default_user="surface-tester",
        index_dir=storage.thoughts_dir.parent / ".indexes",
        mcp_config=mcp_config,
    )


def _multi(storage: VaultStorage, mcp_config: McpConfig | None = None) -> FastMCP[Any]:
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
        mcp=mcp_config or McpConfig(),
    )
    embedder = _Embedder()
    deps = HandlerDeps(
        registry=registry,
        embedder=embedder,
        config=config,
    )
    return build_multivault_server(registry, embedder, deps, default_user="surface-tester")


_Builder = Callable[[VaultStorage, McpConfig | None], FastMCP[Any]]


async def _served(
    build: _Builder, storage: VaultStorage, mcp_config: McpConfig | None = None
) -> set[str]:
    async with Client(build(storage, mcp_config)) as client:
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


def _tracked_docs() -> list[Path]:
    """Every tracked markdown file a reader may take a tool count from."""
    result = subprocess.run(
        ["git", "ls-files", "--", "README.md", "CONTRIBUTING.md", "CLAUDE.md", "docs"],  # noqa: S607 - resolved from PATH by design
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    docs = [REPO_ROOT / line for line in result.stdout.splitlines() if line.endswith(".md")]
    assert docs, "git ls-files returned nothing; this test would prove nothing"
    return docs


def _misstated_counts(paths: Iterable[Path], expected: int) -> list[str]:
    """Each "<number word> tools" phrase in ``paths`` whose number is not ``expected``."""
    found: list[str] = []
    for path in paths:
        text = _flat(path.read_text(encoding="utf-8"))
        for match in _ANY_COUNT.finditer(text):
            if _NUMBER_WORDS[match.group(1).lower()] != expected:
                found.append(f"{path.name}: {match.group(0)}")
    return found


async def test_single_vault_server_serves_the_core_tools(vault: VaultStorage) -> None:
    assert await _served(_single, vault) == CORE_TOOLS


async def test_multivault_server_serves_the_same_tools(vault: VaultStorage) -> None:
    single = await _served(_single, vault)
    multi = await _served(_multi, vault)
    assert multi == single == CORE_TOOLS
    assert not multi & RETIRED_TOOLS


@pytest.mark.parametrize(
    ("path", "heading", "pattern"),
    [
        pytest.param(README, README_SECTION, _README_TOOL, id="README"),
        pytest.param(ARCHITECTURE, ARCHITECTURE_SECTION, _TABLE_TOOL, id="ARCHITECTURE"),
    ],
)
async def test_docs_list_the_optional_tools_apart_from_the_default_ones(
    vault: VaultStorage, path: Path, heading: str, pattern: re.Pattern[str]
) -> None:
    default, lead, optional = _section(path, heading).partition(OPTIONAL_LEAD)
    assert lead, f"{path.name} lacks: {OPTIONAL_LEAD}"
    assert set(pattern.findall(default)) == await _served(_multi, vault)
    assert set(pattern.findall(optional)) == OPTIONAL_TOOLS
    for flag in ("mcp.serve_memory_files", "mcp.serve_search_collections"):
        assert flag in optional, f"{path.name} does not say how to turn {flag} on"


async def test_readme_lists_every_served_tool_and_no_other(vault: VaultStorage) -> None:
    served = await _served(_multi, vault, ALL_ON)
    documented = _README_TOOL.findall(_section(README, README_SECTION))
    assert sorted(served - set(documented)) == [], "served but missing from README"
    assert sorted(set(documented) - served) == [], "named in README but not served"
    assert len(documented) == len(set(documented)), f"a tool is listed twice: {documented}"


async def test_architecture_table_lists_every_served_tool_and_no_other(vault: VaultStorage) -> None:
    served = await _served(_multi, vault, ALL_ON)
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


def test_no_doc_states_another_tool_count() -> None:
    assert _misstated_counts(_tracked_docs(), len(CORE_TOOLS)) == []


@pytest.mark.parametrize(
    ("text", "flagged"),
    [
        ("you should see twelve engram tools registered", True),
        ("The twelve MCP tools are deterministic", True),
        ("The twelve\nMCP tools are deterministic", True),
        ("Twelve tools, all deterministic", True),
        ("keep the eleven-tool core stable", True),
        ("Ten MCP tools", False),
        ("Keep the ten-tool core stable", False),
        ("ten tools against engraph's 25", False),
        ("it often tools around", False),
    ],
)
def test_the_count_scanner_discriminates(tmp_path: Path, text: str, flagged: bool) -> None:
    doc = tmp_path / "doc.md"
    doc.write_text(text, encoding="utf-8")
    assert bool(_misstated_counts([doc], 10)) is flagged


def test_a_planted_twelve_in_quickstart_is_caught(tmp_path: Path) -> None:
    copy = tmp_path / "QUICKSTART.md"
    copy.write_text(
        QUICKSTART.read_text(encoding="utf-8") + "\nyou should see twelve tools registered\n",
        encoding="utf-8",
    )
    assert "QUICKSTART.md: twelve tools" in _misstated_counts([copy], len(CORE_TOOLS))


async def test_quickstart_names_every_served_tool(vault: VaultStorage) -> None:
    served = await _served(_multi, vault)
    paragraph = next(
        p for p in QUICKSTART.read_text(encoding="utf-8").split("\n\n") if "tools registered" in p
    )
    assert sorted(served - set(re.findall(r"`([a-z_]+)`", paragraph))) == []


#: Tools whose multi-vault description adds a note; every other tool must match exactly.
MULTI_NOTE_TOOLS = frozenset(
    {
        "capture_thought",
        "search_thoughts",
        "list_thoughts",
        "thought_stats",
        "fetch",
        "delete_thought",
        "supersede_thought",
        "link_thoughts",
    }
)


def description_drift(single: dict[str, str], multi: dict[str, str]) -> list[str]:
    """Names of tools whose multi-vault description is not the single text,
    optionally plus a note.
    """
    return sorted(
        name
        for name in single.keys() | multi.keys()
        if name not in single
        or name not in multi
        or not (multi[name] == single[name] or multi[name].startswith(single[name] + "\n\n"))
    )


async def _descriptions(build: _Builder, storage: VaultStorage) -> dict[str, str]:
    async with Client(build(storage, ALL_ON)) as client:
        return {tool.name: tool.description or "" for tool in await client.list_tools()}


async def test_both_builders_serve_the_same_tools(vault: VaultStorage) -> None:
    single = await _descriptions(_single, vault)
    multi = await _descriptions(_multi, vault)
    assert set(single) == set(multi)


async def test_each_multi_vault_description_starts_with_the_single_vault_text(
    vault: VaultStorage,
) -> None:
    single = await _descriptions(_single, vault)
    multi = await _descriptions(_multi, vault)
    assert description_drift(single, multi) == []


async def test_only_the_listed_tools_carry_a_multi_vault_note(vault: VaultStorage) -> None:
    single = await _descriptions(_single, vault)
    multi = await _descriptions(_multi, vault)
    assert {name for name in multi if multi[name] != single[name]} == MULTI_NOTE_TOOLS


def test_the_check_fails_when_one_description_is_edited_alone() -> None:
    single = {"fetch": "Lookup a thought.", "get_context": "Brief."}
    multi = {"fetch": "Lookup a thought by id.\n\nPrimary only.", "get_context": "Brief."}
    assert description_drift(single, multi) == ["fetch"]
    assert description_drift(single, {**multi, "fetch": "Lookup a thought.\n\nPrimary only."}) == []


async def test_fetch_states_null_for_an_unknown_id_in_both_builders(vault: VaultStorage) -> None:
    single = await _descriptions(_single, vault)
    multi = await _descriptions(_multi, vault)
    phrase = "Returns ``thought: null`` if absent."
    assert phrase in _flat(single["fetch"])
    assert phrase in _flat(multi["fetch"])


@pytest.mark.parametrize(
    ("tool", "phrase"),
    [
        ("capture_thought", "Routing precedence"),
        ("capture_thought", "captured_by"),
        ("search_thoughts", 'filter.vault == "*"'),
        ("search_thoughts", "Each vault expands through its own links only."),
        ("delete_thought", "engram delete --vault"),
        ("supersede_thought", "metadata.vault`` is ignored"),
        ("link_thoughts", "a link never crosses vaults"),
    ],
)
async def test_multi_vault_facts_survive_the_move(
    vault: VaultStorage, tool: str, phrase: str
) -> None:
    single = await _descriptions(_single, vault)
    multi = await _descriptions(_multi, vault)
    assert _flat(phrase) in _flat(multi[tool])
    assert _flat(phrase) not in _flat(single[tool])
