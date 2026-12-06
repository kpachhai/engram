"""``collections:`` in the per-user config: defaults, names, duplicates, vault overlap."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from engram.config.models import (
    DEFAULT_COLLECTION_INCLUDE,
    CollectionConfig,
    UserConfig,
    paths_overlap,
)


def _user(tmp_path: Path, collections: list[dict[str, Any]], **fields: Any) -> UserConfig:
    return UserConfig.model_validate({"collections": collections, **fields})


def test_defaults(tmp_path: Path) -> None:
    config = CollectionConfig.model_validate({"name": "notes", "path": tmp_path})

    assert config.include == list(DEFAULT_COLLECTION_INCLUDE)
    assert config.exclude == []
    assert config.portability == "sensitive"
    assert config.contexts == {}
    assert config.index_path is None
    assert config.max_file_bytes == 1024 * 1024
    assert config.max_files == 10000


def test_the_collection_list_is_empty_by_default() -> None:
    assert UserConfig().collections == []


@pytest.mark.parametrize("name", ["notes", "a", "work-docs_2", "0abc"])
def test_a_safe_file_name_is_accepted(tmp_path: Path, name: str) -> None:
    assert CollectionConfig.model_validate({"name": name, "path": tmp_path}).name == name


@pytest.mark.parametrize(
    "name", ["", "Notes", "-lead", "_lead", "a/b", "..", "a.b", "a b", "x" * 65]
)
def test_a_name_that_is_not_a_safe_file_name_is_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValidationError):
        CollectionConfig.model_validate({"name": name, "path": tmp_path})


@pytest.mark.parametrize(
    "fields",
    [
        {"include": []},
        {"portability": "public"},
        {"max_file_bytes": 0},
        {"max_files": 0},
        {"unknown": True},
    ],
)
def test_a_bad_field_is_refused(tmp_path: Path, fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        CollectionConfig.model_validate({"name": "notes", "path": tmp_path, **fields})


def test_two_collections_with_one_name_are_refused(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    with pytest.raises(ValidationError, match=r"Duplicate collection names.*'notes'"):
        _user(
            tmp_path,
            [
                {"name": "notes", "path": tmp_path / "a"},
                {"name": "notes", "path": tmp_path / "b"},
            ],
        )


@pytest.mark.parametrize(
    ("collection", "vault"),
    [
        pytest.param("same", "same", id="equal"),
        pytest.param("outer", "outer/vault", id="contains-the-vault"),
        pytest.param("vault/inner", "vault", id="inside-the-vault"),
    ],
)
def test_a_collection_overlapping_a_listed_vault_is_refused(
    tmp_path: Path, collection: str, vault: str
) -> None:
    (tmp_path / vault).mkdir(parents=True)
    (tmp_path / collection).mkdir(parents=True, exist_ok=True)

    with pytest.raises(ValidationError, match="collection 'notes' overlaps vault 'main'"):
        _user(
            tmp_path,
            [{"name": "notes", "path": tmp_path / collection}],
            vaults=[{"name": "main", "path": tmp_path / vault}],
        )


def test_a_sibling_folder_is_not_an_overlap(tmp_path: Path) -> None:
    (tmp_path / "vault").mkdir()
    (tmp_path / "vault-notes").mkdir()

    config = _user(
        tmp_path,
        [{"name": "notes", "path": tmp_path / "vault-notes"}],
        vaults=[{"name": "main", "path": tmp_path / "vault"}],
    )

    assert [c.name for c in config.collections] == ["notes"]


def test_overlap_follows_symlinks(tmp_path: Path) -> None:
    (tmp_path / "vault" / "inner").mkdir(parents=True)
    (tmp_path / "link").symlink_to(tmp_path / "vault" / "inner")

    assert paths_overlap(tmp_path / "link", tmp_path / "vault")
    assert not paths_overlap(tmp_path / "link", tmp_path / "elsewhere")
