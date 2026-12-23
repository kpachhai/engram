# ADR 014 - External collections are searched, never stored as thoughts

## Status

Accepted.

## Context

Much of what a client's model needs to know already sits in folders engram does not own: a
repository's `docs/`, a notes app's vault, a directory of runbooks. Copying it into thoughts
would duplicate a source that keeps changing, and every copy would go stale the day the
original is edited. The client can usually read files itself, but it cannot search a folder
it has never seen, and it does not know what each part of that folder is for.

One local search tool keeps a short description per path, so a hit from `work/acme/` comes
back saying it is "client notes for Acme, 2025 onwards". That description is what turns a
file path into something a model can weigh.

Constraints that shaped the design:

1. **Pinned invariant 1.** Thoughts are markdown in the vault, and the vault's index is a
   cache of them. Nothing that is not a thought may appear in `search_thoughts`,
   `list_thoughts`, `thought_stats`, `get_context`, the brief, a bundle or a sync.
2. **Pinned invariant 2.** engram calls no model, and nothing new may reach the network.
3. **Pinned invariant 3.** A folder of someone's notes is at least as private as a thought.
   A `block` thought must not reach a client by way of a collection that happens to cover
   the vault it lives in.
4. **Read-only.** engram does not own the folder. It must never write into it, including
   an index file, a lock or a cache.
5. **Additive wire changes** (ADR 002).

## Decision

1. **A collection is a configured folder, declared per user.** The `collections:` list in
   `~/.config/engram/config.yaml` names each one: `name`, `path`, `include` and `exclude`
   globs (Markdown and plain text by default), `portability`, `contexts` (a description per
   path prefix) and two size limits. There is no MCP or CLI command that adds one: pointing
   engram at a folder is a decision about a person's files, and it is made in their config.
2. **Its index is a separate SQLite file outside the folder.** By default
   `$XDG_CACHE_HOME/engram/collections/<name>.db`, overridable per collection. It holds
   files, chunks and an FTS5 table, and nothing else; deleting it loses nothing, and
   `engram collections index` rebuilds it. An index path inside the collection's folder is
   refused.
3. **Collections are searched by keyword alone.** BM25 over FTS5 with the
   vault's tokenizer and its query quoting, so user text cannot change the query's
   structure. Searching several collections fuses their rankings by position (the same
   reciprocal rank fusion as ADR 010), because two collections' BM25 scores do not share a
   scale.
4. **A separate tool and a separate result type.** `search_collections` returns
   `CollectionHit` rows (collection, relative path, heading, line range, text, contexts) and
   a status per collection. Nothing about a thought changes, and no collection row can be
   mistaken for one: it has no id, no prefix and no portability of its own beyond the
   collection's.
5. **`sensitive` by default.** For a thought, `sensitive` means it stays out of anything the
   client did not ask for. A collection is only ever reached by a client that asks for it,
   by name or by calling `search_collections`, so the default keeps that meaning: no brief,
   no cross-vault search, no `get_context` and no other tool ever carries collection text.
6. **What reaches the client's model is governed by `mcp.withhold_bodies_for`, as for
   thoughts.** A collection whose tier is withheld (by default, `block`) still answers with
   the path and line range of each hit, so the client can tell the user where to look, but
   its text and heading are replaced by `[withheld: portability=<tier>]`. A `block`
   collection is therefore searchable from the command line and never readable by a model.
7. **A collection may not overlap a vault.** A root that is, contains or sits inside any
   vault on the per-user list (or the vault being served) is refused, at config load and
   again when indexing, after resolving symlinks. Otherwise a `sensitive` collection over a
   vault would hand a client the text of the vault's `block` thoughts.
8. **The walk does not follow symlinks and skips hidden entries.** A link inside a notes
   folder can point anywhere, `~/.ssh` included; a hidden directory is usually a tool's
   state (`.git`, an editor's settings). Files over `max_file_bytes`, and files that are
   not UTF-8, are skipped and counted. A walk that finds more than `max_files` refuses to
   index rather than quietly indexing part of a folder.
9. **Indexing is explicit and incremental.** `engram collections index` re-reads only files
   whose size or modification time changed, and replaces the old rows in one transaction,
   so a failed run leaves the previous index whole. Searches open the index read-only and
   never index. Each answer carries `indexed_at`, so the client can see how old it is.

## Alternatives considered

- **Import the folder as thoughts.** Rejected: duplicates a source that keeps changing,
  breaks invariant 1's single source of truth, and makes every edit to the original a
  stale thought.
- **Store the index in `<folder>/.engram/`.** Rejected: writes into a folder engram does
  not own, and that folder may itself be a git repository.
- **Semantic search now.** Deferred, not rejected. Embedding a large folder takes the
  model and minutes of CPU on every change, and documentation is searched for its words
  far more often than a thought is. Revisit when someone searches a collection for an idea
  that keyword search cannot find; the index has room for a vector table, and fusion is
  already in place.
- **Index on every search.** Rejected: a search would take as long as a walk of the
  folder, and two daemons could write the same index at once.
- **Let `search_thoughts` return collection hits too.** Rejected: a caller written against
  the v1.x surface would receive rows with no thought id and no portability.

## Consequences

- The MCP surface has a separate tool, `search_collections`, added under v1.x and off by
  default since v2.0 (ADR 002).
- `engram collections list | index | search` manage and query collections locally.
  `engram doctor` reports one `collection_indexes` row covering every configured
  collection (FAIL when one overlaps a vault, WARN when one cannot be searched yet), and
  no row when there are none, so `--strict` does not start failing for people who never
  configure one.
- A collection's text never enters a vault, a bundle, a sync or a team vault.
- The index can be older than the folder. That is visible (`indexed_at`), never silent.
