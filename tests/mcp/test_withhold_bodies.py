"""``mcp.withhold_bodies_for`` end to end through ``fastmcp.Client``, on both server builders.

A withheld thought comes back with its id and metadata and ``content`` set to
``[withheld: portability=<tier>]``. The tests are grouped by what they hold: a withheld body
never comes back from a read tool or the brief; budgets, capture hints, delete
previews and supersede responses carry no withheld text; withholding every tier still names
every thought; and a config that withholds nothing changes no tool's output.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Generator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_args
from uuid import UUID

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError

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
from engram.models.frontmatter import Portability
from engram.models.mcp import ContextOutput
from engram.models.thought import is_withheld, withheld_tiers
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage

_DIM = 4
_VECTOR = [1.0, 0.0, 0.0, 0.0]
_TIERS: tuple[Portability, ...] = ("portable", "sensitive", "block")

#: One Decision per tier. Each body carries a word that appears nowhere else, so finding the
#: word anywhere in a response (a body, a preview, a file name) means the body leaked.
_SEED: dict[Portability, str] = {
    "portable": "[Decision] zqportable crossings use the north gate",
    "sensitive": "[Decision] zqsensitive vendor picked for hosting",
    "block": "[Decision] zqblock payroll detail never leaves",
}
_WORD: dict[Portability, str] = {tier: f"zq{tier}" for tier in _TIERS}


def _marker(tier: str) -> str:
    return f"[withheld: portability={tier}]"


class _Embedder:
    """Every text embeds to the same vector, so every thought matches every query."""

    dimension: int = _DIM
    model_name: str = "stub-model"

    def embed(self, text: str) -> list[float]:
        del text
        return list(_VECTOR)

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


def _open(root: Path, name: str = "primary") -> VaultStorage:
    return VaultStorage(
        thoughts_dir=root / "thoughts",
        index_db_path=root / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name=name,
    )


@pytest.fixture
def vault(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    storage = _open(tmp_path / "primary")
    yield storage
    storage.close()


def _seed(storage: VaultStorage) -> dict[Portability, str]:
    """One Decision per tier; returns their ids by tier."""
    ids: dict[Portability, str] = {}
    for tier, content in _SEED.items():
        thought = storage.capture(content=content, embedding=list(_VECTOR), portability=tier)
        ids[tier] = str(thought.id)
    return ids


def _single(
    storage: VaultStorage, withhold: Sequence[Portability] | None = (), **_: Any
) -> FastMCP[Any]:
    """The single-vault server, withholding nothing unless told.

    ``withhold=None`` passes no ``mcp`` config at all, so engram's own default applies.
    """
    extra: dict[str, Any] = {}
    if withhold is not None:
        extra["mcp_config"] = McpConfig(withhold_bodies_for=list(withhold))
    return build_server(
        storage,
        _Embedder(),
        default_user="withhold-tester",
        index_dir=storage.thoughts_dir.parent / ".indexes",
        **extra,
    )


def _deps(
    storage: VaultStorage,
    withhold: Sequence[Portability] | None = (),
    *,
    extra: VaultStorage | None = None,
) -> HandlerDeps:
    """Handler deps over ``storage``; ``withhold=None`` gives an ``EffectiveConfig`` no ``mcp``."""
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    if extra is not None:
        registry.mount(name="team", storage=extra, role="read-only")
    root = storage.thoughts_dir.parent
    fields: dict[str, Any] = {}
    if withhold is not None:
        fields["mcp"] = McpConfig(withhold_bodies_for=list(withhold))
    config = EffectiveConfig(
        default_user="withhold-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(min_per_vault_results=1),
        capture=CaptureConfig(),
        brief=BriefConfig(),
        **fields,
    )
    return HandlerDeps(
        registry=registry,
        embedder=_Embedder(),
        config=config,
    )


def _multi(
    storage: VaultStorage,
    withhold: Sequence[Portability] | None = (),
    *,
    extra: VaultStorage | None = None,
) -> FastMCP[Any]:
    """The multi-vault server; ``withhold=None`` builds an ``EffectiveConfig`` with no ``mcp``."""
    deps = _deps(storage, withhold, extra=extra)
    return build_multivault_server(
        deps.registry, deps.embedder, deps, default_user="withhold-tester"
    )


_BUILDERS = [pytest.param(_single, id="build_server"), pytest.param(_multi, id="multivault")]


async def _call(server: FastMCP[Any], tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    data = result.structured_content
    assert isinstance(data, dict)
    return data


def _text(body: str | None) -> str | None:
    """A stored body without the newline its markdown file ends it with."""
    return None if body is None else body.rstrip("\n")


def _by_id(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {row["id"]: row for row in rows}


def _shows(data: dict[str, Any], tier: Portability) -> bool:
    """True when the response carries any of ``tier``'s seeded text, wherever it sits."""
    return _WORD[tier] in json.dumps(data)


