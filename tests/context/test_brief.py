"""Tests for engram.context.brief - the session brief assembler."""

from __future__ import annotations

import json
import re
from collections.abc import Generator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError

from engram.config.models import BriefConfig
from engram.context.brief import Brief, BriefSource, build_brief, provenance_marks
from engram.models.frontmatter import RecordedLink
from engram.models.mcp import FetchInput, Filter, SearchMode, SortOption
from engram.models.provenance import RecordedSource
from engram.models.thought import Thought, ThoughtWithSimilarity
from engram.storage.facade import VaultStorage
from engram.utils.tokens import estimate_tokens

_DIM = 384
_NOW = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


def _vec_a() -> list[float]:
    vec = [0.0] * _DIM
    vec[0] = 1.0
    return vec


def _vec_b() -> list[float]:
    vec = [0.0] * _DIM
    vec[5] = 1.0
    return vec


@pytest.fixture
def vault(tmp_path: Path) -> Generator[VaultStorage, None, None]:
    thoughts_dir = tmp_path / "thoughts"
    indexes_dir = tmp_path / ".indexes"
    thoughts_dir.mkdir()
    indexes_dir.mkdir()
    storage = VaultStorage(
        thoughts_dir=thoughts_dir,
        index_db_path=indexes_dir / "engram.db",
        embedding_dim=_DIM,
        embedding_model_name="BAAI/bge-small-en-v1.5",
        vault_name="default",
    )
    yield storage
    storage.close()


def _add(
    vault: VaultStorage,
    content: str,
    *,
    days_ago: float = 1,
    portability: Any = "portable",
    embedding: Sequence[float] | None = None,
    links: Sequence[RecordedLink] | None = None,
) -> Thought:
    return vault.capture(
        content=content,
        portability=portability,
        embedding=embedding if embedding is not None else _vec_b(),
        created_at=_NOW - timedelta(days=days_ago),
        links=links,
    )


def _brief(source: BriefSource, **kwargs: Any) -> Brief:
    config = kwargs.pop("config", BriefConfig())
    query = kwargs.pop("query", None)
    return build_brief(source, config=config, query=query, now=_NOW, **kwargs)


def _section_ids(brief: Brief, title: str) -> list[str]:
    return next(section.thought_ids for section in brief.sections if section.title == title)


def _item_text(brief: Brief, prefix: str) -> str:
    """The text of the first item line with ``prefix``: between the prefix and ``(id``."""
    line = next(line for line in brief.text.splitlines() if line.startswith(f"- [{prefix}]"))
    return line.removeprefix(f"- [{prefix}] ").rsplit(" (id ", 1)[0]


class _Recorder:
    """Wraps a vault and records the search calls the assembler makes."""

    def __init__(self, inner: VaultStorage) -> None:
        self.inner = inner
        self.search_modes: list[SearchMode] = []

    def list_thoughts(
        self, *, filter_: Filter | None, limit: int, offset: int, sort: SortOption
    ) -> tuple[list[Thought], int]:
        return self.inner.list_thoughts(filter_=filter_, limit=limit, offset=offset, sort=sort)

    def search(
        self,
        *,
        query_embedding: Sequence[float] | None,
        k: int,
        filter_: Filter | None,
        query_text: str | None,
        mode: SearchMode,
    ) -> tuple[list[ThoughtWithSimilarity], int]:
        self.search_modes.append(mode)
        return self.inner.search(
            query_embedding=query_embedding,
            k=k,
            filter_=filter_,
            query_text=query_text,
            mode=mode,
        )


# === sections ===


def test_vault_storage_satisfies_the_brief_source_protocol(vault: VaultStorage) -> None:
    source: BriefSource = vault
    assert source is vault


