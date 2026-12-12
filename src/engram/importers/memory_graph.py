"""Import a knowledge-graph memory file: one JSON object per line, entities and relations.

This is the format the MCP project's reference memory server keeps (``memory.jsonl``; an
older ``memory.json`` holds the same lines). Each line is one of:

* ``{"type": "entity", "name": ..., "entityType": ..., "observations": [...]}``
* ``{"type": "relation", "from": ..., "to": ..., "relationType": ...}``

The mapping onto engram:

* An entity becomes one ``[Note]`` thought: its name and type, its observations as a list,
  and its outgoing relations as ``relationType: target`` lines, so the relation text is kept
  in the markdown even where engram's three link types cannot say it.
* A relation also becomes a ``relates_to`` link from the ``from`` thought to the ``to``
  thought, once both are in the vault. One naming an entity the vault does not hold is
  left as text only and counted.
* The entity name is the thought's ``legacy_id`` and ``memory-graph`` its ``source``, which
  is how a second run finds what the first wrote: an unchanged entity is left alone, a
  changed one has its body rewritten in place (same id, same links). Nothing is removed:
  an entity or relation dropped from the file stays in the vault.
* The file is recorded as each thought's source, by its name only, so no local path is
  written into the vault.

Reading follows the server's own rules: a blank line is skipped, a line that is not a JSON
object, or is one without the fields its type needs, is skipped and counted, and a line of
any other ``type`` is ignored. Two entities with one name are merged, as the server would
refuse to create the second. engram calls no model here: the embedder is the on-device one,
and a thought it cannot embed is stored with its embedding pending.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from uuid import UUID

from engram.embedding.protocol import EmbeddingProvider
from engram.errors import VaultError
from engram.models.entities import storable_entities
from engram.models.frontmatter import Portability, ThoughtLink
from engram.models.provenance import RecordedSource, provenance_frontmatter
from engram.storage.facade import CAPTURE_LIMIT_BYTES, VaultStorage
from engram.utils.fingerprint import compute_fingerprint

_log = logging.getLogger("engram.importers.memory_graph")

#: The ``source`` every imported thought carries; with ``legacy_id`` it identifies one.
SOURCE: Final[str] = "memory-graph"

#: The tag every imported thought carries.
TAG: Final[str] = "memory-graph"

#: The prefix an imported entity is captured under.
PREFIX: Final[str] = "Note"

_TAG_SLUG_RE: Final = re.compile(r"[^a-z0-9]+")
_MAX_TAG_CHARS: Final[int] = 64


@dataclass(frozen=True)
class Entity:
    """One entity: its name, its type and what has been observed about it."""

    name: str
    entity_type: str
    observations: tuple[str, ...]


@dataclass(frozen=True)
class Relation:
    """A directed, named relation between two entities."""

    source: str
    target: str
    relation_type: str


@dataclass
class MemoryGraph:
    """What a memory file holds, and what reading it left out."""

    entities: dict[str, Entity] = field(default_factory=dict)
    relations: list[Relation] = field(default_factory=list)
    #: 1-based numbers of the lines that were not a usable entity or relation.
    malformed_lines: list[int] = field(default_factory=list)
    #: Lines whose ``type`` was neither ``entity`` nor ``relation``.
    ignored_lines: int = 0
    #: Entity lines merged into an earlier entity of the same name.
    merged_entities: int = 0


@dataclass
class ImportReport:
    """What an import wrote, or with ``dry_run`` would write."""

    dry_run: bool
    entities: int = 0
    captured: int = 0
    updated: int = 0
    unchanged: int = 0
    links_added: int = 0
    links_present: int = 0
    #: Relations left as text only: an endpoint is not in the vault, or both are one entity.
    relations_unlinked: list[Relation] = field(default_factory=list)
    #: Entities too large to capture.
    oversized: list[str] = field(default_factory=list)
    #: Thoughts written without an embedding; ``engram doctor --repair`` fills them in.
    pending_embeddings: int = 0
    malformed_lines: list[int] = field(default_factory=list)
    ignored_lines: int = 0
    merged_entities: int = 0


def _text(value: object) -> str | None:
    """``value`` stripped when it is a non-empty string, else None."""
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _observations(value: object) -> tuple[str, ...] | None:
    """The string observations in ``value``; None when it is present and not a list."""
    if value is None:
        return ()
    if not isinstance(value, list):
        return None
    return tuple(item.strip() for item in value if isinstance(item, str) and item.strip())


def _merge(held: Entity, added: Entity) -> Entity:
    """``held`` with ``added``'s new observations after its own, and a type if it had none."""
    seen = set(held.observations)
    extra = tuple(obs for obs in added.observations if obs not in seen)
    return Entity(
        name=held.name,
        entity_type=held.entity_type or added.entity_type,
        observations=held.observations + tuple(dict.fromkeys(extra)),
    )


