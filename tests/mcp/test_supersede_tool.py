"""``supersede_thought``: an assistant replaces a thought whose fact changed.

The original moves to ``<vault>/archive/``; the new thought records what it supersedes.
The tool lives in both server builders and acts on the primary vault. Tests drive it
through ``fastmcp.Client`` as a real client would.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Generator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastmcp import Client
from pydantic import ValidationError

from engram.config.models import (
    AggregatorConfig,
    CaptureConfig,
    EffectiveConfig,
    SyncConfig,
)
from engram.errors import EmbeddingError, ThoughtNotFoundError, VaultError
from engram.mcp.deps import HandlerDeps
from engram.mcp.server import build_multivault_server, build_server
from engram.mcp.tools import supersede_thought_handler
from engram.models.mcp import SupersedeInput, SupersedeOutput
from engram.multivault.registry import VaultRegistry
from engram.storage.facade import VaultStorage

_DIM = 8
_OLD_TEXT = "[Decision] use a 5 s timeout for the quokkaweb client"
_NEW_TEXT = "use a 10 s timeout for the quokkaweb client"


class _StubEmbedder:
    """Deterministic embedder; ``fail`` makes every call raise ``EmbeddingError``."""

    dimension: int = _DIM
    model_name: str = "stub-model"

    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail

    def embed(self, text: str) -> list[float]:
        if self._fail:
            raise EmbeddingError("stub failure")
        vector = [0.0] * _DIM
        vector[sum(text.encode()) % _DIM] = 1.0
        return vector

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


def _storage(root: Path, name: str = "primary") -> VaultStorage:
    return VaultStorage(
        thoughts_dir=root / name / "thoughts",
        index_db_path=root / name / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        vault_name=name,
    )


@pytest.fixture
def vault(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    storage = _storage(tmp_path)
    yield storage
    storage.close()


def _effective_config(root: Path) -> EffectiveConfig:
    return EffectiveConfig(
        default_user="supersede-tester",
        vault_path=root,
        thoughts_dir=root / "thoughts",
        index_dir=root / ".indexes",
        embedding_model="stub-model",
        vault_name="primary",
        sync=SyncConfig(),
        aggregator=AggregatorConfig(),
        capture=CaptureConfig(),
    )


def _single_vault_server(storage: VaultStorage, embedder: _StubEmbedder | None = None) -> Any:
    return build_server(storage, embedder or _StubEmbedder(), default_user="supersede-tester")


def _multivault_server(
    storage: VaultStorage,
    embedder: _StubEmbedder | None = None,
    *,
    others: dict[str, VaultStorage] | None = None,
) -> Any:
    registry = VaultRegistry()
    registry.mount(name="primary", storage=storage, role="primary")
    for name, other in (others or {}).items():
        registry.mount(name=name, storage=other, role="read-only")
    config = _effective_config(storage.thoughts_dir.parent)
    embedder = embedder or _StubEmbedder()
    deps = HandlerDeps(
        registry=registry,
        embedder=embedder,
        config=config,
    )
    return build_multivault_server(registry, embedder, deps, default_user="supersede-tester")


_BUILDERS = [_single_vault_server, _multivault_server]


async def _call_supersede(
    server: Any, thought_id: UUID | str, content: str, **metadata: Any
) -> dict[str, Any]:
    arguments: dict[str, Any] = {"id": str(thought_id), "content": content}
    if metadata:
        arguments["metadata"] = metadata
    async with Client(server) as client:
        result = await client.call_tool("supersede_thought", arguments)
    return dict(result.data)


def _capture(storage: VaultStorage, content: str = _OLD_TEXT, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {"content": content, "embedding": _StubEmbedder().embed(content)}
    kwargs.update(overrides)
    return storage.capture(**kwargs)


def _markdown_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.md"))


def _stored(storage: VaultStorage, thought_id: UUID | str) -> Any:
    thought = storage.get_by_id(thought_id)
    assert thought is not None
    return thought


# === the tool is advertised ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_tool_is_listed_and_says_the_original_is_archived(vault, build):
    async with Client(build(vault)) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}

    tool = tools["supersede_thought"]
    description = " ".join((tool.description or "").split())
    assert "archived, not deleted" in description
    assert "archive/" in description
    assert "git history" in description
    assert "primary vault" in description
    assert set(tool.inputSchema["properties"]) == {"id", "content", "metadata"}
    assert set(tool.inputSchema["required"]) == {"id", "content"}


# === the happy path ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_replaces_the_original_and_reports_both_ids(vault, build):
    old = _capture(vault)

    out = await _call_supersede(build(vault), old.id, _NEW_TEXT)

    assert out["superseded"] is True
    assert out["id"] == str(old.id)
    new = _stored(vault, out["new_id"])
    assert new.content.strip() == _NEW_TEXT
    assert out["file_path"] == str(new.file_path.relative_to(vault.thoughts_dir))
    assert out["archived_path"].startswith("archive/")
    assert (vault.thoughts_dir.parent / out["archived_path"]).is_file()
    assert out["portability"] == new.portability
    assert str(old.id) in out["message"]
    assert vault.get_by_id(old.id) is None
    assert not old.file_path.exists()


@pytest.mark.parametrize("build", _BUILDERS)
async def test_replacement_is_searchable_and_original_is_not(vault, build):
    old = _capture(vault)
    server = build(vault)

    out = await _call_supersede(server, old.id, _NEW_TEXT)

    found, _ = vault.search(query_embedding=_StubEmbedder().embed(_NEW_TEXT), k=5, mode="semantic")
    assert [thought.id for thought in found] == [UUID(out["new_id"])]


# === prefix ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_unmarked_content_inherits_the_old_prefix(vault, build):
    old = _capture(vault, "[Lesson] retries need a budget")

    out = await _call_supersede(build(vault), old.id, "retries need a budget and a ceiling")

    assert _stored(vault, out["new_id"]).prefix == "Lesson"


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_marker_in_the_content_wins_over_the_old_prefix(vault, build):
    old = _capture(vault)

    out = await _call_supersede(build(vault), old.id, "[Lesson] ten seconds is the new limit")

    assert _stored(vault, out["new_id"]).prefix == "Lesson"


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_marker_equal_to_the_default_prefix_is_still_a_marker(vault, build):
    old = _capture(vault)

    out = await _call_supersede(build(vault), old.id, "[Note] ten seconds is the new limit")

    assert _stored(vault, out["new_id"]).prefix == "Note"


@pytest.mark.parametrize("build", _BUILDERS)
async def test_metadata_prefix_wins_over_marker_and_old_prefix(vault, build):
    old = _capture(vault)

    out = await _call_supersede(
        build(vault), old.id, "[Lesson] ten seconds is the new limit", prefix="Pattern"
    )

    assert _stored(vault, out["new_id"]).prefix == "Pattern"


# === portability never loosens ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_replacing_a_sensitive_thought_with_a_portable_request_stays_sensitive(vault, build):
    old = _capture(vault, portability="sensitive")

    out = await _call_supersede(build(vault), old.id, _NEW_TEXT, portability="portable")

    assert out["portability"] == "sensitive"
    assert _stored(vault, out["new_id"]).portability == "sensitive"


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_stricter_request_tightens_the_replacement(vault, build):
    old = _capture(vault)

    out = await _call_supersede(build(vault), old.id, _NEW_TEXT, portability="block")

    assert out["portability"] == "block"
    assert _stored(vault, out["new_id"]).portability == "block"


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize(
    "content", [_NEW_TEXT, "[Lesson] ten seconds is the new limit", "[Note] ten seconds"]
)
async def test_a_sensitive_original_stays_sensitive_when_the_request_names_no_tier(
    vault, build, content
):
    old = _capture(vault, portability="sensitive")

    out = await _call_supersede(build(vault), old.id, content)

    assert out["portability"] == "sensitive"
    assert _stored(vault, out["new_id"]).portability == "sensitive"


@pytest.mark.parametrize("build", _BUILDERS)
async def test_the_default_tier_of_the_prefix_can_tighten_the_replacement(vault, build):
    old = _capture(vault)

    out = await _call_supersede(build(vault), old.id, "[Domain] the quokkaweb gateway is public")

    assert out["portability"] == "sensitive"


async def test_a_stricter_tier_in_the_old_file_than_in_the_index_is_kept(vault):
    old = _capture(vault)
    old.file_path.write_text(
        old.file_path.read_text(encoding="utf-8").replace(
            "portability: portable", "portability: block"
        ),
        encoding="utf-8",
    )

    out = await supersede_thought_handler(
        vault,
        _StubEmbedder(),
        payload=SupersedeInput(id=old.id, content=_NEW_TEXT),
    )

    assert out.new_id is not None
    assert out.portability == "block"
    assert _stored(vault, out.new_id).portability == "block"


# === tags and source ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_tags_default_to_the_old_tags(vault, build):
    old = _capture(vault, tags=["gateway", "timeouts"])

    out = await _call_supersede(build(vault), old.id, _NEW_TEXT)

    assert _stored(vault, out["new_id"]).tags == ["gateway", "timeouts"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_metadata_tags_replace_the_old_tags(vault, build):
    old = _capture(vault, tags=["gateway", "timeouts"])

    out = await _call_supersede(build(vault), old.id, _NEW_TEXT, tags=["verified"])

    assert _stored(vault, out["new_id"]).tags == ["verified"]


@pytest.mark.parametrize("build", _BUILDERS)
async def test_source_defaults_to_the_server_user_and_can_be_set(vault, build):
    first = _capture(vault)
    second = _capture(vault, "[Decision] retry three times")
    server = build(vault)

    defaulted = await _call_supersede(server, first.id, _NEW_TEXT)
    explicit = await _call_supersede(server, second.id, "retry five times", source="reviewer")

    assert _stored(vault, defaulted["new_id"]).source == "supersede-tester"
    assert _stored(vault, explicit["new_id"]).source == "reviewer"


# === no deduplication ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_replacement_text_equal_to_another_thought_is_still_written(vault, build):
    old = _capture(vault)
    twin = _capture(vault, "[Decision] " + _NEW_TEXT)

    out = await _call_supersede(build(vault), old.id, "[Decision] " + _NEW_TEXT)

    assert out["superseded"] is True
    assert out["new_id"] != str(twin.id)
    assert _stored(vault, out["new_id"]).fingerprint == twin.fingerprint
    assert len(_markdown_files(vault.thoughts_dir)) == 2


# === embedding failure ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_an_embedder_failure_leaves_the_replacement_pending(vault, build):
    old = _capture(vault)

    out = await _call_supersede(build(vault, _StubEmbedder(fail=True)), old.id, _NEW_TEXT)

    assert out["superseded"] is True
    status = vault.conn.execute(
        "SELECT embedding_status FROM thoughts WHERE id = ?", (out["new_id"],)
    ).fetchone()[0]
    assert status == "pending"
    assert vault.get_by_id(old.id) is None


# === refusals come back as domain messages ===


@pytest.mark.parametrize("build", _BUILDERS)
async def test_unknown_id_reports_not_found_and_changes_nothing(vault, build):
    kept = _capture(vault)
    missing = uuid4()

    out = await _call_supersede(build(vault), missing, _NEW_TEXT)

    assert out["superseded"] is False
    assert out["id"] == str(missing)
    assert out["new_id"] is None
    assert out["archived_path"] is None
    assert out["message"].startswith("Not found")
    assert "no replacement was written" in out["message"]
    assert _markdown_files(vault.thoughts_dir) == [kept.file_path]
    assert not (vault.thoughts_dir.parent / "archive").exists()


@pytest.mark.parametrize("build", _BUILDERS)
async def test_an_already_archived_thought_reports_not_found(vault, build):
    old = _capture(vault)
    server = build(vault)
    first = await _call_supersede(server, old.id, _NEW_TEXT)
    files_before = _markdown_files(vault.thoughts_dir)

    again = await _call_supersede(server, old.id, "a third word on the timeout")

    assert first["superseded"] is True
    assert again["superseded"] is False
    assert again["message"].startswith("Not found")
    assert "no replacement was written" in again["message"]
    assert _markdown_files(vault.thoughts_dir) == files_before


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_read_only_primary_reports_the_refusal_instead_of_raising(vault, build):
    old = _capture(vault)
    server = build(vault)
    vault.set_read_only_role(read_only=True)

    out = await _call_supersede(server, old.id, _NEW_TEXT)

    assert out["superseded"] is False
    assert "read-only" in out["message"]
    assert "no replacement was written" in out["message"]
    assert old.file_path.is_file()
    assert vault.get_by_id(old.id) is not None


@pytest.mark.parametrize("build", _BUILDERS)
async def test_an_archive_copy_already_present_is_reported_not_raised(vault, build):
    old = _capture(vault)
    clash = vault.thoughts_dir.parent / "archive" / old.file_path.relative_to(vault.thoughts_dir)
    clash.parent.mkdir(parents=True)
    clash.write_text("an earlier archived copy\n", encoding="utf-8")

    out = await _call_supersede(build(vault), old.id, _NEW_TEXT)

    assert out["superseded"] is False
    assert out["id"] == str(old.id)
    assert out["new_id"] is None
    assert "archived copy" in out["message"]
    assert "no replacement was written" in out["message"]
    assert _markdown_files(vault.thoughts_dir) == [old.file_path]
    assert vault.get_by_id(old.id) is not None


@pytest.mark.parametrize("build", _BUILDERS)
async def test_a_replacement_that_could_not_be_indexed_is_reported_and_rolled_back(
    vault, build, monkeypatch: pytest.MonkeyPatch
):
    old = _capture(vault)
    server = build(vault)

    def _fail(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr("engram.storage.facade._q_insert_thought", _fail)
    out = await _call_supersede(server, old.id, _NEW_TEXT)

    assert out["superseded"] is False
    assert "index insert failed" in out["message"]
    assert "no replacement was written" in out["message"]
    assert _markdown_files(vault.thoughts_dir) == [old.file_path]
    assert not (vault.thoughts_dir.parent / "archive").exists()
    assert vault.get_by_id(old.id) is not None


@pytest.mark.parametrize("build", _BUILDERS)
async def test_an_original_without_frontmatter_is_refused_before_anything_is_written(vault, build):
    old = _capture(vault)
    old.file_path.write_text("a hand-written file with no frontmatter\n", encoding="utf-8")

    out = await _call_supersede(build(vault), old.id, _NEW_TEXT)

    assert out["superseded"] is False
    assert out["new_id"] is None
    assert "no readable frontmatter" in out["message"]
    assert "no replacement was written" in out["message"]
    assert _markdown_files(vault.thoughts_dir) == [old.file_path]
    assert not (vault.thoughts_dir.parent / "archive").exists()
    assert vault.get_by_id(old.id) is not None


@pytest.mark.parametrize("build", _BUILDERS)
@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (VaultError("archive helper refused"), "could not be archived"),
        (ThoughtNotFoundError("no file to archive"), "disappeared"),
    ],
)
async def test_an_original_lost_after_the_replacement_was_written_says_so_and_names_it(
    vault, build, monkeypatch: pytest.MonkeyPatch, raised, expected
):
    old = _capture(vault)
    server = build(vault)

    def _refuse(**_kwargs: object) -> None:
        raise raised

    monkeypatch.setattr("engram.storage.facade.archive_thought_file", _refuse)
    out = await _call_supersede(server, old.id, _NEW_TEXT)

    (replacement_id,) = [
        row[0]
        for row in vault.conn.execute("SELECT id FROM thoughts WHERE id != ?", (str(old.id),))
    ]
    assert out["superseded"] is False
    assert out["new_id"] == replacement_id
    assert replacement_id in out["message"]
    assert expected in out["message"]
    assert not out["message"].startswith("Not found")
    assert "no replacement was written" not in out["message"]
    assert len(_markdown_files(vault.thoughts_dir)) == 2


@pytest.mark.parametrize("build", _BUILDERS)
async def test_content_over_the_size_limit_is_reported_and_changes_nothing(vault, build):
    old = _capture(vault)

    out = await _call_supersede(build(vault), old.id, "x" * (1024 * 1024 + 1))

    assert out["superseded"] is False
    assert "too large" in out["message"]
    assert "no replacement was written" in out["message"]
    assert _markdown_files(vault.thoughts_dir) == [old.file_path]


async def test_an_id_held_only_by_another_mounted_vault_is_not_in_the_primary(
    vault, tmp_path: Path
):
    other = _storage(tmp_path, "friend")
    try:
        foreign = _capture(other, "[Lesson] the friend vault holds this")
        server = _multivault_server(vault, others={"friend": other})

        out = await _call_supersede(server, foreign.id, _NEW_TEXT)

        assert out["superseded"] is False
        assert "primary vault" in out["message"]
        assert "friend" in out["message"]
        assert "no replacement was written" in out["message"]
        assert foreign.file_path.is_file()
        assert other.get_by_id(foreign.id) is not None
        assert _markdown_files(vault.thoughts_dir) == []
    finally:
        other.close()


async def test_a_malformed_id_is_a_tool_error(vault):
    async with Client(_single_vault_server(vault)) as client:
        result = await client.call_tool(
            "supersede_thought",
            {"id": "not-a-uuid", "content": _NEW_TEXT},
            raise_on_error=False,
        )
    assert result.is_error


@pytest.mark.parametrize("build", _BUILDERS)
async def test_empty_content_is_refused_before_anything_changes(vault, build):
    old = _capture(vault)

    async with Client(build(vault)) as client:
        result = await client.call_tool(
            "supersede_thought", {"id": str(old.id), "content": ""}, raise_on_error=False
        )

    assert result.is_error
    assert old.file_path.is_file()
    assert vault.get_by_id(old.id) is not None


# === wire models ===


def test_input_forbids_unknown_fields_and_empty_content():
    with pytest.raises(ValidationError):
        SupersedeInput.model_validate({"id": str(uuid4()), "content": "x", "confirm": True})
    with pytest.raises(ValidationError):
        SupersedeInput(id=uuid4(), content="")


def test_output_ignores_unknown_fields():
    out = SupersedeOutput.model_validate(
        {"superseded": False, "id": str(uuid4()), "message": "Not found", "future_field": 1}
    )
    assert out.new_id is None
    assert out.file_path is None
    assert out.archived_path is None
    assert out.portability is None


def test_handler_can_be_driven_without_a_server(vault):
    old = _capture(vault)

    out = asyncio.run(
        supersede_thought_handler(
            vault, _StubEmbedder(), payload=SupersedeInput(id=old.id, content=_NEW_TEXT)
        )
    )

    assert out.superseded is True
    assert out.id == old.id
    assert out.new_id is not None
