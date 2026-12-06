r"""A path-addressed text-file store over a vault, and the command set that drives it.

Each memory file is one thought: ``source: memory-file``, its path as the ``legacy_id``,
its text as the body, verbatim. Directories are not stored; a directory exists while a
file sits under it, as in a key-value store whose keys look like paths. That keeps every
file a plain markdown thought that search, briefs, consolidation and git sync already
handle, and keeps markdown the source of truth: reindexing the vault rebuilds the store.

Every path sits under ``/memories``. A path is normalised before use (``a/./b`` and
``a//b`` become ``a/b``), and one that would leave ``/memories`` is refused. Line endings
are stored as ``\n`` and a file ends with a newline, as every thought file does.

The commands are ``view``, ``create``, ``str_replace``, ``insert``, ``delete`` and
``rename``. :func:`execute` takes a client's tool input as a mapping and returns a
:class:`CommandResult`: text for the model, and whether it is an error. A refusal is a
result, never an exception, because the model reads the text and tries again.

Portability is the vault's own: files are captured ``sensitive`` unless the store is
built with another tier. A file whose tier the caller withholds (``withhold_bodies_for``)
can be listed, renamed, overwritten and deleted, but its text is never returned, and the
two edits that read it (``str_replace``, ``insert``) are refused, since their errors would
answer questions about the text.

Should two thoughts carry one path (two machines each created it before a sync), the
earliest is the file; ``delete`` and ``rename`` act on both, so neither comes back.

engram calls no model here. The embedder is the on-device one, and a file it cannot embed
is stored with its embedding pending for ``engram doctor --repair``.
"""

from __future__ import annotations

import logging
import posixpath
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from engram.embedding.protocol import EmbeddingProvider
from engram.errors import VaultError, VaultReadOnlyError
from engram.models.frontmatter import Portability
from engram.models.thought import Thought, is_withheld
from engram.storage.facade import CAPTURE_LIMIT_BYTES, VaultStorage
from engram.utils.fingerprint import compute_fingerprint

_log = logging.getLogger("engram.memfiles")

#: The directory every memory file sits under.
ROOT: Final[str] = "/memories"

#: The ``source`` every memory file carries; with ``legacy_id`` (its path) it names one.
SOURCE: Final[str] = "memory-file"

#: The tag every memory file carries.
TAG: Final[str] = "memory-file"

#: The prefix a memory file is captured under.
PREFIX: Final[str] = "Note"

#: The commands :func:`execute` accepts, in the order a help text lists them.
COMMANDS: Final[tuple[str, ...]] = ("view", "create", "str_replace", "insert", "delete", "rename")

#: The longest path accepted, in characters.
MAX_PATH_CHARS: Final[int] = 1024

_RACE_MESSAGE: Final[str] = "The file kept changing while it was being written; try again."


class MemoryFileError(Exception):
    """A command refused; the message is written for the model to read and act on."""


@dataclass(frozen=True)
class CommandResult:
    """What a command returns: ``text`` for the model, and whether it reports an error."""

    text: str
    is_error: bool = False


@dataclass(frozen=True)
class _Write:
    """A write a command has checked and not yet made: text to embed, then store.

    ``thought_id`` and ``fingerprint`` name the file as it was when the command read it;
    None means a new file at ``path``. The write is made only if that still holds, so a
    change that lands while the text is being embedded is never overwritten.
    """

    path: str
    text: str
    message: str
    thought_id: UUID | None = None
    fingerprint: str | None = None


#: How many times a write is replanned when the file changed while it was embedded.
_ATTEMPTS: Final[int] = 3


