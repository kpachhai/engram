r"""Markdown source-of-truth layer for engram.

A thought is stored as one markdown file with YAML frontmatter and a body. This
module is the read/write boundary between disk and the typed :class:`Thought`
model. Writes are atomic (via :mod:`engram.utils.atomic_write`); reads tolerate
schema drift by returning a structured :class:`FrontmatterDrift` list rather
than raising.

Two-parse design: PyYAML ``safe_load`` for Pydantic-validated read, ruamel.yaml
round-trip for write-side preservation of unknown extra fields. This avoids the
``CommentedMap`` versus ``dict`` mismatch when handing parsed YAML to Pydantic
strict-mode validators.

Body extraction notes:

* Frontmatter is delimited by ``---`` lines at the top of the file. The
  closing ``---`` marks the body start. Any subsequent ``---`` in the body
  is preserved as content.
* On write, line endings are normalized to LF; the body string from
  the Thought model is the canonical form.
* On read, file bytes are UTF-8 decoded; non-UTF-8 produces a drift entry.

All writes use atomic-rename and mode 0600 (owner-only).
"""

from __future__ import annotations

import enum
import io
import logging
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

from pydantic import ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from engram.models import Frontmatter, Thought, is_canonical_prefix
from engram.models.entities import ENTITIES_FIELD, parse_entities
from engram.models.frontmatter import RecordedLink, unique_links
from engram.models.provenance import (
    PROVENANCE_FIELDS,
    Provenance,
    parse_provenance,
    provenance_view,
)
from engram.utils.atomic_write import atomic_write_text

_log = logging.getLogger("engram.storage.markdown")

_FRONTMATTER_FENCE = "---"
_FRONTMATTER_FENCE_NL = "---\n"


class DriftReason(enum.StrEnum):
    """Categories of frontmatter schema drift surfaced on read."""

    NO_FRONTMATTER = "no_frontmatter"
    YAML_PARSE_ERROR = "yaml_parse_error"
    NOT_UTF8 = "not_utf8"
    MISSING_REQUIRED_FIELD = "missing_required_field"
    SCHEMA_VIOLATION = "schema_violation"
    UNKNOWN_PREFIX = "unknown_prefix"
    UNKNOWN_EXTRA_FIELD = "unknown_extra_field"
    DUPLICATE_ID = "duplicate_id"


@dataclass(frozen=True)
class FrontmatterDrift:
    """Single drift observation surfaced during a read attempt.

    The storage facade aggregates these for ``engram doctor`` reporting.
    """

    path: Path
    reason: DriftReason
    detail: str


_REQUIRED_FRONTMATTER_FIELDS = {
    "id",
    "prefix",
    "portability",
    "source",
    "created_at",
    "updated_at",
    "fingerprint",
}

_KNOWN_FRONTMATTER_FIELDS = _REQUIRED_FRONTMATTER_FIELDS | {
    "schema_version",
    "tags",
    "vault",
    "legacy_id",
    # GPG primary-fingerprint of capturing user (team-write vaults).
    "captured_by",
    # Consolidation provenance (archived originals + merged thoughts).
    "archived_at",
    "superseded_by",
    "supersedes",
    "consolidated_from",
    "consolidated_range",
    # Typed links to other thoughts (link_thoughts).
    "links",
    # Names of what the thought is about (engram.models.entities).
    "entities",
    # Provenance and freshness (engram.models.provenance).
    *PROVENANCE_FIELDS,
}


def split_frontmatter(content: str) -> tuple[str, str] | None:
    """Split a markdown file's text into (frontmatter_yaml, body).

    Returns ``None`` if the content does not begin with a ``---`` fence or the
    closing fence is missing. Body content may contain literal ``---`` lines;
    the splitter only consumes the FIRST closing ``---`` after the opening fence.
    """
    if not content.startswith(_FRONTMATTER_FENCE_NL):
        return None
    rest = content[len(_FRONTMATTER_FENCE_NL) :]
    end_idx = rest.find("\n" + _FRONTMATTER_FENCE_NL)
    if end_idx == -1:
        # Tolerate file ending exactly with "\n---" (no trailing newline).
        if rest.endswith("\n" + _FRONTMATTER_FENCE):
            return rest[: -(len(_FRONTMATTER_FENCE) + 1)], ""
        return None
    fm_yaml = rest[:end_idx]
    body = rest[end_idx + len(_FRONTMATTER_FENCE_NL) + 1 :]
    return fm_yaml, body


