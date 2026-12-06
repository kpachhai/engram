"""Tests for engram.consolidate.apply - the journaled apply engine."""

from __future__ import annotations

import subprocess
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from engram.cli.consolidate import unmoved_links_lines
from engram.consolidate.apply import apply_report, load_journal_state
from engram.consolidate.models import ApplyResult, JournalEntry, JournalEntryState
from engram.consolidate.passes import ReportSettings, generate_report
from engram.consolidate.report import consolidate_state_dir
from engram.models.mcp import Filter
from engram.storage.facade import VaultStorage
from engram.storage.markdown import split_frontmatter
from engram.storage.sqlite_queries import fetch_all_embeddings, incoming_links, outgoing_links
from tests.consolidate.drafts import with_merge_drafts

_DIM = 4
_NOW = datetime(2026, 6, 9, 12, 0, 0, tzinfo=UTC)
_LATER = _NOW + timedelta(minutes=5)


@pytest.fixture
def storage(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    vault = tmp_path / "vault"
    store = VaultStorage(
        thoughts_dir=vault / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        embedding_model_name="test-model",
        vault_name="test-vault",
    )
    yield store
    store.close()


def _vault_root(storage: VaultStorage) -> Path:
    return storage.vault_root


def _embed(_content: str) -> list[float]:
    return [0.5, 0.5, 0.0, 0.0]


def _make_report(storage: VaultStorage, *, distill: bool = True, **settings_overrides):
    def loader(thought_id: str) -> str:
        thought = storage.get_by_id(thought_id)
        assert thought is not None
        return thought.content

    def distiller(members: list[tuple[str, str]], prefix: str) -> str:
        joined = " + ".join(content for _, content in members)
        return f"[{prefix}] distilled: {joined}"

    report = generate_report(
        conn=storage.conn,
        vault_name="test-vault",
        configured_model="test-model",
        now=_NOW,
        settings=ReportSettings(**settings_overrides),
    )
    return with_merge_drafts(report, loader, distiller) if distill else report


def _run_apply(storage: VaultStorage, report, *, embed_fn=_embed, commit: bool = False):
    state_dir = consolidate_state_dir(storage.index_db_path.parent)
    return apply_report(
        storage=storage,
        report=report,
        report_path=state_dir / "report-test.json",
        archive_dir=_vault_root(storage) / "archive",
        journal_dir=state_dir,
        embed_fn=embed_fn,
        now=_LATER,
        commit=commit,
    )


def _near_dup_pair(storage: VaultStorage):
    first = storage.capture(
        content="[Lesson] near duplicate alpha",
        embedding=[1.0, 0.0, 0.0, 0.0],
        created_at=_NOW - timedelta(days=5),
    )
    second = storage.capture(
        content="[Lesson] near duplicate beta",
        embedding=[1.0, 0.05, 0.0, 0.0],
        created_at=_NOW - timedelta(days=4),
    )
    return first, second


class TestMergeApply:
    def test_end_to_end_merge(self, storage: VaultStorage):
        first, second = _near_dup_pair(storage)
        report = _make_report(storage)
        result = _run_apply(storage, report)

        assert (result.applied, result.skipped, result.failed) == (1, 0, 0)
        # Originals archived out of thoughts_dir, rows gone.
        assert storage.get_by_id(first.id) is None
        assert storage.get_by_id(second.id) is None
        assert not first.file_path.exists()
        archive_root = _vault_root(storage) / "archive"
        archived = list(archive_root.rglob("*.md"))
        assert len(archived) == 2
        # Archived files carry superseded_by pointing at the merged thought.
        merged_id = result.id_map[str(first.id)]
        for path in archived:
            text = path.read_text(encoding="utf-8")
            assert merged_id in text
            assert "archived_at" in text
        # The merged thought is indexed with an embedding + provenance.
        embeddings = fetch_all_embeddings(storage.conn)
        assert merged_id in embeddings
        merged = storage.get_by_id(merged_id)
        assert merged is not None
        assert merged.source == "engram-consolidate"
        merged_text = merged.file_path.read_text(encoding="utf-8")
        assert "consolidated_from" in merged_text
        assert "consolidated_range" in merged_text
        # Non-git vault: no commit.
        assert result.commit is None

    def test_a_merge_names_what_its_members_named(self, storage: VaultStorage):
        first, second = _near_dup_pair(storage)
        storage.set_entities(first, ["Ada", "Engine"])
        stored_second = storage.get_by_id(second.id)
        assert stored_second is not None
        storage.set_entities(stored_second, ["engine", "Babbage"])

        result = _run_apply(storage, _make_report(storage))

        merged = storage.get_by_id(result.id_map[str(first.id)])
        assert merged is not None
        assert merged.entities == ["Ada", "Engine", "Babbage"]

    def test_merge_without_embed_fn_lands_pending(self, storage: VaultStorage):
        _near_dup_pair(storage)
        report = _make_report(storage)
        result = _run_apply(storage, report, embed_fn=None)
        assert result.applied == 1
        merged_id = next(iter(result.id_map.values()))
        assert merged_id not in fetch_all_embeddings(storage.conn)  # pending

    def test_index_insert_failure_fails_cluster_and_cleans_up(
        self, storage: VaultStorage, monkeypatch: pytest.MonkeyPatch
    ):
        first, second = _near_dup_pair(storage)
        report = _make_report(storage)

        import sqlite3 as sqlite3_module

        import engram.storage.facade as facade_module

        def boom(*args: object, **kwargs: object) -> None:
            raise sqlite3_module.OperationalError("disk I/O error")

        monkeypatch.setattr(facade_module, "_q_insert_thought", boom)
        result = _run_apply(storage, report)
        assert result.failed == 1
        assert result.applied == 0
        # Originals untouched; no stray merged markdown left behind.
        assert storage.get_by_id(first.id) is not None
        assert storage.get_by_id(second.id) is not None
        consolidate_files = [
            p
            for p in storage.thoughts_dir.rglob("*.md")
            if "engram-consolidate" in p.read_text(encoding="utf-8")
        ]
        assert consolidate_files == []


class TestKeepNewest:
    def test_exact_duplicates_archive_all_but_newest(self, storage: VaultStorage):
        old = storage.capture(
            content="[Lesson] identical content",
            embedding=[1.0, 0.0, 0.0, 0.0],
            created_at=_NOW - timedelta(days=10),
        )
        new = storage.capture(
            content="[Lesson] identical content",
            embedding=[1.0, 0.0, 0.0, 0.0],
            created_at=_NOW - timedelta(days=1),
        )
        report = _make_report(storage, distill=False)
        result = _run_apply(storage, report)
        assert result.applied == 1
        assert storage.get_by_id(new.id) is not None
        assert storage.get_by_id(old.id) is None
        assert result.id_map[str(old.id)] == str(new.id)
        archived_text = next((_vault_root(storage) / "archive").rglob("*.md")).read_text(
            encoding="utf-8"
        )
        assert str(new.id) in archived_text


def _link_entries(path: Path) -> list[dict[str, str]]:
    from ruamel.yaml import YAML

    split = split_frontmatter(path.read_text(encoding="utf-8"))
    assert split is not None
    return list(YAML(typ="safe").load(split[0]).get("links") or [])


def _outside(storage: VaultStorage, content: str, vector: list[float]):
    """A thought no cluster takes in: its vector is orthogonal to the near-duplicate pair."""
    return storage.capture(content=content, embedding=vector, created_at=_NOW - timedelta(days=9))


class TestLinks:
    """Consolidation keeps typed links: the merged (or kept) thought records the originals'
    links to thoughts outside the cluster, and links to an original point at it instead."""

    def test_a_friction_whose_resolution_is_consolidated_stays_resolved(
        self, storage: VaultStorage
    ):
        friction = _outside(
            storage, "[Friction] the nightly export times out", [0.0, 0.0, 1.0, 0.0]
        )
        first = storage.capture(
            content="[Resolution] near duplicate alpha",
            embedding=[1.0, 0.0, 0.0, 0.0],
            created_at=_NOW - timedelta(days=5),
        )
        second = storage.capture(
            content="[Resolution] near duplicate beta",
            embedding=[1.0, 0.05, 0.0, 0.0],
            created_at=_NOW - timedelta(days=4),
        )
        storage.add_link(first.id, friction.id, "resolves")
        storage.add_link(second.id, friction.id, "resolves")

        result = _run_apply(storage, _make_report(storage))

        assert result.applied == 1
        merged_id = result.id_map[str(first.id)]
        assert outgoing_links(storage.conn, merged_id) == [(str(friction.id), "resolves")]
        merged = storage.get_by_id(merged_id)
        assert merged is not None
        assert _link_entries(merged.file_path) == [{"to": str(friction.id), "type": "resolves"}]
        open_items, _total = storage.list_thoughts(
            filter_=Filter(prefix="Friction", unresolved=True)
        )
        assert str(friction.id) not in {str(item.id) for item in open_items}

    def test_the_merged_thought_keeps_outside_links_and_drops_links_among_originals(
        self, storage: VaultStorage
    ):
        outside = _outside(storage, "[Pattern] an outside thought", [0.0, 1.0, 0.0, 0.0])
        first, second = _near_dup_pair(storage)
        storage.add_link(first.id, outside.id, "derived_from")
        storage.add_link(first.id, second.id, "relates_to")
        storage.add_link(second.id, first.id, "relates_to")

        result = _run_apply(storage, _make_report(storage))

        merged_id = result.id_map[str(first.id)]
        assert outgoing_links(storage.conn, merged_id) == [(str(outside.id), "derived_from")]
        assert incoming_links(storage.conn, first.id) == []
        assert incoming_links(storage.conn, second.id) == []

    def test_links_to_an_original_point_at_the_merged_thought(self, storage: VaultStorage):
        outside = _outside(storage, "[Pattern] an outside thought", [0.0, 1.0, 0.0, 0.0])
        first, _second = _near_dup_pair(storage)
        storage.add_link(outside.id, first.id, "relates_to")

        result = _run_apply(storage, _make_report(storage))

        merged_id = result.id_map[str(first.id)]
        assert outgoing_links(storage.conn, outside.id) == [(merged_id, "relates_to")]
        assert _link_entries(outside.file_path) == [{"to": merged_id, "type": "relates_to"}]

    def test_keep_newest_moves_the_archived_copy_links_to_the_kept_thought(
        self, storage: VaultStorage
    ):
        outside = _outside(storage, "[Pattern] an outside thought", [0.0, 1.0, 0.0, 0.0])
        pointer = _outside(storage, "[Note] points at the old copy", [0.0, 0.0, 1.0, 0.0])
        old = storage.capture(
            content="[Lesson] identical content",
            embedding=[1.0, 0.0, 0.0, 0.0],
            created_at=_NOW - timedelta(days=10),
        )
        new = storage.capture(
            content="[Lesson] identical content",
            embedding=[1.0, 0.0, 0.0, 0.0],
            created_at=_NOW - timedelta(days=1),
        )
        storage.add_link(old.id, outside.id, "derived_from")
        storage.add_link(old.id, new.id, "relates_to")
        storage.add_link(pointer.id, old.id, "relates_to")

        result = _run_apply(storage, _make_report(storage, distill=False))

        assert result.id_map[str(old.id)] == str(new.id)
        assert outgoing_links(storage.conn, new.id) == [(str(outside.id), "derived_from")]
        assert outgoing_links(storage.conn, pointer.id) == [(str(new.id), "relates_to")]


class TestLinksKeptAndReported:
    def test_keep_newest_drops_the_kept_thoughts_link_to_its_archived_copy(
        self, storage: VaultStorage
    ):
        outside = _outside(storage, "[Pattern] an outside thought", [0.0, 1.0, 0.0, 0.0])
        old = storage.capture(
            content="[Lesson] identical content",
            embedding=[1.0, 0.0, 0.0, 0.0],
            created_at=_NOW - timedelta(days=10),
        )
        new = storage.capture(
            content="[Lesson] identical content",
            embedding=[1.0, 0.0, 0.0, 0.0],
            created_at=_NOW - timedelta(days=1),
        )
        storage.add_link(new.id, old.id, "derived_from")
        storage.add_link(new.id, outside.id, "relates_to")

        result = _run_apply(storage, _make_report(storage, distill=False))

        assert result.id_map[str(old.id)] == str(new.id)
        assert outgoing_links(storage.conn, new.id) == [(str(outside.id), "relates_to")]
        assert _link_entries(new.file_path) == [{"to": str(outside.id), "type": "relates_to"}]
        assert incoming_links(storage.conn, old.id) == []
        assert incoming_links(storage.conn, new.id) == []

    def test_links_it_could_not_repoint_are_reported(
        self, storage: VaultStorage, monkeypatch: pytest.MonkeyPatch
    ):
        outside = _outside(storage, "[Pattern] an outside thought", [0.0, 1.0, 0.0, 0.0])
        first, _second = _near_dup_pair(storage)
        storage.add_link(outside.id, first.id, "relates_to")
        from engram.storage import markdown

        real_write = markdown.write_thought

        def refuse_the_outside_file(thought: Any, **kwargs: Any) -> Path:
            if thought.id == outside.id:
                raise OSError("disk full")
            return real_write(thought, **kwargs)

        monkeypatch.setattr("engram.storage.facade.write_thought", refuse_the_outside_file)

        result = _run_apply(storage, _make_report(storage))

        assert result.applied == 1
        assert result.unmoved_links == {str(first.id): [str(outside.id)]}
        assert _link_entries(outside.file_path) == [{"to": str(first.id), "type": "relates_to"}]
        lines = unmoved_links_lines(result)
        assert len(lines) == 1
        assert str(outside.id) in lines[0]
        assert str(first.id) in lines[0]
        assert result.id_map[str(first.id)] in lines[0]
        assert "link_thoughts" in lines[0]

    def test_a_run_with_every_link_moved_prints_no_link_note(self, storage: VaultStorage):
        _near_dup_pair(storage)
        result = _run_apply(storage, _make_report(storage))
        assert result.unmoved_links == {}
        assert unmoved_links_lines(result) == []
        assert (
            unmoved_links_lines(ApplyResult(report_path="r.json", applied=0, skipped=0, failed=0))
            == []
        )


class TestSafetyGuards:
    def test_changed_fingerprint_skips_proposal(self, storage: VaultStorage):
        first, second = _near_dup_pair(storage)
        report = _make_report(storage)
        storage.update_body(first.id, new_content="[Lesson] edited after report")
        result = _run_apply(storage, report)
        assert (result.applied, result.skipped) == (0, 1)
        assert storage.get_by_id(first.id) is not None
        assert storage.get_by_id(second.id) is not None

    def test_post_snapshot_modification_skips_proposal(self, storage: VaultStorage):
        first, _second = _near_dup_pair(storage)
        report = _make_report(storage)
        storage.update_metadata(first.id, tags=["touched"], updated_at=_LATER)
        result = _run_apply(storage, report)
        assert (result.applied, result.skipped) == (0, 1)

    def test_portability_retag_skips_proposal(self, storage: VaultStorage):
        """A ``portable -> block`` re-tag is invisible to the other two gates.

        The fingerprint covers the body only, and a metadata-only re-tag need
        not move ``updated_at`` - so without a portability pin the merged
        thought would be written at the report-time tier, against pinned
        invariant 2.
        """
        first, second = _near_dup_pair(storage)
        report = _make_report(storage)
        assert storage.update_metadata(first.id, portability="block")
        before = storage.get_by_id(first.id)
        assert before is not None
        assert before.updated_at < report.snapshot_at, "re-tag moved updated_at"

        result = _run_apply(storage, report)

        assert (result.applied, result.skipped) == (0, 1)
        assert storage.get_by_id(first.id) is not None
        assert storage.get_by_id(second.id) is not None

    def test_manual_review_proposals_never_touched(self, storage: VaultStorage):
        first, second = _near_dup_pair(storage)
        report = _make_report(storage, distill=False)  # degrades to manual-review
        result = _run_apply(storage, report)
        assert (result.applied, result.skipped, result.failed) == (0, 0, 0)
        assert storage.get_by_id(first.id) is not None
        assert storage.get_by_id(second.id) is not None


class TestResume:
    def test_completed_cluster_skipped_on_rerun(self, storage: VaultStorage):
        _near_dup_pair(storage)
        report = _make_report(storage)
        first_run = _run_apply(storage, report)
        assert first_run.applied == 1
        second_run = _run_apply(storage, report)
        assert second_run.applied == 0
        assert second_run.skipped == 1
        # Exactly one merged thought exists (no duplicate from the re-run).
        merged = [
            p
            for p in storage.thoughts_dir.rglob("*.md")
            if "engram-consolidate" in p.read_text(encoding="utf-8")
        ]
        assert len(merged) == 1

    def test_journal_state_reads_latest_entry(self, tmp_path: Path):
        journal_dir = tmp_path / "consolidate"
        journal_dir.mkdir()
        lines = [
            JournalEntry(
                cluster_id="c-abc", state=JournalEntryState.INTENT, at=_NOW
            ).model_dump_json(),
            JournalEntry(
                cluster_id="c-abc", state=JournalEntryState.COMPLETED, at=_NOW
            ).model_dump_json(),
            "{not valid json",
        ]
        (journal_dir / "journal-1.jsonl").write_text("\n".join(lines) + "\n")
        state = load_journal_state(journal_dir)
        assert state["c-abc"].state is JournalEntryState.COMPLETED


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603 - test-only helper; args are static literals
        ["git", *args],  # noqa: S607 - test fixtures rely on $PATH
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


class TestGitCommit:
    def test_apply_commits_in_git_vault(self, storage: VaultStorage):
        root = _vault_root(storage)
        _git(root, "init", "-q")
        _git(root, "config", "user.email", "test@example.com")
        _git(root, "config", "user.name", "Test")
        _git(root, "config", "commit.gpgsign", "false")
        _near_dup_pair(storage)
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "seed")

        report = _make_report(storage)
        result = _run_apply(storage, report, commit=True)
        assert result.commit is not None
        status = _git(root, "status", "--porcelain", "thoughts", "archive").strip()
        assert status == ""

    def test_a_repointed_outside_file_joins_the_apply_commit(self, storage: VaultStorage):
        root = _vault_root(storage)
        _git(root, "init", "-q")
        _git(root, "config", "user.email", "test@example.com")
        _git(root, "config", "user.name", "Test")
        _git(root, "config", "commit.gpgsign", "false")
        outside = _outside(storage, "[Pattern] an outside thought", [0.0, 1.0, 0.0, 0.0])
        first, _second = _near_dup_pair(storage)
        storage.add_link(outside.id, first.id, "relates_to")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", "seed")

        result = _run_apply(storage, _make_report(storage), commit=True)

        assert result.commit is not None
        committed = _git(root, "show", "--name-only", "--format=", "HEAD").split()
        outside_path = outside.file_path.relative_to(root.resolve()).as_posix()
        assert outside_path in committed
        assert _git(root, "status", "--porcelain", "thoughts", "archive").strip() == ""