def normalise_path(path: object, *, name: str = "path") -> str:
    """Return ``path`` normalised, or raise :class:`MemoryFileError` if it is not usable.

    The path must be a string that starts with ``/memories``, and must stay under it once
    ``.`` and ``..`` segments and repeated slashes are resolved.
    """
    if not isinstance(path, str) or not path:
        msg = f"Missing required parameter: {name}"
        raise MemoryFileError(msg)
    if "\x00" in path or len(path) > MAX_PATH_CHARS:
        msg = f"Invalid path: {name} must be at most {MAX_PATH_CHARS} characters, with no NUL"
        raise MemoryFileError(msg)
    if path != ROOT and not path.startswith(ROOT + "/"):
        msg = (
            f"Path must start with {ROOT}, got: {path}. "
            f"All memory operations must be confined to the {ROOT} directory."
        )
        raise MemoryFileError(msg)
    normal = posixpath.normpath(path)
    if normal != ROOT and not normal.startswith(ROOT + "/"):
        msg = (
            f"Path '{path}' would escape {ROOT} directory. "
            "Directory traversal attempts are not allowed."
        )
        raise MemoryFileError(msg)
    return normal


def _is_under(path: str, directory: str) -> bool:
    return path.startswith(directory.rstrip("/") + "/")


def _ancestors(path: str) -> list[str]:
    """Every directory above ``path`` and below ``/memories``, nearest last."""
    parts = path[len(ROOT) + 1 :].split("/")[:-1]
    return [ROOT + "/" + "/".join(parts[: i + 1]) for i in range(len(parts))]


