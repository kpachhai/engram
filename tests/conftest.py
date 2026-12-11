"""Shared pytest fixtures and helpers for the engram test suite.

Vault scaffolding, fixture corpus loaders, and FastEmbed/SQLite test harnesses live in
subdirectory ``conftest.py`` files. This one holds what tests in several directories share:
the per-user config isolation fixture, the harvest report writer, and the event loop guard.

It also runs the whole suite offline. Every internet-family socket connection and every
name lookup is refused and recorded, in this process and in every Python child process the
suite starts (``tests/_offline/``), and a test that made one fails. engram must never reach
a remote server by itself; a test that needs one says so with the ``integration`` marker.

It also stops every git process the suite starts from reading the machine's own git
config. A global ``commit.gpgsign = true`` with ``gpg.format = ssh`` and a signing
program, for instance, makes a commit succeed where a test arranged for it to fail, and
signs a commit with the wrong key where a test signs with an ephemeral GPG key. The
variables are set here, at import, because this file loads before any other conftest and
``tests/sync/conftest.py`` copies ``os.environ`` into its git env when it is imported.
"""

from __future__ import annotations

import asyncio
import atexit
import logging
import os
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from engram.config import loader as loader_module
from engram.embedding.fastembed import MODEL_DIR_ENV
from engram.harvest import HarvestReport, Proposal, new_report_id, write_report
from engram.logging import _EngramStderrHandler
from tests._offline import engram_offline_guard as offline_guard

#: Git reads no global or system config file under these. Each test configures the
#: repositories it makes, so nothing it relies on comes from the machine.
HERMETIC_GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

#: Config passed through the environment, the form ``git -c`` uses to reach child git
#: processes; set in a developer's shell, it would apply to every git call here.
_INHERITED_GIT_CONFIG_VARS = ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")

os.environ.update(HERMETIC_GIT_ENV)
for _name in _INHERITED_GIT_CONFIG_VARS:
    os.environ.pop(_name, None)

#: Child processes append one line per refused connection here.
_OFFLINE_DIR = Path(__file__).parent / "_offline"
_OFFLINE_LOG = Path(tempfile.mkstemp(prefix="engram-offline-", suffix=".log")[1])
atexit.register(_OFFLINE_LOG.unlink, missing_ok=True)
os.environ[offline_guard.LOG_ENV] = str(_OFFLINE_LOG)
os.environ["PYTHONPATH"] = os.pathsep.join(
    p for p in (str(_OFFLINE_DIR), os.environ.get("PYTHONPATH", "")) if p
)
offline_guard.install()

#: A stored thought id that the duplicates written by ``write_harvest_report`` point at.
HARVEST_DUPLICATE_OF = "018f0000-0000-7000-8000-000000000000"


@pytest.fixture(scope="session", autouse=True)
def _no_implicit_event_loop() -> None:
    """Set the main thread's event loop to None once, before any test runs.

    Before each async test, pytest-asyncio reads the current loop with
    ``asyncio.get_event_loop()`` and puts it back afterwards. While no loop was ever set,
    that call creates one, which nothing closes; a later sync test's ``asyncio.run`` then
    replaces it, and the dropped loop is collected unclosed as a ResourceWarning. Once the
    loop is set to None, ``get_event_loop()`` raises instead, and pytest-asyncio restores
    None.
    """
    asyncio.set_event_loop(None)


@pytest.fixture(autouse=True)
def _offline(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail the test if it, or any process it started, tried to reach the network."""
    if request.node.get_closest_marker("integration") is not None:
        monkeypatch.setattr(offline_guard, "enabled", False)
        monkeypatch.delenv(offline_guard.LOG_ENV)
        yield
        return
    seen = len(offline_guard.attempts)
    log_size = _OFFLINE_LOG.stat().st_size
    yield
    new = offline_guard.attempts[seen:]
    with _OFFLINE_LOG.open(encoding="utf-8") as fh:
        fh.seek(log_size)
        child = fh.read()
    if new or child:
        pytest.fail(
            "the test tried to reach the network; engram must work offline\n"
            + "".join(new)
            + child,
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _drop_engram_stderr_handler() -> Iterator[None]:
    """Remove the root stderr handler ``configure_logging`` attaches, after each test.

    The handler holds the ``sys.stderr`` of the test that configured it. Left on the root
    logger, it would write to that closed capture stream in later tests and print
    ``--- Logging error ---``. The ``engram`` logger level is reset for the same reason.
    """
    yield
    root = logging.getLogger()
    for handler in list(root.handlers):
        if isinstance(handler, _EngramStderrHandler):
            root.removeHandler(handler)
    logging.getLogger("engram").setLevel(logging.NOTSET)


@pytest.fixture(autouse=True)
def _private_model_dir(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Point engram's model directory into ``tmp_path`` for every unit test.

    A test then never reads a model the developer downloaded, nor creates the real
    per-user model directory. The variable reaches child processes too. Integration
    tests keep the real directory, so a downloaded model is reused between runs.
    """
    if request.node.get_closest_marker("integration") is None:
        monkeypatch.setenv(MODEL_DIR_ENV, str(tmp_path / "engram-models"))


@pytest.fixture
def user_config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point HOME and the per-user config paths into ``tmp_path``; return that HOME.

    No test that loads config in-process can then read a real per-user config or identity.
    """
    home = tmp_path / "home"
    user_dir = home / ".config" / "engram"
    monkeypatch.setattr(loader_module, "_USER_CONFIG_DIR", user_dir)
    monkeypatch.setattr(loader_module, "_USER_CONFIG_FILE", user_dir / "config.yaml")
    monkeypatch.setattr(loader_module, "_DEVKIT_IDENTITY_PATH", home / "devkit" / "identity.json")
    monkeypatch.setenv("HOME", str(home))
    return home


def write_harvest_report(
    index_dir: Path, *, pending: int, duplicates: int = 0, vault: str = "primary"
) -> Path:
    """A report for ``vault``: ``pending`` proposals to review, ``duplicates`` needing none."""
    proposals = [
        Proposal(
            proposal_id=f"{index:016x}",
            prefix="Lesson",
            content=f"[Lesson] harvested item {index}",
            portability="sensitive",
            kind="marked",
            session_id="s-1",
            message_id=f"m-{index}",
            timestamp=None,
            transcript="session.jsonl",
            duplicate_of=HARVEST_DUPLICATE_OF if index >= pending else None,
        )
        for index in range(pending + duplicates)
    ]
    created = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
    report = HarvestReport(
        report_id=new_report_id(created),
        created_at=created,
        vault=vault,
        sources=["session.jsonl"],
        proposals=proposals,
        skipped_lines=0,
    )
    return write_report(report, index_dir=index_dir)
