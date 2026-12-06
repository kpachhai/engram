"""Tests for the memory-file store and its command dispatch."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from engram.memfiles import (
    ROOT,
    SOURCE,
    TAG,
    CommandResult,
    MemoryFileError,
    MemoryFileStore,
    aexecute,
    execute,
    normalise_path,
)
from engram.models.frontmatter import ThoughtLink
from engram.storage.facade import CAPTURE_LIMIT_BYTES, VaultStorage
from engram.storage.reindex import ReindexMode, reindex_vault

_DIM = 384


class _StubEmbedder:
    def __init__(self) -> None:
        self.calls = 0

    @property
    def model_name(self) -> str:
        return "stub"

    @property
    def dimension(self) -> int:
        return _DIM

    def embed(self, text: str) -> list[float]:
        self.calls += 1
        vector = [0.0] * _DIM
        vector[len(text) % _DIM] = 1.0
        return vector

    async def aembed(self, text: str) -> list[float]:
        return self.embed(text)


class _FailingEmbedder(_StubEmbedder):
    def embed(self, text: str) -> list[float]:
        self.calls += 1
        raise RuntimeError("model files are not cached")


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[VaultStorage]:
    vault = VaultStorage(
        thoughts_dir=tmp_path / "thoughts",
        index_db_path=tmp_path / ".indexes" / "engram.db",
        embedding_dim=_DIM,
    )
    yield vault
    vault.close()


@pytest.fixture
def store(storage: VaultStorage) -> MemoryFileStore:
    return MemoryFileStore(storage, embedder=_StubEmbedder())


def run(store: MemoryFileStore, **params: Any) -> CommandResult:
    return execute(store, params)


def ok(store: MemoryFileStore, **params: Any) -> str:
    result = execute(store, params)
    assert not result.is_error, result.text
    return result.text


def err(store: MemoryFileStore, **params: Any) -> str:
    result = execute(store, params)
    assert result.is_error, result.text
    return result.text


def _rows(storage: VaultStorage) -> list[tuple[str, str]]:
    rows = storage.conn.execute(
        "SELECT legacy_id, portability FROM thoughts WHERE source = ? ORDER BY legacy_id",
        (SOURCE,),
    ).fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]


# === paths ===


@pytest.mark.parametrize(
    ("raw", "normal"),
    [
        ("/memories", "/memories"),
        ("/memories/", "/memories"),
        ("/memories/a//b.md", "/memories/a/b.md"),
        ("/memories/a/./b.md", "/memories/a/b.md"),
        ("/memories/a/../b.md", "/memories/b.md"),
    ],
)
def test_paths_are_normalised(raw: str, normal: str) -> None:
    assert normalise_path(raw) == normal


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        ("notes.md", "must start with /memories"),
        ("/memoriesX/a.md", "must start with /memories"),
        ("//memories/a.md", "must start with /memories"),
        ("/memories/../etc/passwd", "would escape /memories"),
        ("/memories/a/../../x", "would escape /memories"),
        ("/memories/a\x00b", "no NUL"),
        ("/memories/" + "a" * 2000, "at most"),
        ("", "Missing required parameter: path"),
    ],
)
def test_bad_paths_are_refused(store: MemoryFileStore, raw: str, needle: str) -> None:
    with pytest.raises(MemoryFileError, match=needle):
        normalise_path(raw)
    assert needle in err(store, command="view", path=raw)


# === create and view ===


def test_create_then_view_numbers_lines(store: MemoryFileStore, storage: VaultStorage) -> None:
    assert ok(store, command="create", path="/memories/notes.md", file_text="one\ntwo\n") == (
        "File created successfully at /memories/notes.md"
    )

    assert ok(store, command="view", path="/memories/notes.md") == "   1: one\n   2: two"
    assert ok(store, command="view", path="/memories/notes.md", view_range=[2, -1]) == ("   2: two")
    assert ok(store, command="view", path="/memories/notes.md", view_range=[1, 1]) == ("   1: one")
    assert _rows(storage) == [("/memories/notes.md", "sensitive")]


def test_a_file_is_a_tagged_note_thought_that_reindex_keeps(
    store: MemoryFileStore, storage: VaultStorage
) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="hello\r\nworld")

    rows = storage.conn.execute(
        "SELECT id, prefix, tags, embedding_status FROM thoughts WHERE source = ?", (SOURCE,)
    ).fetchall()
    assert len(rows) == 1
    thought = storage.get_by_id(rows[0][0])
    assert thought is not None
    assert thought.prefix == "Note"
    assert thought.tags == [TAG]
    assert thought.legacy_id == "/memories/a.md"
    assert rows[0][3] == "ok"
    assert thought.content.startswith("hello\nworld")

    storage.conn.execute("DELETE FROM thoughts")
    storage.conn.commit()
    reindex_vault(storage, mode=ReindexMode.FULL, embed_fn=_StubEmbedder().embed)

    assert ok(store, command="view", path="/memories/a.md") == "   1: hello\n   2: world"


def test_create_overwrites_in_place_keeping_the_id(
    store: MemoryFileStore, storage: VaultStorage
) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="first")
    first_id = storage.conn.execute("SELECT id FROM thoughts").fetchone()[0]

    ok(store, command="create", path="/memories/a.md", file_text="second")

    rows = storage.conn.execute("SELECT id FROM thoughts").fetchall()
    assert [r[0] for r in rows] == [first_id]
    assert ok(store, command="view", path="/memories/a.md") == "   1: second"


def test_create_with_the_same_text_does_not_rewrite(
    store: MemoryFileStore, storage: VaultStorage
) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="same\n")
    files = {p: p.read_bytes() for p in storage.thoughts_dir.rglob("*.md")}
    before = storage.conn.execute("SELECT updated_at FROM thoughts").fetchone()[0]

    ok(store, command="create", path="/memories/a.md", file_text="same\n")

    assert {p: p.read_bytes() for p in storage.thoughts_dir.rglob("*.md")} == files
    assert storage.conn.execute("SELECT updated_at FROM thoughts").fetchone()[0] == before


def test_view_lists_a_directory_one_level_deep(store: MemoryFileStore) -> None:
    for path in ("/memories/a.md", "/memories/sub/b.md", "/memories/sub/deep/c.md"):
        ok(store, command="create", path=path, file_text="x")
    ok(store, command="create", path="/memories/.hidden", file_text="x")

    assert ok(store, command="view", path=ROOT) == "Directory: /memories\n- a.md\n- sub/"
    assert ok(store, command="view", path="/memories/sub") == (
        "Directory: /memories/sub\n- b.md\n- deep/"
    )


def test_view_of_an_empty_root_and_a_missing_path(store: MemoryFileStore) -> None:
    assert ok(store, command="view", path=ROOT) == "Directory: /memories\n(empty)"
    assert err(store, command="view", path="/memories/nope") == "Path not found: /memories/nope"


@pytest.mark.parametrize("view_range", [[0, 1], [3, 2], [1], "1-2", [1, "2"], [True, 2]], ids=str)
def test_bad_view_ranges_are_refused(store: MemoryFileStore, view_range: object) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="a\nb\nc")

    assert "view_range" in err(store, command="view", path="/memories/a.md", view_range=view_range)


def test_a_file_cannot_shadow_a_directory_or_sit_under_a_file(store: MemoryFileStore) -> None:
    ok(store, command="create", path="/memories/dir/a.md", file_text="x")

    assert "is a directory" in err(store, command="create", path="/memories/dir", file_text="x")
    assert "/memories/dir/a.md is a file" in err(
        store, command="create", path="/memories/dir/a.md/b", file_text="x"
    )
    assert "itself" in err(store, command="create", path=ROOT, file_text="x")


def test_a_file_over_the_capture_limit_is_refused(
    store: MemoryFileStore, storage: VaultStorage
) -> None:
    big = "x" * (CAPTURE_LIMIT_BYTES + 1)

    assert "File too large" in err(store, command="create", path="/memories/a.md", file_text=big)
    assert _rows(storage) == []

    ok(store, command="create", path="/memories/a.md", file_text="small")
    assert "File too large" in err(
        store, command="str_replace", path="/memories/a.md", old_str="small", new_str=big
    )
    assert ok(store, command="view", path="/memories/a.md") == "   1: small"


def test_an_embedder_that_fails_leaves_files_pending_and_is_not_retried(
    storage: VaultStorage,
) -> None:
    embedder = _FailingEmbedder()
    store = MemoryFileStore(storage, embedder=embedder)

    ok(store, command="create", path="/memories/a.md", file_text="one")
    ok(store, command="create", path="/memories/b.md", file_text="two")

    assert embedder.calls == 1
    pending = storage.conn.execute(
        "SELECT COUNT(*) FROM thoughts WHERE embedding_status = 'pending'"
    ).fetchone()[0]
    assert pending == 2


def test_portability_is_the_stores_choice(storage: VaultStorage) -> None:
    store = MemoryFileStore(storage, portability="portable")

    ok(store, command="create", path="/memories/a.md", file_text="x")

    assert _rows(storage) == [("/memories/a.md", "portable")]


# === edits ===


def test_str_replace_needs_one_exact_occurrence(store: MemoryFileStore) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="tea\ncoffee\ntea\n")

    assert "appears 2 times" in err(
        store, command="str_replace", path="/memories/a.md", old_str="tea", new_str="x"
    )
    assert "String not found" in err(
        store, command="str_replace", path="/memories/a.md", old_str="juice", new_str="x"
    )
    assert "must not be empty" in err(
        store, command="str_replace", path="/memories/a.md", old_str="", new_str="x"
    )
    assert (
        ok(store, command="str_replace", path="/memories/a.md", old_str="coffee", new_str="water")
        == "File /memories/a.md has been edited successfully"
    )
    assert ok(store, command="view", path="/memories/a.md") == "   1: tea\n   2: water\n   3: tea"


def test_str_replace_without_new_str_deletes_the_text(store: MemoryFileStore) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="keep drop")

    ok(store, command="str_replace", path="/memories/a.md", old_str=" drop")

    assert ok(store, command="view", path="/memories/a.md") == "   1: keep"


def test_insert_at_the_start_the_middle_and_the_end(store: MemoryFileStore) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="b\nd")

    ok(store, command="insert", path="/memories/a.md", insert_line=0, insert_text="a\n")
    ok(store, command="insert", path="/memories/a.md", insert_line=2, insert_text="c")
    assert ok(store, command="insert", path="/memories/a.md", insert_line=4, insert_text="e") == (
        "Text inserted at line 4 in /memories/a.md"
    )

    assert ok(store, command="view", path="/memories/a.md") == (
        "   1: a\n   2: b\n   3: c\n   4: d\n   5: e"
    )
    assert "Must be between 0 and 5" in err(
        store, command="insert", path="/memories/a.md", insert_line=6, insert_text="x"
    )
    assert "Must be between 0 and 5" in err(
        store, command="insert", path="/memories/a.md", insert_line=-1, insert_text="x"
    )


def test_edits_keep_the_thought_and_its_links(
    store: MemoryFileStore, storage: VaultStorage
) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="one")
    other = storage.capture(content="[Note] elsewhere")
    file_id = storage.conn.execute(
        "SELECT id FROM thoughts WHERE source = ?", (SOURCE,)
    ).fetchone()[0]
    storage.add_links(file_id, [ThoughtLink(to=other.id, type="relates_to")])

    ok(store, command="str_replace", path="/memories/a.md", old_str="one", new_str="two")
    ok(store, command="rename", old_path="/memories/a.md", new_path="/memories/b.md")

    assert [link.to for link in storage.recorded_links(file_id)] == [other.id]
    assert _rows(storage) == [("/memories/b.md", "sensitive")]


@pytest.mark.parametrize(
    ("params", "needle"),
    [
        ({"command": "str_replace", "path": "/memories/missing.md", "old_str": "a"}, "File not"),
        (
            {
                "command": "insert",
                "path": "/memories/missing.md",
                "insert_line": 0,
                "insert_text": "a",
            },
            "File not found",
        ),
        ({"command": "str_replace", "path": "/memories/a.md"}, "parameter: old_str"),
        ({"command": "insert", "path": "/memories/a.md", "insert_text": "x"}, "insert_line"),
        (
            {"command": "insert", "path": "/memories/a.md", "insert_line": "1", "insert_text": "x"},
            "must be an integer",
        ),
        ({"command": "insert", "path": "/memories/a.md", "insert_line": 0}, "insert_text"),
        ({"command": "create", "path": "/memories/b.md"}, "parameter: file_text"),
        ({"command": "create", "path": "/memories/b.md", "file_text": 3}, "must be a string"),
        ({"command": "launch", "path": "/memories/a.md"}, "Unknown command: 'launch'"),
        ({"path": "/memories/a.md"}, "Unknown command"),
    ],
    ids=lambda v: v if isinstance(v, str) else None,
)
def test_bad_arguments_are_explained(
    store: MemoryFileStore, params: dict[str, Any], needle: str
) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="x")

    assert needle in err(store, **params)


# === delete and rename ===


def test_delete_a_file_and_a_directory(store: MemoryFileStore, storage: VaultStorage) -> None:
    for path in ("/memories/a.md", "/memories/sub/b.md", "/memories/sub/c.md"):
        ok(store, command="create", path=path, file_text="x")

    assert ok(store, command="delete", path="/memories/a.md") == "File deleted: /memories/a.md"
    assert ok(store, command="delete", path="/memories/sub") == "Directory deleted: /memories/sub"

    assert _rows(storage) == []
    assert list(storage.thoughts_dir.rglob("*.md")) == []
    assert err(store, command="delete", path="/memories/sub") == "Path not found: /memories/sub"
    assert err(store, command="delete", path=ROOT) == "Cannot delete the /memories directory itself"


def test_rename_a_file_and_a_directory(store: MemoryFileStore, storage: VaultStorage) -> None:
    for path in ("/memories/a.md", "/memories/sub/b.md", "/memories/sub/deep/c.md"):
        ok(store, command="create", path=path, file_text="x")

    assert ok(store, command="rename", old_path="/memories/a.md", new_path="/memories/z/a.md") == (
        "Renamed /memories/a.md to /memories/z/a.md"
    )
    ok(store, command="rename", old_path="/memories/sub", new_path="/memories/moved")

    assert [path for path, _ in _rows(storage)] == [
        "/memories/moved/b.md",
        "/memories/moved/deep/c.md",
        "/memories/z/a.md",
    ]


def test_rename_survives_a_reindex(store: MemoryFileStore, storage: VaultStorage) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="x")
    ok(store, command="rename", old_path="/memories/a.md", new_path="/memories/b.md")

    storage.conn.execute("DELETE FROM thoughts")
    storage.conn.commit()
    reindex_vault(storage, mode=ReindexMode.FULL, embed_fn=_StubEmbedder().embed)

    assert [path for path, _ in _rows(storage)] == ["/memories/b.md"]


@pytest.mark.parametrize(
    ("old", "new", "needle"),
    [
        ("/memories/missing.md", "/memories/x.md", "Source path not found"),
        ("/memories/a.md", "/memories/b.md", "Destination already exists"),
        ("/memories/a.md", "/memories/sub", "Destination already exists"),
        ("/memories/a.md", ROOT, "Destination already exists"),
        ("/memories/sub", "/memories/sub/inner", "into itself"),
        ("/memories/sub", "/memories/b.md/inner", "/memories/b.md is a file"),
        (ROOT, "/memories/x", "Cannot rename the /memories directory itself"),
        ("/memories/a.md", "/elsewhere/a.md", "must start with /memories"),
    ],
)
def test_rename_refusals(store: MemoryFileStore, old: str, new: str, needle: str) -> None:
    for path in ("/memories/a.md", "/memories/b.md", "/memories/sub/c.md"):
        ok(store, command="create", path=path, file_text="x")

    assert needle in err(store, command="rename", old_path=old, new_path=new)


def test_two_thoughts_with_one_path_read_as_the_earliest_and_go_together(
    store: MemoryFileStore, storage: VaultStorage
) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="first")
    storage.capture(
        content="second", prefix="Note", source=SOURCE, legacy_id="/memories/a.md", tags=[TAG]
    )

    assert ok(store, command="view", path="/memories/a.md") == "   1: first"

    ok(store, command="rename", old_path="/memories/a.md", new_path="/memories/b.md")
    assert [path for path, _ in _rows(storage)] == ["/memories/b.md", "/memories/b.md"]
    ok(store, command="delete", path="/memories/b.md")
    assert _rows(storage) == []


def test_other_thoughts_are_not_memory_files(store: MemoryFileStore, storage: VaultStorage) -> None:
    storage.capture(content="[Note] mine", legacy_id="/memories/a.md")
    storage.capture(content="odd", source=SOURCE, legacy_id="notes/a.md")

    assert ok(store, command="view", path=ROOT) == "Directory: /memories\n(empty)"


# === policy ===


def test_a_withheld_file_is_listed_but_its_text_is_not_returned(storage: VaultStorage) -> None:
    writer = MemoryFileStore(storage, portability="block")
    ok(writer, command="create", path="/memories/secret.md", file_text="the code is 1234")
    reader = MemoryFileStore(storage, withhold_bodies_for=["block"])

    assert ok(reader, command="view", path=ROOT) == "Directory: /memories\n- secret.md"
    for params in (
        {"command": "view", "path": "/memories/secret.md"},
        {"command": "str_replace", "path": "/memories/secret.md", "old_str": "1234"},
        {"command": "insert", "path": "/memories/secret.md", "insert_line": 0, "insert_text": "x"},
    ):
        text = err(reader, **params)
        assert "withheld" in text
        assert "1234" not in text
    ok(reader, command="rename", old_path="/memories/secret.md", new_path="/memories/s.md")
    ok(reader, command="delete", path="/memories/s.md")


def test_a_read_only_vault_can_be_viewed_but_not_changed(
    store: MemoryFileStore, storage: VaultStorage
) -> None:
    ok(store, command="create", path="/memories/a.md", file_text="x")
    storage.set_read_only_role(read_only=True)

    assert ok(store, command="view", path="/memories/a.md") == "   1: x"
    for params in (
        {"command": "create", "path": "/memories/b.md", "file_text": "x"},
        {"command": "str_replace", "path": "/memories/a.md", "old_str": "x", "new_str": "y"},
        {"command": "insert", "path": "/memories/a.md", "insert_line": 0, "insert_text": "y"},
        {"command": "delete", "path": "/memories/a.md"},
        {"command": "rename", "old_path": "/memories/a.md", "new_path": "/memories/c.md"},
    ):
        assert "read-only" in err(store, **params)
    assert _rows(storage) == [("/memories/a.md", "sensitive")]


# === async and races ===


class _MeddlingEmbedder(_StubEmbedder):
    """Changes the file the first time it is asked to embed, as a second client would."""

    def __init__(self, storage: VaultStorage, path: str) -> None:
        super().__init__()
        self._storage = storage
        self._path = path

    async def aembed(self, text: str) -> list[float]:
        if self.calls == 0:
            row = self._storage.conn.execute(
                "SELECT id FROM thoughts WHERE legacy_id = ?", (self._path,)
            ).fetchone()
            if row is None:
                self._storage.capture(
                    content="theirs", prefix="Note", source=SOURCE, legacy_id=self._path
                )
            else:
                self._storage.update_body(row[0], new_content="tea\nmeddled\n")
        return self.embed(text)


async def test_aexecute_embeds_without_blocking(storage: VaultStorage) -> None:
    store = MemoryFileStore(storage, embedder=_StubEmbedder())

    result = await aexecute(
        store, {"command": "create", "path": "/memories/a.md", "file_text": "x"}
    )

    assert result == CommandResult("File created successfully at /memories/a.md")
    status = storage.conn.execute("SELECT embedding_status FROM thoughts").fetchone()[0]
    assert status == "ok"


async def test_an_edit_that_lands_while_embedding_is_not_overwritten(
    storage: VaultStorage,
) -> None:
    MemoryFileStore(storage).create("/memories/a.md", "tea\ncoffee\n")
    store = MemoryFileStore(storage, embedder=_MeddlingEmbedder(storage, "/memories/a.md"))

    result = await aexecute(
        store,
        {"command": "insert", "path": "/memories/a.md", "insert_line": 2, "insert_text": "end"},
    )

    assert not result.is_error, result.text
    assert ok(store, command="view", path="/memories/a.md") == (
        "   1: tea\n   2: meddled\n   3: end"
    )


async def test_a_create_that_races_another_create_replans_as_an_overwrite(
    storage: VaultStorage,
) -> None:
    store = MemoryFileStore(storage, embedder=_MeddlingEmbedder(storage, "/memories/a.md"))

    result = await aexecute(
        store, {"command": "create", "path": "/memories/a.md", "file_text": "mine"}
    )

    assert not result.is_error, result.text
    assert [path for path, _ in _rows(storage)] == ["/memories/a.md"]
    assert ok(store, command="view", path="/memories/a.md") == "   1: mine"


async def test_a_file_that_keeps_changing_is_reported_not_overwritten(
    storage: VaultStorage,
) -> None:
    MemoryFileStore(storage).create("/memories/a.md", "start")

    class _Always(_StubEmbedder):
        async def aembed(self, text: str) -> list[float]:
            row = storage.conn.execute("SELECT id FROM thoughts").fetchone()
            storage.update_body(row[0], new_content=f"changed {self.calls}")
            return self.embed(text)

    store = MemoryFileStore(storage, embedder=_Always())

    result = await aexecute(
        store, {"command": "create", "path": "/memories/a.md", "file_text": "mine"}
    )

    assert result.is_error
    assert "kept changing" in result.text
    assert ok(store, command="view", path="/memories/a.md") == "   1: changed 2"