def test_sections_appear_in_order_with_headings_and_empty_ones_are_left_out(
    vault: VaultStorage,
) -> None:
    _add(vault, "[Style] terse replies")
    action = _add(vault, "[Action Item] ship the brief")
    _add(vault, "[Decision] use sqlite for the index")
    _add(vault, "[Note] sqlite wal mode notes", embedding=_vec_a())
    brief = _brief(vault, query="sqlite")
    titles = [section.title for section in brief.sections]
    assert titles == ["Core", "Open loops", "Recent", "Relevant"]
    positions = [brief.text.index(f"## {title}") for title in titles]
    assert positions == sorted(positions)
    assert str(action.id) in brief.text

    without_query = _brief(vault)
    assert [section.title for section in without_query.sections] == [
        "Core",
        "Open loops",
        "Recent",
    ]


def test_empty_vault_gives_a_header_only_brief(vault: VaultStorage) -> None:
    brief = _brief(vault)
    assert brief.sections == []
    assert brief.included_ids == []
    assert brief.omitted == 0
    assert brief.text.startswith("Memory brief from engram: 0 thoughts")


def test_core_takes_the_newest_thoughts_per_prefix(vault: VaultStorage) -> None:
    oldest = _add(vault, "[Style] oldest style", days_ago=40)
    for index in range(3):
        _add(vault, f"[Style] newer style {index}", days_ago=10 + index)
    workflow = _add(vault, "[Workflow] only workflow", days_ago=50)
    brief = _brief(vault)
    core = _section_ids(brief, "Core")
    assert str(oldest.id) not in core
    assert str(workflow.id) in core
    assert len(core) == 4  # 3 Style + 1 Workflow


def test_open_loops_drop_a_thought_once_a_resolution_links_to_it(vault: VaultStorage) -> None:
    open_item = _add(vault, "[Action Item] still open")
    closed = _add(vault, "[Parked] will be closed")
    assert str(closed.id) in _section_ids(_brief(vault), "Open loops")
    _add(
        vault,
        "[Resolution] closed it",
        links=[RecordedLink(to=closed.id, type="resolves")],
    )
    assert _section_ids(_brief(vault), "Open loops") == [str(open_item.id)]


# === stale open loops ===


def _summary(count: int, day: str, tiers: str = '["portable"]') -> str:
    noun = "loop" if count == 1 else "loops"
    return (
        f"- {count} older open {noun} (Action Item, Parked) created before {day}: "
        f'list_thoughts with filter prefix=["Action Item", "Parked"], unresolved=true, '
        f"portability={tiers}, created_before={day}"
    )


def test_unset_open_max_age_leaves_the_brief_byte_identical(vault: VaultStorage) -> None:
    new = _add(vault, "[Action Item] new loop", days_ago=1)
    old = _add(vault, "[Parked] old loop", days_ago=90)
    unset = _brief(vault)
    assert set(_section_ids(unset, "Open loops")) == {str(new.id), str(old.id)}
    assert "older open" not in unset.text
    wide = _brief(vault, config=BriefConfig(open_max_age_days=36500))
    assert wide.text == unset.text


def test_loops_older_than_the_age_collapse_into_one_line(vault: VaultStorage) -> None:
    recent = _add(vault, "[Action Item] ship the fix", days_ago=2)
    for days in (40, 50, 60):
        _add(vault, f"[Parked] old idea {days}", days_ago=days)
    brief = _brief(vault, config=BriefConfig(open_max_age_days=30))
    assert _section_ids(brief, "Open loops") == [str(recent.id)]
    cutoff = (_NOW - timedelta(days=30)).date().isoformat()
    assert _summary(3, cutoff) in brief.text.splitlines()
    assert brief.included_ids == [str(recent.id)]
    assert brief.omitted == 0
    assert "engram: 1 thought," in brief.text


def test_one_older_loop_uses_the_singular(vault: VaultStorage) -> None:
    _add(vault, "[Action Item] ship the fix", days_ago=2)
    _add(vault, "[Parked] old idea", days_ago=45)
    brief = _brief(vault, config=BriefConfig(open_max_age_days=30))
    assert "- 1 older open loop (" in brief.text
    assert "older open loops" not in brief.text