class MemoryFileStore:
    """The memory files of one vault.

    Args:
        storage: the vault. A read-only vault serves ``view`` and refuses every change.
        embedder: the on-device embedder, or None to store files with embeddings pending.
        portability: the tier a new file is captured under.
        withhold_bodies_for: the tiers whose text this store never returns, as the
            caller's ``mcp.withhold_bodies_for`` lists them.
    """

    def __init__(
        self,
        storage: VaultStorage,
        *,
        embedder: EmbeddingProvider | None = None,
        portability: Portability = "sensitive",
        withhold_bodies_for: Collection[str] = (),
    ) -> None:
        """Serve the memory files of ``storage``; see the class docstring."""
        self._storage = storage
        self._embedder = embedder
        self._portability: Portability = portability
        self._withheld = tuple(withhold_bodies_for)

    # === lookup ===

    def _files(self) -> dict[str, list[UUID]]:
        """Every memory file's path, with the ids that carry it, earliest first."""
        rows = self._storage.conn.execute(
            "SELECT legacy_id, id FROM thoughts WHERE source = ? AND legacy_id IS NOT NULL "
            "ORDER BY created_at, id",
            (SOURCE,),
        ).fetchall()
        files: dict[str, list[UUID]] = {}
        for legacy_id, thought_id in rows:
            path = str(legacy_id)
            if path.startswith(ROOT + "/"):
                files.setdefault(path, []).append(UUID(str(thought_id)))
        return files

    @staticmethod
    def _is_dir(path: str, files: Mapping[str, object]) -> bool:
        return path == ROOT or any(_is_under(other, path) for other in files)

    def _thought(self, path: str, files: Mapping[str, list[UUID]]) -> Thought:
        ids = files.get(path)
        thought = self._storage.get_by_id(ids[0]) if ids else None
        if thought is None:
            msg = f"File not found: {path}"
            raise MemoryFileError(msg)
        return thought

    def _readable(self, path: str, thought: Thought) -> str:
        if is_withheld(thought.portability, self._withheld):
            msg = (
                f"{path} is withheld: its portability is {thought.portability}, whose text "
                "this server does not return. Read or edit it in the vault itself."
            )
            raise MemoryFileError(msg)
        return thought.content

    def _embed(self, text: str) -> list[float] | None:
        if self._embedder is None:
            return None
        try:
            return list(self._embedder.embed(text))
        except Exception as exc:  # a failed embed leaves the file pending
            self._embed_failed(exc)
            return None

    async def _aembed(self, text: str) -> list[float] | None:
        if self._embedder is None:
            return None
        try:
            return list(await self._embedder.aembed(text))
        except Exception as exc:  # a failed embed leaves the file pending
            self._embed_failed(exc)
            return None

    def _embed_failed(self, exc: Exception) -> None:
        _log.warning("memory file embedding failed; storing it pending. error=%s", exc)
        self._embedder = None

    @staticmethod
    def _check_size(text: str) -> None:
        size = len(text.encode("utf-8"))
        if size > CAPTURE_LIMIT_BYTES:
            msg = (
                f"File too large: {size} bytes exceeds the {CAPTURE_LIMIT_BYTES}-byte limit "
                "for one memory file. Split it into several files."
            )
            raise MemoryFileError(msg)

    def _update(self, thought: Thought, path: str, text: str, message: str) -> _Write:
        self._check_size(text)
        return _Write(path, text, message, thought.id, thought.fingerprint)

    def _apply(self, write: _Write, embedding: list[float] | None) -> bool:
        """Make ``write`` if the file is still as it was read; False if it is not."""
        if write.thought_id is None:
            files = self._files()
            if write.path in files or self._is_dir(write.path, files):
                return False
            self._storage.capture(
                content=write.text,
                prefix=PREFIX,
                portability=self._portability,
                source=SOURCE,
                tags=[TAG],
                legacy_id=write.path,
                embedding=embedding,
            )
            return True
        current = self._storage.get_by_id(write.thought_id)
        if (
            current is None
            or current.legacy_id != write.path
            or current.fingerprint != write.fingerprint
        ):
            return False
        return self._storage.update_body(
            write.thought_id, new_content=write.text, embedding=embedding
        )

    def run(self, plan: Callable[[], str | _Write]) -> str:
        """Carry out a planned command, embedding on this thread."""
        for _ in range(_ATTEMPTS):
            step = plan()
            if isinstance(step, str):
                return step
            if self._apply(step, self._embed(step.text)):
                return step.message
        raise MemoryFileError(_RACE_MESSAGE)

    async def arun(self, plan: Callable[[], str | _Write]) -> str:
        """Carry out a planned command, embedding without blocking the event loop.

        Reads and writes stay on the calling thread, since the vault's database is bound
        to it; only the embedding is awaited, and the write is made only if the file did
        not change meanwhile.
        """
        for _ in range(_ATTEMPTS):
            step = plan()
            if isinstance(step, str):
                return step
            if self._apply(step, await self._aembed(step.text)):
                return step.message
        raise MemoryFileError(_RACE_MESSAGE)

    # === commands ===

    def view(self, path: str, view_range: tuple[int, int] | None = None) -> str:
        """List a directory's entries, or return a file's lines numbered from 1."""
        files = self._files()
        if path in files:
            text = self._readable(path, self._thought(path, files))
            lines = text.splitlines()
            start = 1
            if view_range is not None:
                start, end = view_range
                if start < 1 or (end != -1 and end < start):
                    msg = (
                        f"Invalid view_range {list(view_range)}: give [start, end], 1-based "
                        "and inclusive, with end -1 for the end of the file"
                    )
                    raise MemoryFileError(msg)
                lines = lines[start - 1 : None if end == -1 else end]
            return "\n".join(f"{number:4d}: {line}" for number, line in enumerate(lines, start))
        if not self._is_dir(path, files):
            msg = f"Path not found: {path}"
            raise MemoryFileError(msg)
        entries: set[str] = set()
        for other in files:
            if not _is_under(other, path):
                continue
            rest = other[len(path.rstrip("/")) + 1 :]
            head, _, tail = rest.partition("/")
            if not head.startswith("."):
                entries.add(head + "/" if tail else head)
        if not entries:
            return f"Directory: {path}\n(empty)"
        return "\n".join([f"Directory: {path}", *(f"- {entry}" for entry in sorted(entries))])

    def create(self, path: str, file_text: str) -> str:
        """Write a file, replacing it if it exists. Directories above it need not exist."""
        return self.run(lambda: self.plan_create(path, file_text))

    def str_replace(self, path: str, old_str: str, new_str: str) -> str:
        """Replace the one occurrence of ``old_str`` in a file with ``new_str``."""
        return self.run(lambda: self.plan_str_replace(path, old_str, new_str))

    def insert(self, path: str, insert_line: int, insert_text: str) -> str:
        """Insert ``insert_text`` after line ``insert_line``; 0 puts it first."""
        return self.run(lambda: self.plan_insert(path, insert_line, insert_text))

    def plan_create(self, path: str, file_text: str) -> str | _Write:
        """Check a ``create`` and return the write it needs, or its answer if none."""
        message = f"File created successfully at {path}"
        if path == ROOT:
            msg = f"Cannot create a file at {ROOT} itself; give a path under it"
            raise MemoryFileError(msg)
        files = self._files()
        if path not in files and self._is_dir(path, files):
            msg = f"Cannot create {path}: it is a directory"
            raise MemoryFileError(msg)
        for ancestor in _ancestors(path):
            if ancestor in files:
                msg = f"Cannot create {path}: {ancestor} is a file"
                raise MemoryFileError(msg)
        self._check_size(file_text)
        if path not in files:
            return _Write(path, file_text, message)
        thought = self._thought(path, files)
        if compute_fingerprint(file_text) == thought.fingerprint:
            return message
        return self._update(thought, path, file_text, message)

    def plan_str_replace(self, path: str, old_str: str, new_str: str) -> _Write:
        """Check a ``str_replace`` and return the write it needs."""
        if not old_str:
            msg = "old_str must not be empty"
            raise MemoryFileError(msg)
        thought = self._thought(path, self._files())
        text = self._readable(path, thought)
        count = text.count(old_str)
        if count == 0:
            msg = f"String not found in {path}. The exact text must exist in the file."
            raise MemoryFileError(msg)
        if count > 1:
            msg = (
                f"String appears {count} times in {path}. "
                "The string must be unique. Use more specific context."
            )
            raise MemoryFileError(msg)
        return self._update(
            thought,
            path,
            text.replace(old_str, new_str, 1),
            f"File {path} has been edited successfully",
        )

    def plan_insert(self, path: str, insert_line: int, insert_text: str) -> _Write:
        """Check an ``insert`` and return the write it needs."""
        thought = self._thought(path, self._files())
        lines = self._readable(path, thought).splitlines()
        if insert_line < 0 or insert_line > len(lines):
            msg = f"Invalid insert_line {insert_line}. Must be between 0 and {len(lines)}"
            raise MemoryFileError(msg)
        lines.insert(insert_line, insert_text.rstrip("\n"))
        return self._update(
            thought,
            path,
            "\n".join(lines) + "\n",
            f"Text inserted at line {insert_line} in {path}",
        )

    def delete(self, path: str) -> str:
        """Delete a file, or a directory and every file under it."""
        if path == ROOT:
            msg = f"Cannot delete the {ROOT} directory itself"
            raise MemoryFileError(msg)
        files = self._files()
        if path in files:
            for thought_id in files[path]:
                self._storage.delete(thought_id, source=SOURCE)
            return f"File deleted: {path}"
        under = [ids for other, ids in files.items() if _is_under(other, path)]
        if not under:
            msg = f"Path not found: {path}"
            raise MemoryFileError(msg)
        for ids in under:
            for thought_id in ids:
                self._storage.delete(thought_id, source=SOURCE)
        return f"Directory deleted: {path}"

    def rename(self, old_path: str, new_path: str) -> str:
        """Move a file or a directory. The destination must not exist."""
        if old_path == ROOT:
            msg = f"Cannot rename the {ROOT} directory itself"
            raise MemoryFileError(msg)
        files = self._files()
        is_file = old_path in files
        if not is_file and not self._is_dir(old_path, files):
            msg = f"Source path not found: {old_path}"
            raise MemoryFileError(msg)
        if new_path in files or self._is_dir(new_path, files):
            msg = (
                f"Destination already exists: {new_path}. "
                "Cannot overwrite existing files/directories."
            )
            raise MemoryFileError(msg)
        if _is_under(new_path, old_path):
            msg = f"Cannot move {old_path} into itself"
            raise MemoryFileError(msg)
        for ancestor in _ancestors(new_path):
            if ancestor in files and ancestor != old_path:
                msg = f"Cannot move to {new_path}: {ancestor} is a file"
                raise MemoryFileError(msg)
        moves = (
            [(old_path, new_path)]
            if is_file
            else [
                (other, new_path + other[len(old_path) :])
                for other in files
                if _is_under(other, old_path)
            ]
        )
        for source_path, target_path in moves:
            for thought_id in files[source_path]:
                self._storage.update_metadata(thought_id, legacy_id=target_path)
        return f"Renamed {old_path} to {new_path}"