def test_withhold_tiers_are_exactly_the_portability_tiers() -> None:
    field = McpConfig.model_fields["withhold_bodies_for"]
    (tier_type,) = get_args(field.annotation)
    assert set(get_args(tier_type)) == set(get_args(Portability))
    assert McpConfig().withhold_bodies_for == ["block"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_with_no_mcp_config_block_bodies_are_withheld_and_the_rest_shown(
    vault, build
) -> None:
    ids = _seed(vault)
    for tool, arguments in (("list_thoughts", {}), ("fetch", {"id": ids["block"]})):
        data = await _call(build(vault, None), tool, arguments)
        assert data["withheld_ids"] == [ids["block"]]
        assert not _shows(data, "block")
    listed = await _call(build(vault, None), "list_thoughts", {})
    assert _shows(listed, "portable")
    assert _shows(listed, "sensitive")


# --- a withheld body never comes back ------------------------------------------------------


_SEARCH_ALL = {"query": "gate vendor payroll", "mode": "semantic"}


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_withheld_body_never_comes_back_from_search(vault, build) -> None:
    ids = _seed(vault)
    data = await _call(build(vault, ["block"]), "search_thoughts", _SEARCH_ALL)
    rows = _by_id(data["results"])
    assert set(rows) == set(ids.values())
    blocked = rows[ids["block"]]
    assert blocked["content"] == _marker("block")
    assert (blocked["prefix"], blocked["portability"]) == ("Decision", "block")
    assert blocked["similarity"] == pytest.approx(1.0)
    assert not _shows(data, "block")
    assert data["withheld_ids"] == [ids["block"]]
    assert _text(rows[ids["portable"]]["content"]) == _SEED["portable"]
    assert _text(rows[ids["sensitive"]]["content"]) == _SEED["sensitive"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_withheld_body_never_comes_back_from_list(vault, build) -> None:
    ids = _seed(vault)
    data = await _call(build(vault, ["block"]), "list_thoughts", {})
    rows = _by_id(data["results"])
    assert rows[ids["block"]]["content"] == _marker("block")
    assert not _shows(data, "block")
    assert data["withheld_ids"] == [ids["block"]]
    assert data["total_count"] == 3
    assert _text(rows[ids["portable"]]["content"]) == _SEED["portable"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_withheld_body_never_comes_back_from_fetch(vault, build) -> None:
    ids = _seed(vault)
    vault.add_link(ids["block"], ids["portable"], "relates_to")
    server = build(vault, ["block"])
    data = await _call(server, "fetch", {"id": ids["block"]})
    assert data["thought"]["content"] == _marker("block")
    assert data["thought"]["id"] == ids["block"]
    assert data["withheld_ids"] == [ids["block"]]
    assert data["links"] == [{"id": ids["portable"], "type": "relates_to"}]
    assert not _shows(data, "block")
    other = await _call(server, "fetch", {"id": ids["portable"]})
    assert _text(other["thought"]["content"]) == _SEED["portable"]
    assert other["withheld_ids"] == []
    assert other["backlinks"] == [{"id": ids["block"], "type": "relates_to"}]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_withheld_tier_never_reaches_the_brief(vault, build) -> None:
    ids = _seed(vault)
    asked = {"query": "vendor", "include_sensitive": True}
    data = await _call(build(vault, ["sensitive"]), "get_context", asked)
    assert ids["sensitive"] not in data["included_ids"]
    assert ids["portable"] in data["included_ids"]
    assert not _shows(data, "sensitive")
    assert ids["sensitive"] in (await _call(build(vault), "get_context", asked))["included_ids"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_withholding_portable_leaves_an_empty_brief_that_is_still_valid(vault, build) -> None:
    _seed(vault)
    data = await _call(build(vault, ["portable"]), "get_context", {"query": "gate"})
    parsed = ContextOutput.model_validate(data)
    assert parsed.included_ids == []
    assert parsed.sections == []
    assert parsed.omitted == 0
    assert parsed.text.startswith("Memory brief from engram: 0 thoughts, about 0 tokens")
    assert not any(_shows(data, tier) for tier in _TIERS)


async def test_cross_vault_search_withholds_each_thought_by_its_own_tier(
    vault, tmp_path: Path
) -> None:
    ids = _seed(vault)
    team = _open(tmp_path / "team", name="team")
    try:
        team_id = str(
            team.capture(
                content="[Decision] zqteam rota changes on mondays",
                embedding=list(_VECTOR),
                portability="portable",
            ).id
        )
        everywhere = {**_SEARCH_ALL, "filter": {"vault": "*"}}
        data = await _call(_multi(vault, ["portable"], extra=team), "search_thoughts", everywhere)
        open_data = await _call(
            _multi(vault, ["sensitive"], extra=team), "search_thoughts", everywhere
        )
    finally:
        team.close()
    rows = _by_id(data["results"])
    assert set(rows) == {ids["portable"], team_id}
    assert {rows[ids["portable"]]["vault"], rows[team_id]["vault"]} == {"primary", "team"}
    assert all(row["content"] == _marker("portable") for row in rows.values())
    assert data["withheld_ids"] == [row["id"] for row in data["results"]]
    assert not _shows(data, "portable")
    assert "zqteam" not in json.dumps(data)
    assert open_data["withheld_ids"] == []
    assert "zqteam" in json.dumps(open_data)


# --- budgets, capture hints, previews and supersede carry no withheld text -----------------


_PAGE_TOOLS = [
    pytest.param("search_thoughts", _SEARCH_ALL, id="search"),
    pytest.param("list_thoughts", {}, id="list"),
]


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize(("tool", "arguments"), _PAGE_TOOLS)
async def test_a_row_cut_by_the_budget_and_then_withheld_is_in_both_lists(
    vault, build, tool, arguments
) -> None:
    long_block = vault.capture(
        content="[Note] zqblock " + "payroll gate vendor " * 15,
        embedding=list(_VECTOR),
        portability="block",
    )
    data = await _call(build(vault, ["block"]), tool, {**arguments, "max_chars_per_result": 50})
    (row,) = data["results"]
    assert row["content"] == _marker("block")
    assert data["truncated_ids"] == [str(long_block.id)]
    assert data["withheld_ids"] == [str(long_block.id)]
    assert data["omitted_for_budget"] == 0


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize(("tool", "arguments"), _PAGE_TOOLS)
async def test_markers_never_carry_a_page_past_max_chars(vault, build, tool, arguments) -> None:
    # Bodies shorter than the marker: the budget fits all twelve, their markers would not.
    short = [
        vault.capture(content=f"[Note] b{n:02d}", embedding=list(_VECTOR), portability="block")
        for n in range(12)
    ]
    budget = (
        {**arguments, "max_chars": 200, "k": 20}
        if tool == "search_thoughts"
        else {
            **arguments,
            "max_chars": 200,
        }
    )
    unwithheld = await _call(build(vault), tool, budget)
    assert len(unwithheld["results"]) == 12
    assert unwithheld["omitted_for_budget"] == 0
    data = await _call(build(vault, ["block"]), tool, budget)
    shown = [row["id"] for row in data["results"]]
    assert sum(len(row["content"]) for row in data["results"]) <= 200
    assert all(row["content"] == _marker("block") for row in data["results"])
    assert 0 < len(shown) < 12
    assert data["omitted_for_budget"] == 12 - len(shown)
    ranked = [row["id"] for row in unwithheld["results"]]
    assert shown == ranked[: len(shown)]
    assert data["truncated_ids"] == ranked[len(shown) :]
    assert data["withheld_ids"] == shown
    assert {str(thought.id) for thought in short} == set(ranked)


@pytest.mark.parametrize("build", _BUILDERS)
async def test_similar_previews_never_show_a_withheld_body(vault, build) -> None:
    ids = _seed(vault)
    data = await _call(
        build(vault, ["sensitive"]),
        "capture_thought",
        {"content": "[Note] a fresh thought about gates and vendors"},
    )
    previews = {hint["id"]: hint["preview"] for hint in data["similar"]}
    assert set(previews) == set(ids.values())
    assert previews[ids["sensitive"]] is None
    assert previews[ids["block"]] is None
    assert _text(previews[ids["portable"]]) == _SEED["portable"]
    assert not _shows(data, "sensitive")


@pytest.mark.parametrize("build", _BUILDERS)
async def test_resolve_candidate_previews_never_show_a_withheld_body(vault, build) -> None:
    loop = vault.capture(
        content="[Action Item] zqloopsensitive rotate the hosting key",
        embedding=list(_VECTOR),
        portability="sensitive",
    )
    data = await _call(
        build(vault, ["sensitive"]),
        "capture_thought",
        {"content": "[Resolution] rotated the key last week"},
    )
    candidates = {row["id"]: row for row in data["resolve_candidates"]}
    assert str(loop.id) in candidates
    assert candidates[str(loop.id)]["prefix"] == "Action Item"
    assert candidates[str(loop.id)]["preview"] is None
    assert "zqloopsensitive" not in json.dumps(data)


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_duplicate_capture_of_a_withheld_thought_returns_no_body(vault, build) -> None:
    ids = _seed(vault)
    data = await _call(
        build(vault, ["sensitive"]), "capture_thought", {"content": _SEED["sensitive"]}
    )
    assert data["deduplicated"] is True
    assert data["id"] == ids["sensitive"]
    assert data["similar"] == []
    assert "content" not in data
    assert "preview" not in json.dumps(data)


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_delete_preview_never_shows_a_withheld_body(vault, build) -> None:
    ids = _seed(vault)
    server = build(vault, ["sensitive"])
    preview = await _call(server, "delete_thought", {"id": ids["sensitive"], "confirm": False})
    assert preview["deleted"] is False
    assert preview["body_preview"] is None
    assert (preview["prefix"], preview["portability"]) == ("Decision", "sensitive")
    assert preview["created_at"] is not None
    assert preview["message"].startswith("Dry run: thought not deleted.")
    assert not _shows(preview, "sensitive")
    shown = await _call(server, "delete_thought", {"id": ids["portable"], "confirm": False})
    assert _text(shown["body_preview"]) == _SEED["portable"]
    gone = await _call(server, "delete_thought", {"id": ids["sensitive"], "confirm": True})
    assert gone["deleted"] is True
    assert not _shows(gone, "sensitive")


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_supersede_response_never_carries_the_originals_text(vault, build) -> None:
    ids = _seed(vault)
    server = build(vault, ["block"])
    data = await _call(
        server, "supersede_thought", {"id": ids["block"], "content": "[Decision] payroll moved"}
    )
    assert data["superseded"] is True
    assert data["portability"] == "block"
    assert data["archived_path"] == "archive/decision"
    assert "archive/decision" in data["message"]
    assert not _shows(data, "block")
    # The same response for a tier that is not withheld names the archived file, whose name
    # starts with the body: the check above would see a leak if there were one.
    open_data = await _call(
        server, "supersede_thought", {"id": ids["portable"], "content": "[Decision] gate moved"}
    )
    assert _shows(open_data, "portable")
    assert open_data["archived_path"].startswith("archive/decision/")


# --- while withholding, no refusal or file error names a thought's file -------------------


_NAMED_BODIES = [
    pytest.param(
        "Decision", "[Decision] zqslug, with commas; colons: and (brackets)!", id="punctuation"
    ),
    pytest.param("Note", "  [Note]   leading and trailing spaces   ", id="spaces"),
    pytest.param("Lesson", "[Lesson] Café naïve façade über ÜNÏCÖDÉ", id="unicode"),
    pytest.param("Domain", "[Domain] 日本語のテキスト", id="no-latin-letters"),
    pytest.param(
        "Action Item", "[Action Item] a/b\\c 'quoted' \"double\" x.md.tmp", id="path-like"
    ),
]


@pytest.mark.parametrize(("prefix", "body"), _NAMED_BODIES)
def test_the_file_name_pattern_matches_every_name_storage_writes(prefix, body) -> None:
    """A storage-built name, and its temporary copy, match whole and are cut to the directory."""
    from engram.mcp.tools import _FILE_NAME, _without_file_names
    from engram.utils.file_naming import derive_relative_path, derive_slug

    relative = derive_relative_path(
        prefix=prefix,
        body=body,
        created_at=datetime(2026, 10, 29, 12, 0, 0, tzinfo=UTC),
        thought_id=UUID("06ae37de-a90a-7c18-8000-c9aa7c18a064"),
    )
    temporary = f"{relative.name}.k3j_9x.tmp"
    for name in (relative.name, temporary):
        assert _FILE_NAME.fullmatch(name), name
    directory = relative.parent.as_posix()
    for message in (
        f"no markdown file at {relative.as_posix()}; run reindex",
        f"Permission denied: '/vault/thoughts/{relative.as_posix()}'",
        f"rename /vault/thoughts/{directory}/{temporary} -> /vault/thoughts/{relative.as_posix()}",
    ):
        cut = _without_file_names(message)
        # The slug sits between the timestamp and the id tail in the name.
        assert f"-{derive_slug(body)}-" not in cut
        assert relative.name not in cut
        assert f"{directory}/" in cut
    assert _without_file_names(f"at {relative.as_posix()}; run") == f"at {directory}/; run"


def _file_of(storage: VaultStorage, thought_id: str) -> Path:
    thought = storage.get_by_id(UUID(thought_id))
    assert thought is not None
    return thought.file_path


def _by_id_and_directory(message: str, thought_id: str) -> None:
    """The message names the thought by id and its directory, and no part of its file name."""
    assert thought_id in message
    assert "decision/" in message
    assert ".md" not in message
    assert not any(word in message for word in _WORD.values())


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_supersede_refusal_for_a_missing_file_names_no_file_while_withholding(
    vault, build
) -> None:
    ids = _seed(vault)
    _file_of(vault, ids["block"]).unlink()
    arguments = {"id": ids["block"], "content": "[Decision] payroll moved"}
    data = await _call(build(vault, ["block"]), "supersede_thought", arguments)
    assert data["superseded"] is False
    _by_id_and_directory(data["message"], ids["block"])
    assert "no markdown file at decision/; run `engram reindex" in data["message"]
    unchanged = await _call(build(vault, []), "supersede_thought", arguments)
    assert _WORD["block"] in unchanged["message"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_supersede_refusal_for_an_archived_copy_names_no_file_while_withholding(
    vault, build
) -> None:
    ids = _seed(vault)
    original = _file_of(vault, ids["block"])
    copy = vault.archive_dir / original.relative_to(vault.thoughts_dir)
    copy.parent.mkdir(parents=True)
    shutil.copyfile(original, copy)
    arguments = {"id": ids["block"], "content": "[Decision] payroll moved"}
    data = await _call(build(vault, ["block"]), "supersede_thought", arguments)
    assert data["superseded"] is False
    _by_id_and_directory(data["message"], ids["block"])
    unchanged = await _call(build(vault, []), "supersede_thought", arguments)
    assert unchanged["message"].startswith("both the live file and an archived copy exist")
    assert _WORD["block"] in unchanged["message"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_link_refusal_for_a_missing_file_names_no_file_while_withholding(
    vault, build
) -> None:
    ids = _seed(vault)
    _file_of(vault, ids["block"]).unlink()
    arguments = {"from_id": ids["block"], "to_id": ids["portable"]}
    data = await _call(build(vault, ["block"]), "link_thoughts", arguments)
    assert data["changed"] is False
    _by_id_and_directory(data["message"], ids["block"])
    assert "no markdown file at decision/; run `engram reindex" in data["message"]
    unchanged = await _call(build(vault, []), "link_thoughts", arguments)
    assert _WORD["block"] in unchanged["message"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_link_refusal_without_a_file_name_reads_as_it_does_by_default(vault, build) -> None:
    ids = _seed(vault)
    arguments = {"from_id": ids["portable"], "to_id": "00000000-0000-0000-0000-000000000000"}
    withholding = await _call(build(vault, ["block"]), "link_thoughts", arguments)
    default = await _call(build(vault, []), "link_thoughts", arguments)
    assert withholding["changed"] is False
    assert withholding["message"] == default["message"]
    assert not withholding["message"].startswith("thought ")


def _archive_after(monkeypatch: pytest.MonkeyPatch, spoil: Any) -> None:
    """Run ``spoil(original)`` just before supersede archives the original, then archive it."""
    from engram.storage import facade
    from engram.storage.archive import archive_thought_file as real

    def spoiled(*, thoughts_dir: Path, rel_path: str, **kwargs: Any) -> Any:
        spoil(thoughts_dir / rel_path)
        return real(thoughts_dir=thoughts_dir, rel_path=rel_path, **kwargs)

    monkeypatch.setattr(facade, "archive_thought_file", spoiled)


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize(
    ("spoil", "says"),
    [
        pytest.param(lambda original: original.unlink(), "disappeared", id="file-vanished"),
        pytest.param(
            lambda original: original.write_text("no fence\n", encoding="utf-8"),
            "could not be archived",
            id="no-frontmatter",
        ),
    ],
)
async def test_an_incomplete_supersede_names_no_file_while_withholding(
    vault, build, spoil, says, monkeypatch
) -> None:
    ids = _seed(vault)
    _archive_after(monkeypatch, spoil)
    data = await _call(
        build(vault, ["block"]),
        "supersede_thought",
        {"id": ids["block"], "content": "[Decision] payroll moved"},
    )
    assert data["superseded"] is False
    assert data["new_id"] is not None
    assert says in data["message"]
    _by_id_and_directory(data["message"], ids["block"])
    unchanged = await _call(
        build(vault, []),
        "supersede_thought",
        {"id": ids["portable"], "content": "[Decision] gate moved"},
    )
    assert says in unchanged["message"]
    assert _WORD["portable"] in unchanged["message"]


def _refuse_file_writes(monkeypatch: pytest.MonkeyPatch, target: str, files: set[Path]) -> None:
    """Make ``target`` raise ``PermissionError`` naming the file, as the OS would."""
    from engram.storage import facade

    def denied(path: Path) -> PermissionError:
        return PermissionError(13, "Permission denied", str(path))

    if target == "unlink":
        real_unlink = Path.unlink

        def unlink(self: Path, missing_ok: bool = False) -> None:
            if self in files:
                raise denied(self)
            real_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", unlink)
    elif target == "archive":

        def archive(*, thoughts_dir: Path, rel_path: str, **_: Any) -> Any:
            raise denied(thoughts_dir / rel_path)

        monkeypatch.setattr(facade, "archive_thought_file", archive)
    else:

        def write(thought: Any, **_: Any) -> Any:
            raise denied(thought.file_path)

        monkeypatch.setattr(facade, "write_thought", write)


_FILE_ERRORS = [
    pytest.param("unlink", "delete_thought", {"confirm": True}, id="delete"),
    pytest.param("archive", "supersede_thought", {"content": "[Decision] moved"}, id="supersede"),
    pytest.param("write", "link_thoughts", {"to_id": "portable"}, id="link"),
]


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize(("target", "tool", "arguments"), _FILE_ERRORS)
async def test_a_file_error_still_fails_and_names_no_file_while_withholding(
    vault, build, target, tool, arguments, monkeypatch
) -> None:
    ids = _seed(vault)
    _refuse_file_writes(monkeypatch, target, {_file_of(vault, tier_id) for tier_id in ids.values()})
    id_key = "from_id" if tool == "link_thoughts" else "id"
    resolved = {key: ids.get(value, value) for key, value in arguments.items()}
    with pytest.raises(ToolError) as withheld:
        await _call(build(vault, ["block"]), tool, {**resolved, id_key: ids["block"]})
    assert "Permission denied" in str(withheld.value)
    _by_id_and_directory(str(withheld.value), ids["block"])
    with pytest.raises(ToolError) as unchanged:
        await _call(build(vault, []), tool, {**resolved, id_key: ids["block"]})
    assert _WORD["block"] in str(unchanged.value)
    assert str(withheld.value) != str(unchanged.value)


# --- tiers stack, and withholding every tier still names every thought ----------------------


@pytest.mark.parametrize(
    ("listed", "withheld"),
    [
        pytest.param([], set(), id="empty"),
        pytest.param(["block"], {"block"}, id="block"),
        pytest.param(["sensitive"], {"sensitive", "block"}, id="sensitive"),
        pytest.param(["portable"], {"portable", "sensitive", "block"}, id="portable"),
        pytest.param(["block", "sensitive", "block"], {"sensitive", "block"}, id="duplicates"),
    ],
)
def test_a_listed_tier_withholds_itself_and_every_stricter_tier(listed, withheld) -> None:
    assert withheld_tiers(listed) == withheld
    assert {tier for tier in _TIERS if is_withheld(tier, listed)} == withheld


def test_an_unknown_tier_passed_directly_is_refused() -> None:
    with pytest.raises(ValueError, match="secret"):
        withheld_tiers(["secret"])


@pytest.mark.parametrize("build", _BUILDERS)
async def test_listing_sensitive_withholds_block_bodies_too(vault, build) -> None:
    ids = _seed(vault)
    data = await _call(build(vault, ["sensitive"]), "search_thoughts", _SEARCH_ALL)
    rows = _by_id(data["results"])
    assert rows[ids["block"]]["content"] == _marker("block")
    assert rows[ids["sensitive"]]["content"] == _marker("sensitive")
    assert _text(rows[ids["portable"]]["content"]) == _SEED["portable"]
    assert set(data["withheld_ids"]) == {ids["block"], ids["sensitive"]}
    assert not _shows(data, "block")
    assert not _shows(data, "sensitive")


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [("search_thoughts", _SEARCH_ALL), ("list_thoughts", {}), ("fetch", {"id": "block"})],
)
async def test_an_empty_list_withholds_nothing(vault, build, tool, arguments) -> None:
    ids = _seed(vault)
    resolved = {key: ids.get(value, value) for key, value in arguments.items()}
    data = await _call(build(vault, []), tool, resolved)
    assert data["withheld_ids"] == []
    rows = [data["thought"]] if tool == "fetch" else data["results"]
    assert all(row["content"] != _marker(row["portability"]) for row in rows)
    assert _shows(data, "block")


#: Listing ``portable`` withholds every tier, since tiers stack.
_EVERY_TIER: list[Portability] = ["portable"]
_METADATA = ("id", "prefix", "portability", "source", "created_at", "updated_at", "tags", "vault")


@pytest.mark.parametrize("build", _BUILDERS)
async def test_listing_portable_withholds_every_tier_and_keeps_ids_and_metadata(
    vault, build
) -> None:
    ids = _seed(vault)
    server = build(vault, _EVERY_TIER)
    search = await _call(server, "search_thoughts", _SEARCH_ALL)
    listed = await _call(server, "list_thoughts", {})
    for page in (search, listed):
        assert {row["id"] for row in page["results"]} == set(ids.values())
        assert page["withheld_ids"] == [row["id"] for row in page["results"]]
        for row in page["results"]:
            assert all(row[field] not in (None, "") for field in _METADATA if field != "tags")
            assert row["content"] == _marker(row["portability"])
    assert search["total_found"] == 3
    assert listed["total_count"] == 3
    for tier, thought_id in ids.items():
        fetched = await _call(server, "fetch", {"id": thought_id})
        assert fetched["thought"]["content"] == _marker(tier)
        assert fetched["thought"]["portability"] == tier
        preview = await _call(server, "delete_thought", {"id": thought_id, "confirm": False})
        assert (preview["prefix"], preview["portability"]) == ("Decision", tier)
        assert preview["body_preview"] is None
    stats = await _call(server, "thought_stats", {})
    assert stats["by_portability"] == {"portable": 1, "sensitive": 1, "block": 1}
    brief = await _call(server, "get_context", {"include_sensitive": True})
    assert ContextOutput.model_validate(brief).included_ids == []
    everything = json.dumps([search, listed, brief])
    assert not any(_WORD[tier] in everything for tier in _TIERS)


# --- a config that withholds nothing changes nothing ---------------------------------------


def _rows(field: str, keys: tuple[str, ...]) -> set[str]:
    return {field, *(f"{field}[].{key}" for key in keys)}


#: The key paths every tool answered with before ``mcp.withhold_bodies_for`` existed, taken
#: from that tree over this file's seeded vault, plus the provenance and entity fields added
#: since. A list's items are under ``<field>[]``.
_THOUGHT_KEYS = (
    "captured_by",
    "content",
    "created_at",
    "entities",
    "file_path",
    "fingerprint",
    "freshness",
    "id",
    "legacy_id",
    "portability",
    "prefix",
    "recheck_after",
    "recheck_when",
    "schema_version",
    "source",
    "sources",
    "status",
    "tags",
    "updated_at",
    "vault",
)
_SEARCH_SHAPE = {
    "omitted_for_budget",
    "search_mode",
    "total_found",
    "truncated_ids",
    *_rows("results", (*_THOUGHT_KEYS, "matched_by", "score", "similarity")),
}
_LIST_SHAPE = {
    "omitted_for_budget",
    "total_count",
    "truncated_ids",
    *_rows("results", _THOUGHT_KEYS),
}
_DELETE_SHAPE = {"body_preview", "created_at", "deleted", "id", "message", "portability", "prefix"}
_SHAPES: dict[str, set[str]] = {
    "capture": {
        "deduplicated",
        "file_path",
        "fingerprint",
        "id",
        "index_state",
        "portability",
        "portability_tightened",
        "prefix",
        "resolve_candidates",
        "source",
        *_rows("similar", ("id", "prefix", "preview", "similarity")),
    },
    "search": _SEARCH_SHAPE,
    "search-budget": _SEARCH_SHAPE,
    "search-everywhere": _SEARCH_SHAPE | {"degraded_vaults", "mode_used"},
    "list": _LIST_SHAPE,
    "list-budget": _LIST_SHAPE,
    "stats": {
        "by_entity",
        "by_portability",
        "by_portability.block",
        "by_portability.portable",
        "by_portability.sensitive",
        "by_prefix",
        "by_prefix.Decision",
        "by_source",
        "by_source.engram-user",
        "by_vault",
        "by_vault.primary",
        "index_size_bytes",
        "newest",
        "oldest",
        "total_count",
        "vault_paths",
    },
    "fetch": {"backlinks", "links", "thought", *(f"thought.{key}" for key in _THOUGHT_KEYS)},
    "delete-preview": _DELETE_SHAPE,
    "delete": _DELETE_SHAPE,
    "supersede": {
        "archived_path",
        "file_path",
        "id",
        "message",
        "new_id",
        "portability",
        "superseded",
    },
    "link": {"changed", "from_id", "link_type", "message", "to_id"},
    "get_context": {"included_ids", "omitted", "text", *_rows("sections", ("ids", "title"))},
}
#: The one key withholding adds to a default answer, and the answers it is added to.
_ADDED_BY_WITHHOLDING = {
    "search",
    "search-budget",
    "search-everywhere",
    "list",
    "list-budget",
    "fetch",
}
#: What the multi-vault ``capture_thought`` adds to the single-vault answer.
_MULTI_CAPTURE_KEYS = {"routing_reason", "vault_name"}


def _key_paths(value: Any, prefix: str = "") -> set[str]:
    """Every key path in ``value``, a list's items under ``<prefix>[]``."""
    paths: set[str] = set()
    if isinstance(value, dict):
        for key, inner in value.items():
            path = f"{prefix}.{key}" if prefix else key
            paths |= {path, *_key_paths(inner, path)}
    elif isinstance(value, list):
        for item in value:
            paths |= _key_paths(item, f"{prefix}[]")
    return paths


def _expected_shape(case: str, build: Any) -> set[str]:
    shape = set(_SHAPES[case])
    if case in _ADDED_BY_WITHHOLDING:
        shape.add("withheld_ids")
    if case == "capture" and build is _multi:
        shape |= _MULTI_CAPTURE_KEYS
    return shape


_BUDGET = {"max_chars": 200, "max_chars_per_result": 50}

#: One call per tool, and the seeded words a default server must show in its answer.
_DEFAULT_CASES = [
    pytest.param(
        "capture",
        "capture_thought",
        {"content": "[Note] a fresh gate note"},
        ["zqportable"],
        id="capture",
    ),
    pytest.param("search", "search_thoughts", _SEARCH_ALL, list(_WORD.values()), id="search"),
    pytest.param(
        "search-budget", "search_thoughts", {**_SEARCH_ALL, **_BUDGET}, [], id="search-budget"
    ),
    pytest.param("list", "list_thoughts", {}, list(_WORD.values()), id="list"),
    pytest.param("list-budget", "list_thoughts", _BUDGET, [], id="list-budget"),
    pytest.param("stats", "thought_stats", {}, [], id="stats"),
    pytest.param("fetch", "fetch", {"id": "block"}, ["zqblock"], id="fetch"),
    pytest.param(
        "delete-preview",
        "delete_thought",
        {"id": "block", "confirm": False},
        ["zqblock"],
        id="delete-preview",
    ),
    pytest.param("delete", "delete_thought", {"id": "block", "confirm": True}, [], id="delete"),
    pytest.param(
        "supersede",
        "supersede_thought",
        {"id": "block", "content": "[Decision] moved"},
        ["zqblock"],
        id="supersede",
    ),
    pytest.param("link", "link_thoughts", {"from_id": "portable", "to_id": "block"}, [], id="link"),
    pytest.param(
        "get_context", "get_context", {"include_sensitive": True}, ["zqportable"], id="get_context"
    ),
]
_MULTI_ONLY_CASES = [
    pytest.param(
        "search-everywhere",
        "search_thoughts",
        {**_SEARCH_ALL, "filter": {"vault": "*"}},
        ["zqportable"],
        id="search-everywhere",
    ),
]


async def _empty_list_run(
    tmp_path: Path, build: Any, tool: str, arguments: dict[str, Any]
) -> dict[str, Any]:
    """Run one call on a server whose ``mcp`` config lists no tier."""
    storage = _open(tmp_path / "vault")
    try:
        labels: dict[str, str] = {
            str(tier): thought_id for tier, thought_id in _seed(storage).items()
        }
        resolved = {
            key: labels.get(value, value) if isinstance(value, str) else value
            for key, value in arguments.items()
        }
        return await _call(build(storage), tool, resolved)
    finally:
        storage.close()


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize(("case", "tool", "arguments", "shown"), _DEFAULT_CASES)
async def test_an_empty_list_leaves_every_tool_output_unchanged(
    tmp_path: Path, build, case, tool, arguments, shown
) -> None:
    data = await _empty_list_run(tmp_path, build, tool, arguments)
    assert all(word in json.dumps(data) for word in shown)
    assert _key_paths(data) == _expected_shape(case, build)
    if "withheld_ids" in data:
        assert data["withheld_ids"] == []


@pytest.mark.parametrize(("case", "tool", "arguments", "shown"), _MULTI_ONLY_CASES)
async def test_an_empty_list_leaves_the_multivault_only_outputs_unchanged(
    tmp_path: Path, case, tool, arguments, shown
) -> None:
    data = await _empty_list_run(tmp_path, _multi, tool, arguments)
    assert all(word in json.dumps(data) for word in shown)
    assert _key_paths(data) == _expected_shape(case, _multi)
    if "withheld_ids" in data:
        assert data["withheld_ids"] == []


# --- engram serve hands the mcp block to both builders -------------------------------------


@pytest.mark.usefixtures("user_config_home")
async def test_serve_hands_the_mcp_block_to_the_single_vault_server(tmp_path: Path) -> None:
    from engram.cli.serve import _init_serve_runtime
    from engram.config.loader import load_config

    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    config_file = vault_dir / "engram.config.yaml"
    config_file.write_text("vault_name: primary\n", encoding="utf-8")
    loaded = load_config(explicit_vault_config=config_file)
    config = loaded.model_copy(update={"mcp": McpConfig(withhold_bodies_for=["block"])})
    runtime = await _init_serve_runtime(
        config=config, force=False, skip_probes=True, install_signal_handlers=False
    )
    try:
        blocked = runtime.storage.capture(content=_SEED["block"], portability="block")
        data = await _call(runtime.fastmcp_server, "list_thoughts", {})
    finally:
        runtime.teardown()
    assert data["withheld_ids"] == [str(blocked.id)]
    assert not _shows(data, "block")


async def test_serve_hands_the_mcp_block_to_the_multivault_server(vault) -> None:
    from engram.cli.serve import _build_multivault_server_for

    ids = _seed(vault)
    root = vault.thoughts_dir.parent
    config = EffectiveConfig(
        default_user="withhold-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        mcp=McpConfig(withhold_bodies_for=["block"]),
    )
    server = _build_multivault_server_for(
        config=config, primary_storage=vault, embedder=_Embedder(), primary_coordinator=None
    )
    async with Client(server) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert "fetch" in names
    assert "summarize_thought" not in names
    data = await _call(server, "fetch", {"id": ids["block"]})
    assert data["withheld_ids"] == [ids["block"]]
    assert not _shows(data, "block")