def test_a_loop_exactly_at_the_age_is_listed_not_collapsed(vault: VaultStorage) -> None:
    aged = _add(vault, "[Action Item] thirty days old", days_ago=30)
    at_cutoff = vault.capture(
        content="[Parked] created at midnight",
        embedding=_vec_b(),
        created_at=datetime(2026, 9, 20, 0, 0, tzinfo=UTC),
    )
    vault.capture(
        content="[Parked] created a second before midnight",
        embedding=_vec_b(),
        created_at=datetime(2026, 9, 19, 23, 59, 59, tzinfo=UTC),
    )
    brief = _brief(vault, config=BriefConfig(open_max_age_days=30))
    assert set(_section_ids(brief, "Open loops")) == {str(aged.id), str(at_cutoff.id)}
    assert (
        "- 1 older open loop (Action Item, Parked) created before 2026-09-20: "
        'list_thoughts with filter prefix=["Action Item", "Parked"], unresolved=true, '
        'portability=["portable"], created_before=2026-09-20'
    ) in brief.text.splitlines()


def test_a_resolved_old_loop_is_not_counted(vault: VaultStorage) -> None:
    _add(vault, "[Action Item] old and open", days_ago=60)
    closed = _add(vault, "[Parked] old and closed", days_ago=70)
    _add(
        vault,
        "[Resolution] closed it",
        links=[RecordedLink(to=closed.id, type="resolves")],
    )
    brief = _brief(vault, config=BriefConfig(open_max_age_days=30))
    assert _summary(1, "2026-09-20") in brief.text.splitlines()


def _named_filter(line: str) -> Filter:
    """The ``Filter`` the older-loops line tells a reader to pass to ``list_thoughts``."""
    named = line.split("list_thoughts with filter ", 1)[1]
    fields: dict[str, Any] = {}
    for key, value in re.findall(r"(\w+)=(\[[^\]]*\]|[^,\s]+)", named):
        fields[key] = json.loads(value) if value[0] == "[" or value == "true" else value
    return Filter.model_validate(fields)


@pytest.mark.parametrize("include_sensitive", [False, True])
def test_the_older_loops_line_names_a_filter_that_lists_exactly_them(
    vault: VaultStorage, include_sensitive: bool
) -> None:
    _add(vault, "[Action Item] old and open", days_ago=60)
    _add(vault, "[Parked] old idea", days_ago=50)
    _add(vault, "[Parked] old and sensitive", days_ago=45, portability="sensitive")
    _add(vault, "[Action Item] old and blocked", days_ago=55, portability="block")
    for days in (40, 70, 80):
        _add(vault, f"[Lesson] old lesson {days}", days_ago=days)
        _add(vault, f"[Decision] old decision {days}", days_ago=days)
    brief = _brief(
        vault, config=BriefConfig(open_max_age_days=30), include_sensitive=include_sensitive
    )
    line = next(line for line in brief.text.splitlines() if "older open" in line)
    stated = int(line.split()[1])
    assert stated == (3 if include_sensitive else 2)
    _, total = vault.list_thoughts(
        filter_=_named_filter(line), limit=0, offset=0, sort="updated_at_desc"
    )
    assert total == stated


def test_only_old_loops_give_a_section_with_just_the_line(vault: VaultStorage) -> None:
    _add(vault, "[Action Item] old one", days_ago=60)
    _add(vault, "[Parked] old two", days_ago=60)
    brief = _brief(vault, config=BriefConfig(open_max_age_days=30))
    assert "## Open loops" in brief.text
    assert _section_ids(brief, "Open loops") == []
    assert _summary(2, "2026-09-20") in brief.text.splitlines()
    assert brief.included_ids == []
    assert brief.omitted == 0
    assert brief.text.startswith("Memory brief from engram: 0 thoughts")


