"""Collection doctor check (ADR 014).

One row, ``collection_indexes``, over every configured collection. It reads each index
read-only through the same status ``search_collections`` reports, and never indexes or
walks a folder, so it costs a file open per collection. With no collection configured it
adds no row: a SKIP there would make ``engram doctor --strict`` fail for everyone who never
configured one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from engram.collections import collection_root, collection_status
from engram.config.models import paths_overlap
from engram.diagnostics.check_codes import COLLECTION_INDEXES
from engram.diagnostics.doctor import CheckStatus

if TYPE_CHECKING:
    from pathlib import Path

    from engram.config.models import CollectionConfig, EffectiveConfig
    from engram.diagnostics.doctor import DoctorReport


def _state(collection: CollectionConfig, vaults: list[Path]) -> tuple[CheckStatus, str]:
    """One collection's status and a short phrase saying why."""
    for vault in vaults:
        if paths_overlap(collection.path, vault):
            return CheckStatus.FAIL, f"overlaps the vault at {vault}"
    if not collection_root(collection).is_dir():
        return CheckStatus.WARN, f"{collection.path} is not a directory"
    status = collection_status(collection, vault_paths=vaults)
    if status.problem is not None:
        return CheckStatus.WARN, status.problem
    indexed = status.indexed_at.isoformat() if status.indexed_at else "unknown"
    return CheckStatus.OK, f"{status.files} files, {status.chunks} chunks, indexed {indexed}"


def check_collection_indexes(report: DoctorReport, config: EffectiveConfig) -> None:
    """Add the ``collection_indexes`` row, or nothing when no collection is configured."""
    if not config.collections:
        return
    vaults = [config.vault_path, *config.listed_vault_paths]
    states = [(c.name, *_state(c, vaults)) for c in config.collections]
    failing = [name for name, status, _ in states if status is CheckStatus.FAIL]
    warning = [name for name, status, _ in states if status is CheckStatus.WARN]
    detail = "; ".join(f"{name}: {why}" for name, _, why in states)
    total = len(states)
    if failing:
        report.add(
            COLLECTION_INDEXES,
            CheckStatus.FAIL,
            f"{len(failing)} of {total} collection(s) overlap a vault and are never "
            f"searched: {', '.join(failing)}; move the collection or the vault",
            detail=detail,
        )
    elif warning:
        report.add(
            COLLECTION_INDEXES,
            CheckStatus.WARN,
            f"{len(warning)} of {total} collection(s) cannot be searched yet: "
            f"{', '.join(warning)}; run `engram collections index`",
            detail=detail,
        )
    else:
        report.add(
            COLLECTION_INDEXES,
            CheckStatus.OK,
            f"{total} collection(s) indexed and searchable",
            detail=detail,
        )


__all__ = ["check_collection_indexes"]