# === dispatch ===


def _text(params: Mapping[str, Any], name: str, *, required: bool = True) -> str:
    value = params.get(name)
    if value is None:
        if required:
            msg = f"Missing required parameter: {name}"
            raise MemoryFileError(msg)
        return ""
    if not isinstance(value, str):
        msg = f"Parameter {name} must be a string"
        raise MemoryFileError(msg)
    return value


def _integer(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"Parameter {name} must be an integer"
        raise MemoryFileError(msg)
    return value


def _view_range(value: object) -> tuple[int, int] | None:
    if value is None:
        return None
    if not isinstance(value, list | tuple) or len(value) != 2:
        msg = "Parameter view_range must be a list of two integers, [start, end]"
        raise MemoryFileError(msg)
    return _integer(value[0], "view_range"), _integer(value[1], "view_range")


def _plan(store: MemoryFileStore, params: Mapping[str, Any]) -> Callable[[], str | _Write]:
    """Check ``params`` and return the command as a plan :meth:`MemoryFileStore.run` takes.

    Arguments are checked here, once; the plan reads the vault each time it runs.
    """
    command = params.get("command")
    if command not in COMMANDS:
        msg = f"Unknown command: '{command}'. Valid commands are: {', '.join(COMMANDS)}"
        raise MemoryFileError(msg)
    if command == "rename":
        old_path = normalise_path(params.get("old_path"), name="old_path")
        new_path = normalise_path(params.get("new_path"), name="new_path")
        return lambda: store.rename(old_path, new_path)
    path = normalise_path(params.get("path"))
    if command == "view":
        view_range = _view_range(params.get("view_range"))
        return lambda: store.view(path, view_range)
    if command == "create":
        file_text = _text(params, "file_text")
        return lambda: store.plan_create(path, file_text)
    if command == "str_replace":
        old_str = _text(params, "old_str")
        new_str = _text(params, "new_str", required=False)
        return lambda: store.plan_str_replace(path, old_str, new_str)
    if command == "insert":
        if params.get("insert_line") is None:
            msg = "Missing required parameter: insert_line"
            raise MemoryFileError(msg)
        insert_line = _integer(params["insert_line"], "insert_line")
        insert_text = _text(params, "insert_text")
        return lambda: store.plan_insert(path, insert_line, insert_text)
    return lambda: store.delete(path)


def _refusal(exc: Exception) -> CommandResult:
    if isinstance(exc, VaultReadOnlyError):
        return CommandResult(
            "This vault is read-only, so its memory files cannot be changed here.",
            is_error=True,
        )
    return CommandResult(str(exc), is_error=True)


def execute(store: MemoryFileStore, params: Mapping[str, Any]) -> CommandResult:
    """Run one command from a client's tool input and return what the model should read.

    ``params`` holds ``command`` and that command's arguments: ``path``, ``view_range``,
    ``file_text``, ``old_str``, ``new_str``, ``insert_line``, ``insert_text``,
    ``old_path``, ``new_path``. Keys a command does not use are ignored. A refusal, a
    read-only vault, or a file over the size limit comes back as an error result.
    """
    try:
        return CommandResult(store.run(_plan(store, params)))
    except (MemoryFileError, VaultError) as exc:
        return _refusal(exc)


async def aexecute(store: MemoryFileStore, params: Mapping[str, Any]) -> CommandResult:
    """:func:`execute` for an event loop: the embedding is awaited, not run inline."""
    try:
        return CommandResult(await store.arun(_plan(store, params)))
    except (MemoryFileError, VaultError) as exc:
        return _refusal(exc)