def test_sensitive_old_loops_are_not_counted_by_default(vault: VaultStorage) -> None:
    _add(vault, "[Parked] sensitive old loop", days_ago=60, portability="sensitive")
    brief = _brief(vault, config=BriefConfig(open_max_age_days=30))
    assert "older open" not in brief.text
    assert "## Open loops" not in brief.text
    shown = _brief(vault, config=BriefConfig(open_max_age_days=30), include_sensitive=True)
    assert _summary(1, "2026-09-20", '["portable", "sensitive"]') in shown.text.splitlines()


def test_no_count_and_no_line_when_open_max_is_zero(vault: VaultStorage) -> None:
    _add(vault, "[Parked] old loop", days_ago=60)
    brief = _brief(vault, config=BriefConfig(open_max=0, open_max_age_days=30))
    assert "older open" not in brief.text
    assert "## Open loops" not in brief.text


def test_the_summary_line_respects_the_500_floor(vault: VaultStorage) -> None:
    for index in range(20):
        _add(vault, f"[Parked] old idea {index}", days_ago=40 + index)
    for index in range(10):
        _add(vault, f"[Action Item] {'todo ' * 90} {index}", days_ago=1 + index / 10)
    config = BriefConfig(max_chars=500, per_item_chars=80, open_max_age_days=30)
    brief = _brief(vault, config=config)
    assert len(brief.text) <= 500
    roomy = _brief(vault, config=config, max_chars=2000)
    assert _summary(20, "2026-09-20") in roomy.text.splitlines()
    assert len(roomy.text) <= 2000


def test_recent_lists_only_the_window_newest_updated_first(vault: VaultStorage) -> None:
    old = _add(vault, "[Decision] too old", days_ago=30)
    older = _add(vault, "[Lesson] inside, older", days_ago=9)
    newer = _add(vault, "[Lesson] inside, newer", days_ago=2)
    brief = _brief(vault)
    assert _section_ids(brief, "Recent") == [str(newer.id), str(older.id)]
    assert str(old.id) not in brief.included_ids


def test_relevant_never_repeats_an_id_already_shown(vault: VaultStorage) -> None:
    shown = _add(vault, "[Decision] sqlite index choice", days_ago=1)
    other = _add(vault, "[Note] sqlite pragma notes", days_ago=60)
    brief = _brief(vault, query="sqlite")
    assert brief.included_ids.count(str(shown.id)) == 1
    assert _section_ids(brief, "Relevant") == [str(other.id)]


def test_relevant_runs_keyword_without_an_embedding_and_auto_with_one(
    vault: VaultStorage,
) -> None:
    _add(vault, "[Note] sqlite pragma notes", embedding=_vec_a())
    keyword = _Recorder(vault)
    _brief(keyword, query="sqlite")
    assert keyword.search_modes == ["keyword"]
    auto = _Recorder(vault)
    brief = _brief(auto, query="sqlite", query_embedding=_vec_a())
    assert auto.search_modes == ["auto"]
    assert "Relevant" in [section.title for section in brief.sections]


def test_blank_query_runs_no_search(vault: VaultStorage) -> None:
    _add(vault, "[Note] sqlite pragma notes")
    recorder = _Recorder(vault)
    _brief(recorder, query="   ")
    assert recorder.search_modes == []


# === portability ===


def test_block_and_sensitive_are_excluded_by_default(vault: VaultStorage) -> None:
    _add(vault, "[Style] portable style")
    blocked = _add(vault, "[Style] blocked style", portability="block")
    sensitive = _add(vault, "[Style] sensitive style", portability="sensitive")
    _add(vault, "[Note] blocked sqlite", portability="block", embedding=_vec_a())
    _add(vault, "[Note] sensitive sqlite", portability="sensitive", embedding=_vec_a())
    brief = _brief(vault, query="sqlite")
    assert str(blocked.id) not in brief.included_ids
    assert str(sensitive.id) not in brief.included_ids
    assert "blocked" not in brief.text
    assert "sensitive" not in brief.text


