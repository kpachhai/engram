"""Anthropic's client-side memory tool (``memory_20250818``), served from a vault.

A program that calls the Messages API can declare a tool of type ``memory_20250818``
named ``memory``. The model then asks for file operations under ``/memories`` (view,
create, str_replace, insert, delete, rename) and the program runs them and sends back
a ``tool_result``. :class:`MemoryToolHandler` runs them against a vault through
:mod:`engram.memfiles`, so what the model writes lands as thoughts that engram searches,
briefs from and syncs like any other.

This module imports no SDK. A command reaches it as a mapping (the ``input`` of the
model's ``tool_use`` block) or as any object with ``model_dump()``, such as the command
objects the SDK's abstract memory tool hands its methods; a string comes back, ready to
be the ``tool_result`` content. Use :meth:`MemoryToolHandler.result` instead when the
caller wants to set ``is_error`` on that result.

Opening a vault directly takes its lock-free path, like ``engram import``: it refuses
while ``engram serve`` or the daemon holds the vault, because two writers would race.
A program running beside a live server reaches the same files through the server's
``memory_files`` MCP tool instead, once ``mcp.serve_memory_files: true`` turns it on.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol

from engram.memfiles import COMMANDS, CommandResult, MemoryFileStore, aexecute, execute

if TYPE_CHECKING:
    from engram.embedding.protocol import EmbeddingProvider
    from engram.models.frontmatter import Portability
    from engram.storage.facade import VaultStorage

__all__ = [
    "COMMAND_NAMES",
    "TOOL_DEFINITION",
    "TOOL_NAME",
    "TOOL_TYPE",
    "MemoryToolHandler",
    "VaultBusyError",
]

#: The tool type a request declares to enable the memory tool.
TOOL_TYPE: Final[str] = "memory_20250818"
#: The name the API requires for it.
TOOL_NAME: Final[str] = "memory"
#: The entry for a request's ``tools`` list; read-only, so pass ``dict(TOOL_DEFINITION)``.
TOOL_DEFINITION: Final[Mapping[str, str]] = MappingProxyType({"type": TOOL_TYPE, "name": TOOL_NAME})


class VaultBusyError(Exception):
    """The vault is held by a running ``engram serve`` or daemon."""


class _Dumpable(Protocol):
    def model_dump(self, **kwargs: Any) -> Mapping[str, Any]: ...


def _as_params(command: Mapping[str, Any] | _Dumpable, name: str | None) -> dict[str, Any]:
    """Turn a command into the plain mapping :func:`engram.memfiles.execute` reads."""
    if isinstance(command, Mapping):
        params = {key: value for key, value in command.items() if value is not None}
    elif callable(getattr(command, "model_dump", None)):
        params = dict(command.model_dump(exclude_none=True))
    else:
        raise TypeError(
            f"a memory tool command is a mapping or has model_dump(); got {type(command).__name__}"
        )
    if name is not None:
        params["command"] = name
    return params


class MemoryToolHandler:
    """Runs memory tool commands against one vault's memory files.

    Args:
        storage: the open vault. A read-only vault answers ``view`` and refuses changes.
        embedder: the on-device embedder, or None to store files with embeddings pending
            until ``engram doctor --repair``.
        portability: the tier a new file is captured under.
        withhold_bodies_for: the tiers whose text is never returned; pass the vault's
            ``mcp.withhold_bodies_for`` so the model sees what an MCP client would.
    """

    def __init__(
        self,
        storage: VaultStorage,
        *,
        embedder: EmbeddingProvider | None = None,
        portability: Portability = "sensitive",
        withhold_bodies_for: Collection[str] = ("block",),
    ) -> None:
        """Wrap ``storage``; see the class docstring."""
        self._store = MemoryFileStore(
            storage,
            embedder=embedder,
            portability=portability,
            withhold_bodies_for=withhold_bodies_for,
        )

    # === the tool_use input as a whole ===

    def result(self, tool_input: Mapping[str, Any] | _Dumpable) -> CommandResult:
        """Run one command and return its text and whether it is an error."""
        return execute(self._store, _as_params(tool_input, None))

    async def aresult(self, tool_input: Mapping[str, Any] | _Dumpable) -> CommandResult:
        """:meth:`result` for an event loop."""
        return await aexecute(self._store, _as_params(tool_input, None))

    def execute(self, tool_input: Mapping[str, Any] | _Dumpable) -> str:
        """Run one command and return the text to send back as the ``tool_result``."""
        return self.result(tool_input).text

    async def aexecute(self, tool_input: Mapping[str, Any] | _Dumpable) -> str:
        """:meth:`execute` for an event loop."""
        return (await self.aresult(tool_input)).text

    # === one method per command, the shape the SDK's abstract memory tool calls ===

    def _run(self, name: str, command: Mapping[str, Any] | _Dumpable) -> str:
        return execute(self._store, _as_params(command, name)).text

    def view(self, command: Mapping[str, Any] | _Dumpable) -> str:
        """List a directory or show a file, numbered by line."""
        return self._run("view", command)

    def create(self, command: Mapping[str, Any] | _Dumpable) -> str:
        """Create a file, or overwrite one."""
        return self._run("create", command)

    def str_replace(self, command: Mapping[str, Any] | _Dumpable) -> str:
        """Replace text that occurs exactly once in a file."""
        return self._run("str_replace", command)

    def insert(self, command: Mapping[str, Any] | _Dumpable) -> str:
        """Insert text after a line number."""
        return self._run("insert", command)

    def delete(self, command: Mapping[str, Any] | _Dumpable) -> str:
        """Delete a file or a directory with everything under it."""
        return self._run("delete", command)

    def rename(self, command: Mapping[str, Any] | _Dumpable) -> str:
        """Move a file or directory to a new path."""
        return self._run("rename", command)

    # === opening a vault ===

    @classmethod
    @contextmanager
    def open(
        cls,
        vault: str | None = None,
        *,
        portability: Portability = "sensitive",
        embedder: EmbeddingProvider | None = None,
    ) -> Iterator[MemoryToolHandler]:
        """Open a vault from the per-user config for the length of a ``with`` block.

        Resolves ``vault`` (the primary when None) as the CLI does, refuses with
        :class:`VaultBusyError` while a server holds it, serves a vault mounted
        ``role: read-only`` read-only, and withholds the tiers the vault's config names.
        ``embedder`` defaults to the vault's configured on-device model.
        """
        from engram.config.loader import _load_user_config_if_present, load_config
        from engram.storage.facade import VaultStorage
        from engram.utils.lock import serve_lock_metadata

        config = load_config(vault_name=vault)
        held = serve_lock_metadata(config.vault_path)
        if held is not None:
            raise VaultBusyError(
                f"vault {config.vault_name!r} is held by a running engram server "
                f"(pid={held.get('pid', '?')}). Use its memory_files MCP tool "
                "(`mcp.serve_memory_files: true`), or stop it with `engram daemon stop` and "
                "retry."
            )
        if embedder is None:
            from engram.embedding.fastembed import FastEmbedProvider

            embedder = FastEmbedProvider(model_name=config.embedding_model)
        storage = VaultStorage(
            thoughts_dir=config.thoughts_dir,
            index_db_path=config.index_dir / "engram.db",
            embedding_dim=embedder.dimension,
            embedding_model_name=config.embedding_model,
            vault_name=config.vault_name,
            vault_root=config.vault_path,
        )
        try:
            user_config = _load_user_config_if_present()
            if vault is not None and user_config is not None:
                read_only = any(
                    mount.name == vault and mount.role == "read-only"
                    for mount in user_config.vaults
                )
                if read_only:
                    storage.set_read_only_role(read_only=True)
            yield cls(
                storage,
                embedder=embedder,
                portability=portability,
                withhold_bodies_for=tuple(config.mcp.withhold_bodies_for),
            )
        finally:
            storage.close()


#: Kept beside the handler so a caller can check a command name before running it.
COMMAND_NAMES: Final[tuple[str, ...]] = COMMANDS
