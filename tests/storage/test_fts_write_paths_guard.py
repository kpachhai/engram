"""Every caller of the row-level index writers passes the thought's body and links.

``insert_thought`` and ``update_thought_body`` write a thought's keyword-index row only
when they are given ``body=``. Leaving it out compiles, runs and passes every ordinary
test while ``thought_fts`` falls behind ``thoughts``. This guard parses the source tree
and names any call site that leaves it out, the way
``test_file_mutations_go_through_atomic_write`` keeps a direct file write from slipping in.
A use that is not a call (an assignment, ``functools.partial``, passing the function on)
would reach the writer without the check seeing the arguments, so it is a violation too.

``insert_thought`` likewise writes a thought's ``thought_links`` rows only when it is given
``links=``. Every call passes them from the thought it writes, or the module is listed in
``_NO_LINKS_CALLERS`` with the reason the thought it writes carries no links.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import NamedTuple

import pytest

#: Writers that take ``body=`` and keep ``thought_fts`` in step with ``thoughts``.
_GUARDED_WRITERS = frozenset({"insert_thought", "update_thought_body"})

#: The module the writers live in; imports of it are recognised by this last component, so
#: ``engram.storage.sqlite_queries`` and relative spellings such as ``.sqlite_queries`` count.
_QUERIES_MODULE_NAME = "sqlite_queries"

#: The module that defines the writers (and calls them from its own helpers) is exempt.
_DEFINING_MODULE = "engram/storage/sqlite_queries.py"

#: Modules known to call a guarded writer. The scan must still find a call in each of
#: them, so a guard that has stopped seeing the call sites cannot pass by finding nothing.
_EXPECTED_CALLERS = frozenset(
    {
        "engram/bundle/importer.py",
        "engram/storage/facade.py",
        "engram/storage/reindex.py",
    }
)

_ALIASED_IMPORT = "from engram.storage.sqlite_queries import insert_thought as _q_insert\n"

#: The writer that also takes ``links=`` and keeps ``thought_links`` in step with the markdown.
_LINKS_WRITER = "insert_thought"

#: Modules whose ``insert_thought`` call has no links to pass, and why. Each must still call
#: the writer, so an entry outlives neither the call nor the reason.
_NO_LINKS_CALLERS = {
    "engram/bundle/importer.py": (
        "a bundle import rewrites each thought from its parsed Thought with write_thought, "
        "which leaves out the bundled file's extra frontmatter, links included, so the "
        "imported file carries no links for a row to mirror"
    ),
}


class GuardedCall(NamedTuple):
    """One call to a guarded writer."""

    line: int
    writer: str
    passes_body: bool
    passes_links: bool


def _writer_aliases(tree: ast.AST) -> dict[str, str]:
    """Map every local name bound to a guarded writer to the writer it is.

    Covers aliased imports (``insert_thought as _q_insert_thought``) from the queries
    module however it is spelled, relative imports included, wherever in the file the
    import sits.
    """
    aliases = {name: name for name in _GUARDED_WRITERS}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module is not None
            and node.module.split(".")[-1] == _QUERIES_MODULE_NAME
        ):
            for alias in node.names:
                if alias.name in _GUARDED_WRITERS:
                    aliases[alias.asname or alias.name] = alias.name
    return aliases


def guarded_calls(source: str) -> list[GuardedCall]:
    """Return every call to a guarded writer in ``source``, in line order.

    Aliased imports and attribute calls (``sqlite_queries.insert_thought(...)``) are
    resolved to the writer they reach.
    """
    tree = ast.parse(source)
    writer_by_local_name = _writer_aliases(tree)

    calls: list[GuardedCall] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        if isinstance(callee, ast.Name):
            writer = writer_by_local_name.get(callee.id)
        elif isinstance(callee, ast.Attribute) and callee.attr in _GUARDED_WRITERS:
            writer = callee.attr
        else:
            writer = None
        if writer is not None:
            calls.append(
                GuardedCall(
                    node.lineno,
                    writer,
                    _passes_keyword(node, "body"),
                    _passes_keyword(node, "links"),
                )
            )
    return sorted(calls)


def _passes_keyword(call: ast.Call, name: str) -> bool:
    """True when the call names keyword ``name`` with a value that is not the literal ``None``.

    ``**kwargs`` cannot be proven to carry it, so it does not count.
    """
    for keyword in call.keywords:
        if keyword.arg == name:
            return not (isinstance(keyword.value, ast.Constant) and keyword.value.value is None)
    return False


def find_calls_missing_body(source: str) -> list[tuple[int, str]]:
    """Return ``(line, writer)`` for each guarded call in ``source`` that passes no body."""
    return [(call.line, call.writer) for call in guarded_calls(source) if not call.passes_body]


def find_inserts_missing_links(source: str) -> list[int]:
    """Return the line of each ``insert_thought`` call in ``source`` that passes no links."""
    return [
        call.line
        for call in guarded_calls(source)
        if call.writer == _LINKS_WRITER and not call.passes_links
    ]


def find_non_call_references(source: str) -> list[tuple[int, str]]:
    """Return ``(line, writer)`` for each use of a guarded writer that is not a call.

    ``handler = insert_thought``, ``functools.partial(insert_thought, conn)`` and handing
    the function on all reach the writer with arguments this guard never sees. Imports
    and definitions are not uses.
    """
    tree = ast.parse(source)
    aliases = _writer_aliases(tree)
    callees = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
    references: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if id(node) in callees:
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in aliases:
            references.append((node.lineno, aliases[node.id]))
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and node.attr in _GUARDED_WRITERS
        ):
            references.append((node.lineno, node.attr))
    return sorted(references)


def _src_root() -> Path:
    root = Path(__file__).resolve().parents[2] / "src"
    assert root.is_dir(), f"source tree not found at {root}"
    return root


def test_every_caller_of_the_row_writers_passes_body() -> None:
    src = _src_root()
    modules = sorted(
        path for path in src.rglob("*.py") if path.relative_to(src).as_posix() != _DEFINING_MODULE
    )
    assert modules, f"examined 0 modules under {src} - the scan found no source at all"

    callers: set[str] = set()
    violations: list[str] = []
    for path in modules:
        relative = path.relative_to(src).as_posix()
        source = path.read_text(encoding="utf-8")
        if guarded_calls(source):
            callers.add(relative)
        violations.extend(
            f"{relative}:{line}: {writer}() is called without body="
            for line, writer in find_calls_missing_body(source)
        )
        violations.extend(
            f"{relative}:{line}: {writer} is referenced without being called, so the "
            f"body= check cannot see how it is used"
            for line, writer in find_non_call_references(source)
        )

    unseen = sorted(_EXPECTED_CALLERS - callers)
    assert not unseen, (
        f"examined {len(modules)} modules under {src} but found no call to "
        f"{sorted(_GUARDED_WRITERS)} in {unseen}; either the scan is broken or those callers "
        f"moved and _EXPECTED_CALLERS is stale"
    )
    assert not violations, (
        "a thought row written without body= is missing from, or stale in, the keyword "
        "index (thought_fts). Pass the thought's content as body=:\n  " + "\n  ".join(violations)
    )


def test_every_insert_thought_call_passes_links_or_is_explained() -> None:
    src = _src_root()
    modules = sorted(
        path for path in src.rglob("*.py") if path.relative_to(src).as_posix() != _DEFINING_MODULE
    )
    assert modules, f"examined 0 modules under {src} - the scan found no source at all"

    inserting: set[str] = set()
    violations: list[str] = []
    for path in modules:
        relative = path.relative_to(src).as_posix()
        source = path.read_text(encoding="utf-8")
        if any(call.writer == _LINKS_WRITER for call in guarded_calls(source)):
            inserting.add(relative)
        if relative in _NO_LINKS_CALLERS:
            continue
        violations.extend(
            f"{relative}:{line}: insert_thought() is called without links="
            for line in find_inserts_missing_links(source)
        )

    stale = sorted(set(_NO_LINKS_CALLERS) - inserting)
    assert not stale, f"{stale} no longer call insert_thought; drop them from _NO_LINKS_CALLERS"
    assert inserting - set(_NO_LINKS_CALLERS), "found no insert_thought call that passes links"
    assert not violations, (
        "a thought row written without links= leaves its typed links out of thought_links. "
        "Pass the links parsed from the thought's frontmatter as links=, or list the module "
        "in _NO_LINKS_CALLERS with the reason it has none:\n  " + "\n  ".join(violations)
    )


# === the scanner itself reports what it should ===


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param("insert_thought(conn, body=text)\n", [1], id="body-without-links"),
        pytest.param("insert_thought(conn, body=text, links=None)\n", [1], id="links-none"),
        pytest.param("insert_thought(conn, **fields)\n", [1], id="splat"),
        pytest.param(_ALIASED_IMPORT + "_q_insert(conn, body=text)\n", [2], id="aliased-import"),
        pytest.param("insert_thought(conn, body=text, links=parsed)\n", [], id="with-links"),
        pytest.param(
            "update_thought_body(conn, tid, body=text)\n", [], id="body-update-takes-no-links"
        ),
    ],
)
def test_scanner_reports_inserts_without_links(source: str, expected: list[int]) -> None:
    assert find_inserts_missing_links(source) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param(
            "insert_thought(conn, thought_id=1)\n",
            [(1, "insert_thought")],
            id="direct-call-without-body",
        ),
        pytest.param(
            "update_thought_body(conn, tid, fingerprint='f')\n",
            [(1, "update_thought_body")],
            id="update-without-body",
        ),
        pytest.param(
            _ALIASED_IMPORT + "_q_insert(conn, thought_id=1)\n",
            [(2, "insert_thought")],
            id="aliased-import-without-body",
        ),
        pytest.param(
            "from engram.storage import sqlite_queries\n"
            "sqlite_queries.update_thought_body(conn, tid, fingerprint='f')\n",
            [(2, "update_thought_body")],
            id="module-attribute-call-without-body",
        ),
        pytest.param(
            "def merge(conn):\n"
            "    from engram.storage.sqlite_queries import insert_thought\n"
            "    insert_thought(conn, thought_id=1)\n",
            [(3, "insert_thought")],
            id="import-inside-a-function",
        ),
        pytest.param(
            "insert_thought(conn, thought_id=1, body=None)\n",
            [(1, "insert_thought")],
            id="body-none-is-not-a-body",
        ),
        pytest.param(
            "insert_thought(conn, **fields)\n",
            [(1, "insert_thought")],
            id="splat-cannot-be-proven-to-carry-body",
        ),
        pytest.param(
            "insert_thought(conn, thought_id=1)\n\nupdate_thought_body(conn, tid)\n",
            [(1, "insert_thought"), (3, "update_thought_body")],
            id="reports-every-site-in-line-order",
        ),
        pytest.param(
            "from .sqlite_queries import insert_thought as _q\n_q(conn, thought_id=1)\n",
            [(2, "insert_thought")],
            id="relative-import-alias-without-body",
        ),
        pytest.param(
            "from ..storage.sqlite_queries import update_thought_body as _q\n_q(conn, tid)\n",
            [(2, "update_thought_body")],
            id="parent-relative-import-alias-without-body",
        ),
        pytest.param(
            "from . import sqlite_queries\nsqlite_queries.insert_thought(conn)\n",
            [(2, "insert_thought")],
            id="relative-module-import-attribute-call-without-body",
        ),
    ],
)
def test_scanner_reports_calls_without_body(source: str, expected: list[tuple[int, str]]) -> None:
    assert find_calls_missing_body(source) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        pytest.param("handler = insert_thought\n", [(1, "insert_thought")], id="assignment"),
        pytest.param(
            "import functools\nwriter = functools.partial(insert_thought, conn)\n",
            [(2, "insert_thought")],
            id="functools-partial",
        ),
        pytest.param(
            _ALIASED_IMPORT + "run = _q_insert\n", [(2, "insert_thought")], id="aliased-assignment"
        ),
        pytest.param(
            "from engram.storage import sqlite_queries\n"
            "writer = sqlite_queries.update_thought_body\n",
            [(2, "update_thought_body")],
            id="module-attribute",
        ),
        pytest.param(
            "from .sqlite_queries import insert_thought as _q\nrun(_q)\n",
            [(2, "insert_thought")],
            id="relative-import-alias-passed-on",
        ),
    ],
)
def test_scanner_reports_references_that_are_not_calls(
    source: str, expected: list[tuple[int, str]]
) -> None:
    assert find_non_call_references(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        pytest.param("insert_thought(conn, thought_id=1, body=content)\n", id="direct-with-body"),
        pytest.param(
            _ALIASED_IMPORT + "_q_insert(conn, thought_id=1, body=thought.content)\n",
            id="aliased-with-body",
        ),
        pytest.param(
            "update_thought_body(conn, tid, fingerprint='f', body='text')\n", id="update-with-body"
        ),
        pytest.param("delete_thought(conn, tid)\n", id="other-writers-are-not-guarded"),
        pytest.param("update_thought_metadata(conn, tid, tags=[])\n", id="metadata-needs-no-body"),
        pytest.param("insert_thoughts(conn)\n", id="similar-name-is-not-guarded"),
        pytest.param("def insert_thought(conn):\n    return None\n", id="definition-is-not-a-call"),
        pytest.param(
            "from .sqlite_queries import insert_thought as _q\n_q(conn, body=content)\n",
            id="relative-import-alias-with-body",
        ),
    ],
)
def test_scanner_accepts_calls_that_need_nothing(source: str) -> None:
    assert find_calls_missing_body(source) == []
    assert find_non_call_references(source) == []


@pytest.mark.parametrize(
    "source",
    [
        pytest.param(
            "from engram.storage.sqlite_queries import insert_thought\n", id="the-import-itself"
        ),
        pytest.param("insert_thought(conn, body=content)\n", id="a-call"),
        pytest.param("writer = insert_thoughts\n", id="similar-name"),
    ],
)
def test_scanner_does_not_count_imports_or_calls_as_references(source: str) -> None:
    assert find_non_call_references(source) == []