def test_include_sensitive_adds_sensitive_but_never_block(vault: VaultStorage) -> None:
    sensitive = _add(vault, "[Style] sensitive style", portability="sensitive")
    blocked = _add(vault, "[Style] blocked style", portability="block")
    _add(vault, "[Note] blocked sqlite", portability="block")
    _add(vault, "[Note] sensitive sqlite", portability="sensitive")
    brief = _brief(vault, query="sqlite", include_sensitive=True)
    assert str(sensitive.id) in brief.included_ids
    assert str(blocked.id) not in brief.included_ids
    assert "blocked" not in brief.text
    assert "sensitive sqlite" in brief.text


def test_a_block_row_returned_by_the_source_is_dropped_defensively(
    vault: VaultStorage,
) -> None:
    blocked = _add(vault, "[Style] blocked style", portability="block")

    class _Leaky(_Recorder):
        def list_thoughts(
            self, *, filter_: Filter | None, limit: int, offset: int, sort: SortOption
        ) -> tuple[list[Thought], int]:
            return [blocked], 1

    brief = _brief(_Leaky(vault))
    assert brief.included_ids == []
    assert "blocked" not in brief.text


# === rendering ===


def test_each_line_has_the_documented_form(vault: VaultStorage) -> None:
    thought = _add(vault, "[Style] keep   replies\nshort and\n\ndirect", days_ago=3)
    brief = _brief(vault)
    expected = f"- [Style] keep replies short and direct (id {thought.id}, 2026-10-17)"
    assert expected in brief.text.splitlines()


def test_every_printed_id_is_a_full_id_that_fetch_accepts(vault: VaultStorage) -> None:
    # Thoughts captured within the same minute share their leading id digits, so a shortened
    # id can name several thoughts; the header's "fetch(id)" needs the whole one.
    _add(vault, "[Style] terse replies")
    _add(vault, "[Action Item] ship the brief")
    _add(vault, "[Decision] use sqlite for the index")
    _add(vault, "[Note] sqlite wal mode notes", embedding=_vec_a())
    brief = _brief(vault, query="sqlite")
    printed = re.findall(
        r"\(id ([^,()]+), \d{4}-\d{2}-\d{2}(?:, [a-z ]+)*\)$", brief.text, flags=re.MULTILINE
    )
    assert len(printed) == len(brief.included_ids) == 4
    assert [str(UUID(value)) for value in printed] == brief.included_ids
    fetched = [FetchInput.model_validate({"id": value}).id for value in printed]
    assert [str(thought_id) for thought_id in fetched] == brief.included_ids
    assert printed == brief.included_ids


def test_a_thought_whose_markdown_is_gone_is_left_out(vault: VaultStorage) -> None:
    kept = _add(vault, "[Style] still on disk")
    gone = _add(vault, "[Style] markdown deleted under the index")
    assert gone.file_path is not None
    gone.file_path.unlink()
    brief = _brief(vault)
    assert brief.included_ids == [str(kept.id)]
    assert brief.omitted == 0
    assert not any(re.match(r"- \[[^\]]*\]\s+\(id ", line) for line in brief.text.splitlines())


def test_long_text_is_trimmed_to_per_item_chars_with_a_marker(vault: VaultStorage) -> None:
    _add(vault, "[Style] " + "word " * 200)
    brief = _brief(vault, config=BriefConfig(per_item_chars=100))
    line = next(line for line in brief.text.splitlines() if line.startswith("- [Style]"))
    text = line.removeprefix("- [Style] ").rsplit(" (id ", 1)[0]
    assert text.endswith(" [...]")
    assert len(text) <= 100


def test_header_token_figure_matches_estimate_tokens_of_the_item_text(
    vault: VaultStorage,
) -> None:
    _add(vault, "[Style] " + "one " * 30)
    _add(vault, "[Decision] " + "two " * 30)
    brief = _brief(vault)
    lines = brief.text.splitlines()
    items = [line for line in lines if line.startswith("- ")]
    figure = estimate_tokens("\n".join(items))
    assert figure != len(items)
    assert f"{len(items)} thoughts, about {figure} tokens, as of 2026-10-20" in lines[0]
    assert lines[0].endswith("Full text: fetch(id) or search_thoughts.")


