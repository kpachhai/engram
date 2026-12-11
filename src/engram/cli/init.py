"""``engram init <path>`` - scaffold a fresh vault directory.

Creates the on-disk skeleton a vault needs:

* ``<path>/thoughts/<prefix-dir>/`` for each canonical prefix
* ``<path>/.indexes/`` for the SQLite + sqlite-vec index files
* ``<path>/engram.config.yaml`` with starter values
* ``<path>/.gitignore`` ignoring ``.indexes/``, ``*.tmp``, swap files, ``.DS_Store``
* ``<path>/README.md`` stub
* ``~/.config/engram/config.yaml`` mounting the new vault as ``primary``, only when that
  file does not exist yet (an existing file is left unchanged and the entry to add is
  printed instead; ``--no-user-config`` skips this step)

Refuses to overwrite an existing vault (any of the above already present).
"""

from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import NoReturn

import typer
from ruamel.yaml import YAML

from engram.config.loader import ensure_user_config_dir, user_config_file
from engram.errors import VaultError
from engram.models.frontmatter import CANONICAL_PREFIXES
from engram.utils.atomic_write import atomic_write_text
from engram.utils.file_naming import derive_prefix_dirname

_log = logging.getLogger("engram.cli.init")


_GITIGNORE_BODY = """\
# engram-managed; do not commit the regenerable index or transient files.
.indexes/
*.sqlite
*.sqlite-wal
*.sqlite-shm
*.tmp
*.swp
*.swo
.DS_Store
# Per-vault identity is machine-local (cross-vault contamination guard).
.engram/identity.local
"""

_README_STUB = """\
# Engram Vault

This directory is an engram vault: markdown thoughts under `thoughts/`,
a regenerable SQLite + sqlite-vec index under `.indexes/`.

* `engram serve` to run the MCP server
* `engram doctor` to verify health
* `engram reindex` to rebuild the index from markdown

The markdown files ARE the source of truth. The `.indexes/` directory
is regenerable from them via `engram reindex --full`.
"""


def _starter_config(vault_name: str) -> str:
    return f"""\
{_dump_yaml({"vault_name": vault_name})}thoughts_dir: ./thoughts
index_dir: ./.indexes
embedding_model: BAAI/bge-small-en-v1.5
sync:
  auto_pull_on_startup: true
  auto_commit_on_capture: true
  auto_push_on_capture: false
  git_remote: origin
  git_branch: main
"""


_USER_CONFIG_HEADER = (
    "# Written by engram init. The vaults this machine mounts; see docs/QUICKSTART.md.\n"
)


def _dump_yaml(data: object) -> str:
    """``data`` as block-style YAML, each scalar on its key's line and quoted where needed."""
    yaml = YAML(typ="safe", pure=True)
    yaml.default_flow_style = False
    yaml.width = 4096
    buffer = io.StringIO()
    yaml.dump(data, buffer)
    return buffer.getvalue()


def _vault_entry_yaml(vault_path: Path, vault_name: str) -> str:
    """Return the ``vaults:`` YAML that mounts ``vault_path`` as the primary vault."""
    entry = {"name": vault_name, "path": str(vault_path), "role": "primary"}
    return _dump_yaml({"vaults": [entry]})


def _vault_item_yaml(vault_path: Path, vault_name: str) -> str:
    """Return one ``vaults`` list item, indented to paste under an existing ``vaults:`` key."""
    entry = {"name": vault_name, "path": str(vault_path), "role": "primary"}
    return "".join(f"  {line}\n" for line in _dump_yaml([entry]).splitlines())


def _report_unwritable(vault_path: Path, config_file: Path, entry: str, exc: OSError) -> NoReturn:
    """Say the vault exists but the per-user config could not be written; exit 1."""
    typer.echo(
        f"engram init: the vault was created at {vault_path}, but {config_file} could not "
        f"be written: {exc}. Add this entry under vaults: yourself:",
        err=True,
    )
    typer.echo(entry, nl=False, err=True)
    raise typer.Exit(1) from exc


def _write_user_config(vault_path: Path, vault_name: str) -> None:
    """Mount the new vault in the per-user config, or say how to when that is not possible."""
    config_file = user_config_file()
    entry = _vault_entry_yaml(vault_path, vault_name)
    try:
        exists = config_file.exists()
    except OSError as exc:
        _report_unwritable(vault_path, config_file, entry, exc)
    if exists:
        typer.echo(
            f"{config_file} already exists and was left unchanged. To mount this vault, add "
            "this item to its vaults: list (only one vault may be primary; if another already "
            "is, change role: primary to role: read-only):"
        )
        typer.echo(_vault_item_yaml(vault_path, vault_name), nl=False)
        return
    try:
        ensure_user_config_dir()
        atomic_write_text(config_file, _USER_CONFIG_HEADER + entry)
    except OSError as exc:
        _report_unwritable(vault_path, config_file, entry, exc)
    typer.echo(f"Wrote {config_file} mounting this vault as primary.")
    typer.echo("Next: run `engram doctor --download-model`.")


def _create_vault(vault_path: Path, *, vault_name: str | None = None) -> None:
    """Build the vault skeleton at ``vault_path``."""
    if any((vault_path / sub).exists() for sub in ("thoughts", ".indexes", "engram.config.yaml")):
        msg = (
            f"vault path {vault_path} already contains engram artifacts; "
            "refusing to overwrite. Move or delete the existing vault first."
        )
        raise VaultError(msg)

    vault_path.mkdir(parents=True, exist_ok=True)
    thoughts_dir = vault_path / "thoughts"
    thoughts_dir.mkdir()
    (vault_path / ".indexes").mkdir()

    for prefix in CANONICAL_PREFIXES:
        (thoughts_dir / derive_prefix_dirname(prefix)).mkdir(parents=True, exist_ok=True)

    resolved_name = vault_name or vault_path.name or "default"
    (vault_path / "engram.config.yaml").write_text(_starter_config(resolved_name), encoding="utf-8")
    (vault_path / ".gitignore").write_text(_GITIGNORE_BODY, encoding="utf-8")
    (vault_path / "README.md").write_text(_README_STUB, encoding="utf-8")


def register(app: typer.Typer) -> None:
    """Attach the ``init`` subcommand to a typer app."""

    @app.command(name="init")
    def init_cmd(
        path: Path = typer.Argument(  # noqa: B008
            ...,
            help="Directory to scaffold as a new engram vault.",
        ),
        vault_name: str | None = typer.Option(
            None,
            "--vault-name",
            help="Name to record in engram.config.yaml; defaults to the directory name.",
        ),
        no_user_config: bool = typer.Option(
            False,
            "--no-user-config",
            help="Only scaffold the vault; leave the per-user config alone.",
        ),
    ) -> None:
        """Scaffold a fresh engram vault at PATH."""
        path = path.expanduser().resolve()
        try:
            _create_vault(path, vault_name=vault_name)
        except VaultError as exc:
            typer.secho(f"engram init failed: {exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(2) from exc
        typer.echo(f"engram vault initialized at {path}")
        if no_user_config:
            typer.echo(
                "Next: configure ~/.config/engram/config.yaml to mount it, "
                "then run `engram doctor`."
            )
            return
        _write_user_config(path, vault_name or path.name or "default")


__all__ = ["register"]