def test_apply_commits_at_the_vault_root_when_thoughts_dir_is_nested(tmp_path: Path):
    vault = tmp_path / "vault"
    nested = VaultStorage(
        thoughts_dir=vault / "data" / "thoughts",
        index_db_path=vault / ".indexes" / "engram.db",
        embedding_dim=_DIM,
        embedding_model_name="test-model",
        vault_name="test-vault",
        vault_root=vault,
    )
    try:
        _git(vault, "init", "-q")
        _git(vault, "config", "user.email", "test@example.com")
        _git(vault, "config", "user.name", "Test")
        _git(vault, "config", "commit.gpgsign", "false")
        _near_dup_pair(nested)
        _git(vault, "add", "-A")
        _git(vault, "commit", "-q", "-m", "seed")

        result = _run_apply(nested, _make_report(nested), commit=True)

        assert result.commit is not None
        committed = _git(vault, "show", "--name-only", "--format=", "HEAD").split()
        assert any(path.startswith("archive/") for path in committed)
        assert _git(vault, "status", "--porcelain", "data", "archive").strip() == ""
    finally:
        nested.close()


class TestProvenance:
    """A merge keeps the evidence its members recorded; the archived members keep it too."""

    def _pair(self, storage: VaultStorage):
        first = storage.capture(
            content="[Decision] near duplicate alpha",
            embedding=[1.0, 0.0, 0.0, 0.0],
            created_at=_NOW - timedelta(days=5),
            extra_frontmatter={
                "sources": [{"ref": "https://example.org/a", "kind": "url"}],
                "recheck_after": "2027-03-01",
                "status": "active",
                "future_key": {"kept": True},
            },
        )
        second = storage.capture(
            content="[Decision] near duplicate beta",
            embedding=[1.0, 0.05, 0.0, 0.0],
            created_at=_NOW - timedelta(days=4),
            extra_frontmatter={
                "sources": [
                    {"ref": "https://example.org/a", "kind": "url"},
                    {"ref": "notes/b.md", "kind": "file"},
                ],
                "recheck_after": "2027-01-15",
            },
        )
        return first, second

    def test_the_merged_thought_records_every_members_sources(self, storage: VaultStorage):
        first, _second = self._pair(storage)

        result = _run_apply(storage, _make_report(storage))

        assert result.applied == 1
        merged = storage.get_by_id(result.id_map[str(first.id)])
        assert merged is not None
        assert merged.sources is not None
        assert [s.ref for s in merged.sources] == ["https://example.org/a", "notes/b.md"]
        assert str(merged.recheck_after) == "2027-01-15"

    def test_archived_members_keep_their_frontmatter_and_leave_force(self, storage: VaultStorage):
        first, _second = self._pair(storage)

        _run_apply(storage, _make_report(storage))

        archived = next(
            path
            for path in (_vault_root(storage) / "archive").rglob("*.md")
            if str(first.id) in path.read_text(encoding="utf-8")
        )
        text = archived.read_text(encoding="utf-8")
        assert "https://example.org/a" in text
        assert "future_key:" in text
        assert "kept: true" in text
        assert "status: superseded" in text