# === budget ===


def test_text_stays_within_max_chars_and_counts_what_it_omits(vault: VaultStorage) -> None:
    for index in range(10):
        _add(vault, f"[Decision] {'long ' * 80} number {index}", days_ago=index + 1)
    brief = _brief(vault, max_chars=1000)
    assert len(brief.text) <= 1000
    assert brief.omitted > 0
    assert len(brief.included_ids) + brief.omitted == 8  # recent_max caps the section


def test_a_budget_below_one_line_still_gives_the_header_and_a_trimmed_first_item(
    vault: VaultStorage,
) -> None:
    for index in range(4):
        _add(vault, f"[Decision] {'long ' * 100} number {index}", days_ago=index + 1)
    brief = _brief(vault, max_chars=50)
    assert brief.text.startswith("Memory brief from engram:")
    assert len(brief.included_ids) == 1
    assert brief.omitted == 3
    assert "- [Decision]" in brief.text
    # At the smallest limit the item's text is the trim marker and nothing else.
    assert _item_text(brief, "Decision") == " [...]"


def test_a_first_item_longer_than_the_whole_budget_is_trimmed_to_fit(vault: VaultStorage) -> None:
    thought = _add(vault, "[Style] " + "lengthy " * 600)
    brief = _brief(vault, config=BriefConfig(max_chars=500, per_item_chars=5000))
    assert len(brief.text) <= 500
    assert brief.included_ids == [str(thought.id)]
    text = _item_text(brief, "Style")
    assert text.endswith(" [...]")
    assert len(text) < len(thought.content)


def test_budget_argument_overrides_the_config(vault: VaultStorage) -> None:
    for index in range(6):
        _add(vault, f"[Decision] {'long ' * 60} number {index}", days_ago=index + 1)
    roomy = _brief(vault, config=BriefConfig(max_chars=50000))
    tight = _brief(vault, config=BriefConfig(max_chars=50000), max_chars=700)
    assert roomy.omitted == 0
    assert tight.omitted > 0
    assert len(tight.text) <= 700


def test_two_runs_on_an_unchanged_vault_give_identical_text(vault: VaultStorage) -> None:
    for index in range(5):
        _add(vault, f"[Decision] item {index} about sqlite", days_ago=index + 1)
    _add(vault, "[Style] terse")
    first = _brief(vault, query="sqlite")
    second = _brief(vault, query="sqlite")
    assert first.text == second.text
    assert first.included_ids == second.included_ids


def test_identical_text_across_runs_with_tied_timestamps_and_a_relevant_section(
    vault: VaultStorage,
) -> None:
    tied_at = _NOW - timedelta(days=2)
    first = vault.capture(
        content="[Decision] tied decision one", embedding=_vec_b(), created_at=tied_at
    )
    second = vault.capture(
        content="[Decision] tied decision two", embedding=_vec_b(), created_at=tied_at
    )
    # Notes are outside Recent; the two score the same for the query, so they tie too.
    old = _NOW - timedelta(days=40)
    vault.capture(content="[Note] sqlite tuning a", embedding=_vec_a(), created_at=old)
    vault.capture(content="[Note] sqlite tuning b", embedding=_vec_a(), created_at=old)
    assert (first.created_at, first.updated_at) == (second.created_at, second.updated_at)

    runs = [_brief(vault, query="sqlite") for _ in range(2)]

    assert _section_ids(runs[0], "Recent") == sorted([str(first.id), str(second.id)], reverse=True)
    assert len(_section_ids(runs[0], "Relevant")) == 2
    assert runs[0].text == runs[1].text
    assert runs[0].included_ids == runs[1].included_ids


def test_header_uses_the_singular_for_one_thought(vault: VaultStorage) -> None:
    _add(vault, "[Style] only one")
    assert "engram: 1 thought," in _brief(vault).text