def parse_memory_graph(lines: Iterable[str]) -> MemoryGraph:
    """Read a memory file's lines into entities and relations. Never raises on bad input."""
    graph = MemoryGraph()
    seen_relations: set[Relation] = set()
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            graph.malformed_lines.append(number)
            continue
        if not isinstance(item, dict):
            graph.malformed_lines.append(number)
            continue
        kind = item.get("type")
        if kind == "entity":
            name = _text(item.get("name"))
            observations = _observations(item.get("observations"))
            entity_type = item.get("entityType", "")
            if name is None or observations is None or not isinstance(entity_type, str):
                graph.malformed_lines.append(number)
                continue
            entity = Entity(
                name=name,
                entity_type=entity_type.strip(),
                observations=tuple(dict.fromkeys(observations)),
            )
            held = graph.entities.get(name)
            if held is None:
                graph.entities[name] = entity
            else:
                graph.entities[name] = _merge(held, entity)
                graph.merged_entities += 1
        elif kind == "relation":
            source = _text(item.get("from"))
            target = _text(item.get("to"))
            relation_type = _text(item.get("relationType"))
            if source is None or target is None or relation_type is None:
                graph.malformed_lines.append(number)
                continue
            relation = Relation(source=source, target=target, relation_type=relation_type)
            if relation not in seen_relations:
                seen_relations.add(relation)
                graph.relations.append(relation)
        else:
            graph.ignored_lines += 1
    return graph


def read_memory_graph(path: Path) -> MemoryGraph:
    """Parse the memory file at ``path``.

    Raises:
        OSError: the file cannot be read.
        UnicodeDecodeError: the file is not UTF-8.
    """
    with path.open(encoding="utf-8") as handle:
        return parse_memory_graph(handle)


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _bullet(text: str) -> str:
    """A list item; a multi-line observation keeps its lines, indented under the bullet."""
    first, *rest = text.splitlines() or [""]
    return "\n".join([f"- {first}", *(f"  {line}" for line in rest)])


def render_entity(entity: Entity, relations: Sequence[Relation]) -> str:
    """The thought body for ``entity`` and its outgoing ``relations``."""
    heading = f"[{PREFIX}] {_one_line(entity.name)}"
    if entity.entity_type:
        heading += f" ({_one_line(entity.entity_type)})"
    parts = [heading]
    if entity.observations:
        parts.append("\n".join(_bullet(obs) for obs in entity.observations))
    if relations:
        lines = [f"- {_one_line(rel.relation_type)}: {_one_line(rel.target)}" for rel in relations]
        parts.append("Relations:\n" + "\n".join(lines))
    return "\n\n".join(parts) + "\n"


def _type_tag(entity_type: str) -> str | None:
    slug = _TAG_SLUG_RE.sub("-", entity_type.casefold()).strip("-")[:_MAX_TAG_CHARS].strip("-")
    return slug or None


def _tags(entity: Entity) -> list[str]:
    type_tag = _type_tag(entity.entity_type)
    return [TAG] if type_tag is None or type_tag == TAG else [TAG, type_tag]


def _existing(storage: VaultStorage, name: str) -> tuple[str, str] | None:
    """The (id, fingerprint) of the thought a previous import wrote for ``name``, if any."""
    row = storage.conn.execute(
        "SELECT id, fingerprint FROM thoughts WHERE legacy_id = ? AND source = ? "
        "ORDER BY created_at LIMIT 1",
        (name, SOURCE),
    ).fetchone()
    return (str(row[0]), str(row[1])) if row else None


class _Embedder:
    """Embeds when it can; after the first failure every later thought is left pending."""

    def __init__(self, provider: EmbeddingProvider | None) -> None:
        self._provider = provider

    def embed(self, text: str) -> list[float] | None:
        if self._provider is None:
            return None
        try:
            return list(self._provider.embed(text))
        except Exception:
            _log.warning(
                "the embedder could not run; imported thoughts are stored with their "
                "embedding pending (`engram doctor --repair` fills them in)",
                exc_info=True,
            )
            self._provider = None
            return None