def _decode_file(path: Path) -> tuple[str | None, FrontmatterDrift | None]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        _log.warning("failed to read %s: %s", path, exc)
        return None, None
    try:
        return raw.decode("utf-8"), None
    except UnicodeDecodeError as exc:
        return None, FrontmatterDrift(
            path=path,
            reason=DriftReason.NOT_UTF8,
            detail=f"file is not valid UTF-8: {exc}",
        )


def _parse_frontmatter_yaml(
    fm_yaml: str, path: Path
) -> tuple[dict[str, Any] | None, FrontmatterDrift | None]:
    """Parse frontmatter YAML via safe_load semantics; never executes Python tags."""
    yaml_safe = YAML(typ="safe", pure=True)
    try:
        data = yaml_safe.load(io.StringIO(fm_yaml))
    except YAMLError as exc:
        return None, FrontmatterDrift(
            path=path,
            reason=DriftReason.YAML_PARSE_ERROR,
            detail=f"YAML parse failed: {exc}",
        )
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return None, FrontmatterDrift(
            path=path,
            reason=DriftReason.YAML_PARSE_ERROR,
            detail="frontmatter must be a YAML mapping",
        )
    return dict(data), None


def _classify_drift_from_validation_error(
    exc: ValidationError, path: Path
) -> list[FrontmatterDrift]:
    drifts: list[FrontmatterDrift] = []
    seen: set[tuple[str, str]] = set()
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc") or ())
        msg = err.get("msg", "validation failed")
        if err.get("type") == "missing":
            reason = DriftReason.MISSING_REQUIRED_FIELD
        else:
            reason = DriftReason.SCHEMA_VIOLATION
        key = (reason.value, loc)
        if key in seen:
            continue
        seen.add(key)
        detail = f"{loc}: {msg}" if loc else msg
        drifts.append(FrontmatterDrift(path=path, reason=reason, detail=detail))
    return drifts


def read_provenance(file_path: Path) -> Provenance | None:
    """The provenance a thought file's frontmatter records, without validating the rest.

    Returns ``None`` when the file is missing, unreadable, or has no parseable frontmatter.
    The body is never parsed; callers that only need provenance (the consolidation report)
    use this instead of a full read.
    """
    if not file_path.exists():
        return None
    decoded, _ = _decode_file(file_path)
    if decoded is None:
        return None
    split = split_frontmatter(decoded)
    if split is None:
        return None
    fm_dict, _ = _parse_frontmatter_yaml(split[0], file_path)
    if fm_dict is None:
        return None
    return parse_provenance(fm_dict, thought_id=str(fm_dict.get("id", "?")))


class ThoughtFile(NamedTuple):
    """What one parse of a markdown file yields.

    ``thought`` is ``None`` when drift prevented indexing; ``links`` are the typed links its
    frontmatter records (empty then, and when it records none).
    """

    thought: Thought | None
    links: list[RecordedLink]
    drifts: list[FrontmatterDrift]


def read_thought(
    file_path: Path,
) -> tuple[Thought | None, list[FrontmatterDrift]] | None:
    """Read a thought from disk.

    Returns:
        ``None`` if the file does not exist or has no frontmatter at all.
        Otherwise a tuple ``(thought, drifts)`` where ``thought`` is the
        validated :class:`Thought` (or ``None`` if drift prevented indexing)
        and ``drifts`` is a list of :class:`FrontmatterDrift` observations
        for the storage facade to log + report via ``engram doctor``.
    """
    result = read_thought_file(file_path)
    if result is None:
        return None
    return result.thought, result.drifts


