# Entities

A thought can record the people, projects, places or things it is about, by name. The
MCP client names them when it captures a thought; engram stores the names and finds
thoughts by them. engram never works names out of a thought's text, in keeping with
[ADR 012](adr/012-no-model-calls.md): judging what a thought is about is the client's job.

## Naming entities

`capture_thought` takes `metadata.entities`, a list of names:

```json
{
  "content": "[Decision] the engine stores numbers in a column of wheels",
  "metadata": {"entities": ["Analytical Engine", "Ada Lovelace"]}
}
```

The names go into the thought's frontmatter, which stays the source of truth:

```yaml
entities:
- Analytical Engine
- Ada Lovelace
```

Two names that differ only in case or spacing are one entity: `Ada Lovelace`,
`ada lovelace` and `Ada  Lovelace` match each other. The first spelling a thought records
is the one it keeps. A thought names at most 32 entities, each at most 128 characters.

Capturing text the vault already holds adds the request's names to the stored thought,
each name once. A capture that would take it past 32 is refused before anything is
written.

You can also edit the `entities` list in the file by hand; `engram reindex` (or the next
incremental reindex) brings the index up to date with it. A value that is not a list, or
an entry that is not a usable name, is ignored with a warning rather than failing the read.

## Finding by entity

`search_thoughts` and `list_thoughts` take `filter.entity`, which keeps only the thoughts
that name that entity, in any spelling. It matches whole names: `Ada` does not match a
thought that names `Ada Lovelace`. It combines with the other filters.

```json
{"filter": {"entity": "ada lovelace", "prefix": "Decision"}}
```

A `filter.entity` that is empty or only whitespace is refused with a validation error: it
names no entity, and would otherwise quietly match nothing.

`fetch`, `search_thoughts` and `list_thoughts` return each thought's `entities`.

## Counting

`thought_stats` returns `by_entity`: how many thoughts name each entity, most named first,
at most 100 entities. Each entity is shown in the spelling of the earliest thought that
names it.

## From the command line

`engram entities` lists the entities a vault's thoughts name, most named first; give it a
name and it lists the thoughts that name that entity, newest first, matched as
`filter.entity` matches:

```bash
engram entities                      # count per entity
engram entities "ada lovelace"       # the thoughts that name it
engram entities --json --limit 50
```

It reads what `engram brief` reads: `block` thoughts never, `sensitive` ones only with
`--include-sensitive`, and no tier that `mcp.withhold_bodies_for` withholds. It opens the
index read-only and loads no model, so it is safe while the daemon runs.

## Withheld thoughts

A thought whose text is withheld from the client (`mcp.withhold_bodies_for`, `block` by
default; see [MODEL_BOUNDARY.md](MODEL_BOUNDARY.md)) returns `entities` as `null`, and is
left out of `by_entity`. A name says what the thought is about, which is part of what is
being kept back. `filter.entity` still selects such a thought, so a client can learn that
a withheld thought names an entity it asked about, but not which other names it records.

## Where entities travel

- **Supersede** carries the original's entities to the new thought.
- **`engram consolidate --apply`** gives a merged thought every name its members recorded,
  the first member's first, up to the cap.
- **`engram move-thought`** and bundle export and import keep them, with the rest of the
  frontmatter.
- **`engram import-memory-graph`** names each imported thought after its graph entity, and
  adds the name when it rewrites an imported thought that lacks one.

## The index

The `thoughts.entities` column holds a JSON object keyed by each name's matching key. It
is a cache of the frontmatter, like every other column. An index from a release without
the column gets it on its next open, filled from the markdown. A read-only open of such an
index cannot add it: listing and search still work, and a `filter.entity` there is refused
with a message that says to run `engram reindex`.
