# ADR 001 - Storage recipe: markdown source of truth + SQLite + sqlite-vec

## Status

Accepted.

## Context

engram needs a personal-scale memory store that is:

* **Sovereign** - no hosted database, no vendor.
* **Portable** - the data must outlive the tool.
* **Diff-friendly** - users read, edit and git-push their thoughts.
* **Fast for vector search** - well under 100ms p95 over 10K thoughts on a laptop.
* **Cheap to run** - one process, one user, no server tier.

A single SQLite file would be opaque to git, Obsidian and grep. A pure markdown corpus would be slow for nearest-neighbour search.

## Decision

Two-layer storage:

1. **Source of truth: plain markdown files** at `<vault>/thoughts/<prefix>/...`. Each file has YAML frontmatter (id, prefix, portability, source, created_at, updated_at, fingerprint, tags and the optional fields later ADRs add) and a body. Filenames embed the last 12 hex characters of the UUID-v7 for collision safety while staying human-readable.
2. **Performance index: SQLite + sqlite-vec** at `<vault>/.indexes/engram.db`. The `thoughts` table mirrors the markdown frontmatter; the `thought_embeddings` virtual table stores 384-dimension `BAAI/bge-small-en-v1.5` vectors through the vec0 module. The keyword, link and entity tables added by later ADRs live in the same file under the same rule.

Markdown is authoritative. The index is rebuildable. On startup the storage layer walks the markdown tree and reconciles drift (fingerprint mismatch -> re-embed; new file -> insert; missing markdown -> orphan row). `engram reindex --full` rebuilds the whole index from the markdown.

## Consequences

### Positive

* Users can edit thoughts in any text editor; engram picks up the change on the next start or `engram reindex`.
* Git is the natural sync transport (ADR 003) - no custom replication protocol.
* `grep` over `<vault>/thoughts/` works as a fallback when the index is damaged.
* A user who uninstalls engram still owns every byte of their data in plain text.
* SQLite + sqlite-vec is mature, embedded and needs no operations work.

### Negative

* Two write paths must stay in step. A capture writes the markdown first, then one SQLite transaction wraps the row and its embedding; an embedding failure leaves the row `pending`, and `engram doctor --repair` fills it in later.
* A cold-start reconcile costs time proportional to the vault. Fingerprint-based incremental reindex keeps it small: only drifted files are re-embedded.
* Storage is roughly twice the markdown alone (markdown plus the index), comfortably small at personal scale.

## Alternatives considered

* **Pure SQLite (markdown as a `BLOB` column)** - rejected. Defeats the "edit in any editor" property and turns engram into a hosted-database-shaped tool.
* **Markdown + LanceDB / Qdrant / Chroma** - rejected. Each adds a separate process or a large dependency. SQLite + sqlite-vec stays in-process and meets the latency target with margin on the 10K benchmark in `bench/`.
* **Markdown + a flat-file index (JSONL)** - rejected. It cannot run vector search at the latency target without loading every embedding into memory per query.

## References

* `bench/search_10k.py` - measurement harness.
* `src/engram/storage/` - markdown writer, SQLite layer and the storage facade.