def import_memory_graph(
    graph: MemoryGraph,
    storage: VaultStorage,
    *,
    file_name: str,
    portability: Portability = "sensitive",
    embedder: EmbeddingProvider | None = None,
    dry_run: bool = False,
    now: datetime | None = None,
) -> ImportReport:
    """Write ``graph`` into ``storage``: a thought per entity, a link per relation.

    ``file_name`` is recorded as each new thought's source (pass the name, not the path).
    ``portability`` is the tier of a thought this run captures; one already in the vault
    keeps its own. With ``dry_run`` nothing is written and the report counts what would be.

    Raises:
        VaultReadOnlyError: the vault is mounted read-only (and ``dry_run`` is off).
    """
    stamp = now or datetime.now(UTC)
    report = ImportReport(
        dry_run=dry_run,
        entities=len(graph.entities),
        malformed_lines=list(graph.malformed_lines),
        ignored_lines=graph.ignored_lines,
        merged_entities=graph.merged_entities,
    )
    outgoing: dict[str, list[Relation]] = {}
    for relation in graph.relations:
        outgoing.setdefault(relation.source, []).append(relation)

    source = RecordedSource(ref=file_name, kind="file", checked_at=stamp)
    embed = _Embedder(None if dry_run else embedder)
    ids: dict[str, str] = {}
    for entity in graph.entities.values():
        content = render_entity(entity, outgoing.get(entity.name, []))
        existing = _existing(storage, entity.name)
        if len(content.encode("utf-8")) > CAPTURE_LIMIT_BYTES:
            report.oversized.append(entity.name)
            if existing is not None:
                ids[entity.name] = existing[0]
            continue
        if existing is not None:
            thought_id, fingerprint = existing
            ids[entity.name] = thought_id
            if fingerprint == compute_fingerprint(content):
                report.unchanged += 1
                continue
            if not dry_run:
                vector = embed.embed(content)
                storage.update_body(thought_id, new_content=content, embedding=vector)
                storage.record_provenance(thought_id, sources=[source])
                _name_entity(storage, thought_id, entity.name)
                report.pending_embeddings += int(vector is None)
            report.updated += 1
            continue
        if dry_run:
            report.captured += 1
            ids[entity.name] = ""
            continue
        vector = embed.embed(content)
        thought = storage.capture(
            content=content,
            prefix=PREFIX,
            portability=portability,
            source=SOURCE,
            tags=_tags(entity),
            legacy_id=entity.name,
            embedding=vector,
            extra_frontmatter=provenance_frontmatter(sources=[source]),
            entities=[entity.name],
        )
        ids[entity.name] = str(thought.id)
        report.captured += 1
        report.pending_embeddings += int(vector is None)

    _link(graph.relations, ids, storage, report, dry_run=dry_run)
    return report


def _name_entity(storage: VaultStorage, thought_id: str, name: str) -> None:
    """Add the graph entity's name to the thought's entities, if it can record one more.

    A name the thought already records, or one too long to record, changes nothing; a
    thought that already names as many entities as it may keeps them and is logged.
    """
    if not storable_entities([name]):
        return
    try:
        storage.add_entities(thought_id, [name])
    except VaultError:
        _log.warning("thought %s names too many entities to add %r", thought_id, name)


def _link(
    relations: Sequence[Relation],
    ids: dict[str, str],
    storage: VaultStorage,
    report: ImportReport,
    *,
    dry_run: bool,
) -> None:
    """Record each relation whose two ends are distinct thoughts as a ``relates_to`` link."""
    # Two relations between the same pair are one link: engram's link carries no name.
    pairs: dict[tuple[str, str], tuple[str, str]] = {}
    for relation in relations:
        source_id = _resolve(relation.source, ids, storage)
        target_id = _resolve(relation.target, ids, storage)
        if source_id is None or target_id is None or relation.source == relation.target:
            report.relations_unlinked.append(relation)
            continue
        pairs.setdefault((relation.source, relation.target), (source_id, target_id))
    if dry_run:
        for source_id, target_id in pairs.values():
            # A thought the run would capture has no id yet, so its links are all new.
            if source_id and target_id and _recorded(storage, source_id, target_id):
                report.links_present += 1
            else:
                report.links_added += 1
        return
    planned: dict[str, list[ThoughtLink]] = {}
    for source_id, target_id in pairs.values():
        planned.setdefault(source_id, []).append(ThoughtLink(to=UUID(target_id), type="relates_to"))
    for source_id, links in planned.items():
        added = storage.add_links(source_id, links)
        report.links_added += len(added)
        report.links_present += len(links) - len(added)


def _resolve(name: str, ids: dict[str, str], storage: VaultStorage) -> str | None:
    """The thought id for entity ``name``: this run's, else an earlier import's, else None.

    An empty string stands for a thought a dry run would capture.
    """
    if name in ids:
        return ids[name]
    existing = _existing(storage, name)
    return existing[0] if existing else None


def _recorded(storage: VaultStorage, source_id: str, target_id: str) -> bool:
    return any(
        str(link.to) == target_id and link.type == "relates_to"
        for link in storage.recorded_links(source_id)
    )


__all__ = [
    "PREFIX",
    "SOURCE",
    "TAG",
    "Entity",
    "ImportReport",
    "MemoryGraph",
    "Relation",
    "import_memory_graph",
    "parse_memory_graph",
    "read_memory_graph",
    "render_entity",
]