def test_the_hard_cap_holds_at_the_500_floor_across_sections(vault: VaultStorage) -> None:
    for index in range(4):
        _add(vault, f"[Style] {'style ' * 90} {index}", days_ago=10 + index)
        _add(vault, f"[Action Item] {'todo ' * 90} {index}", days_ago=5 + index)
        _add(vault, f"[Decision] {'sqlite ' * 90} {index}", days_ago=index + 1)
    brief = _brief(
        vault,
        config=BriefConfig(max_chars=500, per_item_chars=80, core_per_prefix=1),
        query="sqlite",
    )
    titles = [section.title for section in brief.sections]
    assert len(brief.text) <= 500
    assert brief.text.startswith("Memory brief from engram:")
    assert titles[0] == "Core"
    assert len(titles) >= 2
    assert all(f"## {title}" in brief.text for title in titles)
    assert len(brief.included_ids) >= 2
    assert brief.omitted > 0


def test_recent_boundary_is_inclusive_at_exactly_recent_days(vault: VaultStorage) -> None:
    exact = _add(vault, "[Decision] exactly at the edge", days_ago=14)
    just_outside = vault.capture(
        content="[Decision] a second too old",
        embedding=_vec_b(),
        created_at=_NOW - timedelta(days=14, seconds=1),
    )
    ids = _section_ids(_brief(vault), "Recent")
    assert ids == [str(exact.id)]
    assert str(just_outside.id) not in ids


def test_a_zero_max_chars_argument_is_a_budget_not_unset(vault: VaultStorage) -> None:
    for index in range(3):
        _add(vault, f"[Decision] {'long ' * 40} {index}", days_ago=index + 1)
    brief = _brief(vault, max_chars=0)
    assert len(brief.included_ids) == 1
    assert brief.omitted == 2


@pytest.mark.parametrize(
    "bad",
    [
        {"max_chars": 499},
        {"max_chars": 50001},
        {"per_item_chars": 79},
        {"core_per_prefix": -1},
        {"open_max": -1},
        {"recent_max": -1},
        {"relevant_max": -1},
        {"recent_days": 0},
        {"open_max_age_days": 0},
    ],
)
def test_brief_config_rejects_out_of_bounds_values(bad: dict[str, int]) -> None:
    with pytest.raises(ValidationError):
        BriefConfig.model_validate(bad)


def test_brief_config_accepts_the_bounds_themselves() -> None:
    config = BriefConfig(max_chars=500, per_item_chars=80, core_per_prefix=0, recent_days=1)
    assert config.max_chars == 500
    assert BriefConfig(max_chars=50000).max_chars == 50000


# === pending harvest proposals ===

_PENDING_LINE = "Pending harvest proposals: {} (review with: engram harvest list)"


def test_pending_proposals_add_a_second_header_line(vault: VaultStorage) -> None:
    _add(vault, "[Style] terse")
    _add(vault, "[Decision] keep the index local")
    plain = _brief(vault)
    flagged = _brief(vault, pending_proposals=3)
    lines = flagged.text.splitlines()
    assert lines[0] == plain.text.splitlines()[0]
    assert lines[1] == _PENDING_LINE.format(3)
    assert "\n".join([lines[0], *lines[2:]]) == plain.text
    assert (flagged.sections, flagged.included_ids, flagged.omitted) == (
        plain.sections,
        plain.included_ids,
        plain.omitted,
    )


@pytest.mark.parametrize("pending", [0, None])
def test_no_pending_proposals_leave_the_text_byte_identical(
    vault: VaultStorage, pending: int | None
) -> None:
    _add(vault, "[Style] terse")
    _add(vault, "[Decision] keep the index local")
    assert _brief(vault, pending_proposals=pending).text == _brief(vault).text
    assert "Pending harvest" not in _brief(vault, pending_proposals=pending).text