def read_thought_file(file_path: Path) -> ThoughtFile | None:
    """Read a thought and the typed links its frontmatter records, in one parse.

    Returns ``None`` exactly when :func:`read_thought` does; otherwise what it returns plus
    the links, which the :class:`Thought` model does not carry.
    """
    if not file_path.exists():
        return None

    decoded, decode_drift = _decode_file(file_path)
    if decode_drift is not None:
        return ThoughtFile(None, [], [decode_drift])
    if decoded is None:
        return None

    split = split_frontmatter(decoded)
    if split is None:
        # File with no frontmatter at all -> log + skip per Schema Drift table.
        _log.warning("file has no frontmatter; skipping: %s", file_path)
        return None
    fm_yaml, body = split

    fm_dict, parse_drift = _parse_frontmatter_yaml(fm_yaml, file_path)
    if parse_drift is not None or fm_dict is None:
        return ThoughtFile(None, [], [parse_drift] if parse_drift is not None else [])

    drifts: list[FrontmatterDrift] = []

    extra_fields = set(fm_dict.keys()) - _KNOWN_FRONTMATTER_FIELDS
    for field in sorted(extra_fields):
        drifts.append(
            FrontmatterDrift(
                path=file_path,
                reason=DriftReason.UNKNOWN_EXTRA_FIELD,
                detail=f"unknown frontmatter field preserved on round-trip: {field}",
            )
        )

    try:
        frontmatter = Frontmatter.model_validate(fm_dict)
    except ValidationError as exc:
        validation_drifts = _classify_drift_from_validation_error(exc, file_path)
        drifts.extend(validation_drifts)
        return ThoughtFile(None, [], drifts)

    if not is_canonical_prefix(frontmatter.prefix):
        drifts.append(
            FrontmatterDrift(
                path=file_path,
                reason=DriftReason.UNKNOWN_PREFIX,
                detail=(
                    f"prefix {frontmatter.prefix!r} is not in the canonical 15-prefix vocabulary"
                ),
            )
        )

    provenance = parse_provenance(fm_dict, thought_id=str(frontmatter.id))
    thought = Thought.model_validate(
        {
            "id": frontmatter.id,
            "schema_version": frontmatter.schema_version,
            "prefix": frontmatter.prefix,
            "portability": frontmatter.portability,
            "source": frontmatter.source,
            "created_at": frontmatter.created_at,
            "updated_at": frontmatter.updated_at,
            "fingerprint": frontmatter.fingerprint,
            "tags": frontmatter.tags,
            "vault": frontmatter.vault or "default",
            "legacy_id": frontmatter.legacy_id,
            "captured_by": frontmatter.captured_by,
            "content": body,
            "file_path": file_path,
            **provenance_view(provenance),
            "entities": parse_entities(fm_dict.get(ENTITIES_FIELD), thought_id=str(frontmatter.id)),
        }
    )
    return ThoughtFile(thought, list(frontmatter.links or []), drifts)


def serialize_links(links: Iterable[RecordedLink]) -> list[dict[str, Any]]:
    """The ``links`` frontmatter value for ``links``: one ``{to, type, ...}`` mapping per link.

    Repeats are written once, in first-seen order. Keys a later release added to an entry
    are written back as they were read. The id is quoted like ``id`` is.
    """
    entries: list[dict[str, Any]] = []
    for link in unique_links(links):
        entry = link.model_dump(mode="json")
        entry["to"] = DoubleQuotedScalarString(str(link.to))
        entries.append(entry)
    return entries


def _serialize_frontmatter(
    thought: Thought,
    *,
    extras: dict[str, Any] | None = None,
) -> str:
    """Serialize a thought's frontmatter via ruamel round-trip; preserve unknown extras."""
    yaml_rt = YAML(typ="rt")
    yaml_rt.default_flow_style = False
    yaml_rt.allow_unicode = True
    yaml_rt.indent(mapping=2, sequence=4, offset=2)

    # Force-quote fields that could be misread as YAML scalars of another type:
    # - id (UUID with hex digits could parse as int if all-digit)
    # - fingerprint (SHA-256 with all-digit values would parse as int)
    # - created_at / updated_at (ISO-8601 strings; YAML may interpret as datetime).
    payload: dict[str, Any] = {
        "schema_version": thought.schema_version,
        "id": DoubleQuotedScalarString(str(thought.id)),
        "prefix": thought.prefix,
        "portability": thought.portability,
        "source": thought.source,
        "created_at": DoubleQuotedScalarString(thought.created_at.isoformat()),
        "updated_at": DoubleQuotedScalarString(thought.updated_at.isoformat()),
        "fingerprint": DoubleQuotedScalarString(thought.fingerprint),
    }
    if thought.tags:
        payload["tags"] = list(thought.tags)
    if thought.vault and thought.vault != "default":
        payload["vault"] = thought.vault
    if thought.legacy_id is not None:
        payload["legacy_id"] = thought.legacy_id
    # Emit captured_by only when populated (team-write captures);
    # personal-vault captures keep the original frontmatter shape.
    if thought.captured_by is not None:
        payload["captured_by"] = DoubleQuotedScalarString(thought.captured_by)

    if extras:
        for k, v in extras.items():
            if k not in payload:
                payload[k] = v

    buf = io.StringIO()
    yaml_rt.dump(payload, buf)
    return buf.getvalue()


