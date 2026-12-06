# Importing a knowledge-graph memory file

The MCP project's reference memory server keeps what it learns in one file, `memory.jsonl`
by default (an older install may call it `memory.json`; the format is the same). Every line
is a JSON object, an entity or a relation:

```json
{"type":"entity","name":"Ada","entityType":"person","observations":["Prefers tea"]}
{"type":"relation","from":"Ada","to":"Engine","relationType":"works_on"}
```

`engram import-memory-graph` brings that file into a vault, so the facts a client stored
there become thoughts engram can search, brief from and sync.

```bash
engram daemon stop                                    # the import refuses while serve runs
engram import-memory-graph ~/path/to/memory.jsonl --dry-run
engram import-memory-graph ~/path/to/memory.jsonl
engram doctor --repair                                # only if it reports pending embeddings
```

`--vault NAME` picks a vault other than the primary. A read-only vault is refused.

## What each line becomes

| In the file | In the vault |
|---|---|
| An entity | One `[Note]` thought: the name and type on the first line, each observation as a list item, and the entity's outgoing relations as `relationType: target` lines |
| A relation | A `relates_to` link from the `from` thought to the `to` thought, plus its line in the `from` thought's body |
| The file | Each new thought's `sources` entry: `{ref: <file name>, kind: file}`, with the import time as `checked_at` |

Every imported thought carries `source: memory-graph`, the tag `memory-graph`, a tag made
from its entity type (`person`, `project`), and the entity name as its `legacy_id` and in
its `entities`, so `filter.entity` finds it ([ENTITIES.md](ENTITIES.md)).

engram has three link types, so the relation's own name (`works_on`) cannot be the link's
type. It is kept in the body instead, where search finds it. Two relations between the same
pair of entities make one link and two body lines.

Only the file's name is recorded, never its path, so nothing about where it sat on your
machine is written into the vault.

## Portability

New thoughts are captured `sensitive` by default: a memory file usually holds facts about
you and the people you work with, and `sensitive` keeps them out of cross-vault search and
`get_context` unless a caller asks. Pass `--portability portable` for a file you would
share, or `--portability block` for one that must never leave the vault. A thought an
earlier import wrote keeps its tier; the flag only applies to the ones this run creates.

## Running it again

The import is safe to repeat. The entity name, under `source: memory-graph`, is how a second
run finds the thought the first one wrote:

- An entity whose rendered text has not changed is left alone, file and all.
- An entity that changed has its body rewritten in place. The thought keeps its id, so
  links to it from other thoughts still hold, and its `checked_at` moves to now.
- A new entity is captured, and its relations are linked, including to entities an earlier
  import wrote and this file no longer lists.

Nothing is ever removed. An entity or relation that is gone from the newer file stays in the
vault; delete or supersede it there if it no longer holds. Entity names are the identity, as
they are in the memory server itself, so importing two different memory files with an
entity of the same name updates one thought rather than writing two.

## What is skipped, and said so

The summary line counts what was written, and a further line names anything left out:

- **Malformed lines**: not JSON, not an object, or an entity with no name, or a relation
  missing `from`, `to` or `relationType`. Listed by line number.
- **Lines of another type**: counted and ignored, as the memory server ignores them.
- **Repeated entities**: two lines with one name are merged into one thought, their
  observations combined in order.
- **Oversized entities**: an entity whose body would pass the 1 MiB capture limit is named
  and left out; relations to it stay as text.
- **Relations that cannot be links**: one whose other end is in neither the file nor the
  vault, or that points an entity at itself. The relation's line is still in the body.
- **Embeddings**: engram embeds on this machine with its own model and calls nothing else.
  When that model is not downloaded, thoughts are stored with their embedding pending and
  the summary says how many; `engram doctor --repair` fills them in.

An empty file, or one with no entity or relation lines at all, exits 1: that is a wrong path
more often than a real empty memory.