def test_an_empty_vault_with_pending_proposals_shows_the_header_and_the_line(
    vault: VaultStorage,
) -> None:
    brief = _brief(vault, pending_proposals=1)
    assert brief.included_ids == []
    assert brief.text.splitlines()[1:] == [_PENDING_LINE.format(1)]


def test_the_pending_line_counts_toward_the_budget(vault: VaultStorage) -> None:
    for index in range(4):
        _add(vault, f"[Style] {'style ' * 90} {index}", days_ago=10 + index)
        _add(vault, f"[Action Item] {'todo ' * 90} {index}", days_ago=5 + index)
        _add(vault, f"[Decision] {'sqlite ' * 90} {index}", days_ago=index + 1)
    config = BriefConfig(max_chars=500, per_item_chars=80, core_per_prefix=1)
    plain = _brief(vault, config=config, query="sqlite")
    flagged = _brief(vault, config=config, query="sqlite", pending_proposals=123456)
    assert _PENDING_LINE.format(123456) in flagged.text
    assert len(flagged.text) <= 500
    # The line takes room an item had: the same budget now holds fewer items.
    assert len(flagged.included_ids) < len(plain.included_ids)
    for budget in (700, 1000):
        roomy = _brief(vault, query="sqlite", max_chars=budget, pending_proposals=7)
        assert len(roomy.text) <= budget
        assert roomy.omitted > 0


# === provenance markers ===


def _line_for(brief: Brief, thought: Thought) -> str:
    return next(line for line in brief.text.splitlines() if f"(id {thought.id}," in line)


def test_a_decision_with_no_source_is_marked_unsourced(vault: VaultStorage) -> None:
    thought = _add(vault, "[Decision] keep the index regenerable")
    assert _line_for(_brief(vault), thought).endswith(", 2026-10-19, unsourced)")


def test_a_sourced_decision_carries_no_marker(vault: VaultStorage) -> None:
    thought = _add(vault, "[Decision] keep the index regenerable")
    vault.record_provenance(
        thought.id, sources=[RecordedSource(ref="docs/adr/001.md", kind="file", checked_at=_NOW)]
    )
    assert _line_for(_brief(vault), thought).endswith(", 2026-10-19)")


def test_a_recheck_date_that_has_arrived_and_a_revisit_status_are_both_marked(
    vault: VaultStorage,
) -> None:
    thought = _add(vault, "[Decision] pin the embedding model")
    vault.record_provenance(
        thought.id,
        sources=[RecordedSource(ref="docs/adr/004.md", kind="file", checked_at=_NOW)],
        recheck_after=_NOW.date(),
        status="revisit",
    )
    assert _line_for(_brief(vault), thought).endswith(", 2026-10-19, recheck due, revisit)")


def test_a_recheck_date_still_ahead_is_not_marked(vault: VaultStorage) -> None:
    thought = _add(vault, "[Style] answer in short sentences")
    vault.record_provenance(thought.id, recheck_after=_NOW.date() + timedelta(days=1))
    assert _line_for(_brief(vault), thought).endswith(", 2026-10-19)")


def test_an_empty_prefix_list_turns_the_unsourced_marker_off(vault: VaultStorage) -> None:
    thought = _add(vault, "[Decision] keep the index regenerable")
    brief = _brief(vault, config=BriefConfig(mark_unsourced_prefixes=[]))
    assert _line_for(brief, thought).endswith(", 2026-10-19)")


def test_provenance_marks_reads_today_from_now_not_the_clock(vault: VaultStorage) -> None:
    captured = _add(vault, "[Style] x")
    vault.record_provenance(captured.id, recheck_after=(_NOW + timedelta(days=2)).date())
    thought = vault.get_by_id(captured.id)
    assert thought is not None
    later = _NOW + timedelta(days=2)
    assert provenance_marks(thought, now=_NOW, unsourced_prefixes=[]) == []
    assert provenance_marks(thought, now=later, unsourced_prefixes=[]) == ["recheck due"]