#: Fields the serializer re-derives from the Thought on every write. Anything
#: else found in an existing file - unknown extras AND known fields not
#: carried on the Thought model (consolidation provenance)
#: - is preserved verbatim on rewrite, or it would be silently dropped by
#: update_metadata / update_body / reindex re-capture.
_SERIALIZER_OWNED_FIELDS = {
    "schema_version",
    "id",
    "prefix",
    "portability",
    "source",
    "created_at",
    "updated_at",
    "fingerprint",
    "tags",
    "vault",
    "legacy_id",
    "captured_by",
}


def _read_extras_from_existing(path: Path) -> dict[str, Any]:
    """Read non-serializer-owned frontmatter fields for write-side preservation."""
    if not path.exists():
        return {}
    decoded, _ = _decode_file(path)
    if decoded is None:
        return {}
    split = split_frontmatter(decoded)
    if split is None:
        return {}
    fm_yaml, _ = split
    fm_dict, _ = _parse_frontmatter_yaml(fm_yaml, path)
    if fm_dict is None:
        return {}
    return {k: v for k, v in fm_dict.items() if k not in _SERIALIZER_OWNED_FIELDS}


#: Frontmatter that names other thoughts by id in the same vault. A thought that leaves its
#: vault (``engram move-thought``) leaves these behind; every other extra travels with it.
VAULT_LOCAL_FIELDS = frozenset({"links", "supersedes", "superseded_by"})


def portable_extras(path: Path) -> dict[str, Any]:
    """The extra frontmatter of the file at ``path`` that may travel to another vault.

    That is every field the serializer does not own (provenance, consolidation records,
    keys a later release added), less :data:`VAULT_LOCAL_FIELDS`.
    """
    return {
        key: value
        for key, value in _read_extras_from_existing(path).items()
        if key not in VAULT_LOCAL_FIELDS
    }


def write_thought(
    thought: Thought,
    *,
    base_dir: Path,
    preserve_extras_from: Path | None = None,
    extra_fields: dict[str, Any] | None = None,
    drop_fields: Collection[str] = (),
) -> Path:
    """Atomically write a thought to disk, preserving any unknown extra frontmatter fields.

    Args:
        thought: The thought to write. ``thought.file_path`` is the destination.
        base_dir: The vault thoughts root (used to ensure subdirectories exist).
        preserve_extras_from: Optional path to an existing file whose unknown
            extra frontmatter fields should be preserved on write. If unset,
            extras are read from ``thought.file_path`` itself when it exists.
        extra_fields: Additional frontmatter fields to emit (e.g. consolidation
            provenance on a merged thought). Caller-supplied values win over
            same-named fields preserved from the existing file.
        drop_fields: Preserved or extra fields to leave out of the written file
            (e.g. ``links`` once the last link is removed). Fields the serializer
            derives from the Thought cannot be dropped.

    Returns:
        The absolute path of the written file.
    """
    target = thought.file_path
    if not target.is_absolute():
        target = (base_dir / target).resolve()

    target.parent.mkdir(parents=True, exist_ok=True)

    extras_source = preserve_extras_from if preserve_extras_from is not None else target
    extras = _read_extras_from_existing(extras_source)
    if extra_fields:
        extras.update(extra_fields)
    for name in drop_fields:
        extras.pop(name, None)
    fm_yaml = _serialize_frontmatter(thought, extras=extras)

    body = thought.content.replace("\r\n", "\n").replace("\r", "\n")
    if body and not body.endswith("\n"):
        body = body + "\n"

    full = f"{_FRONTMATTER_FENCE_NL}{fm_yaml}{_FRONTMATTER_FENCE_NL}{body}"
    atomic_write_text(target, full)
    return target


__all__ = [
    "VAULT_LOCAL_FIELDS",
    "DriftReason",
    "FrontmatterDrift",
    "ThoughtFile",
    "portable_extras",
    "read_provenance",
    "read_thought",
    "read_thought_file",
    "serialize_links",
    "split_frontmatter",
    "write_thought",
]
