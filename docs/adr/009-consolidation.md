# ADR 009 - Consolidation (report-then-action vault curation)

## Status

Accepted.

## Context

engram's storage is episodic plus semantic: the markdown files are the exact episodic record,
and the SQLite and sqlite-vec index is the semantic retrieval layer. Any meaning-based store
degrades as it grows: near-duplicates crowd retrieval slots, stale entries surface beside
current ones and contradictory captures sit side by side unnoticed. The mitigation is a third
leg, a consolidation pass that curates the semantic layer while preserving the episodic
record.

`engram consolidate` is that pass, as a report-then-action CLI command: detection passes
produce a reviewable report, and `--apply` acts on its proposals only after an explicit
confirmation.

Constraints that shaped the design:

1. **Markdown is the source of truth, and the index is regenerable** (pinned invariant 1).
   Curation expressed only in SQLite is undone by the next `engram reindex`, which
   re-captures every `.md` under `thoughts_dir` that the index lacks. Curation must therefore
   be a markdown-visible event.
2. **engram calls no model** (pinned invariant 2, ADR 012). Whether two thoughts disagree, and
   how two near-duplicates should be merged into one, are judgements; engram reports the
   candidates and leaves the judging to a person or their client's model.
3. **The daemon owns the vault** (ADR 008). A second SQLite writer beside a running daemon can
   wedge the daemon's connection into `disk I/O error` and drop in-flight captures. A one-shot
   check for a running daemon leaves a window in which an MCP client auto-spawns one mid-run,
   which is unacceptable for a long-running write command. The safe pattern is the one
   `engram sync`'s compact path uses: take the `VaultLock` itself.

## Decision

1. **Archive is relocation, not deletion and not an in-place flag.** `--apply` moves each
   superseded original from `thoughts/<rel-path>` to `archive/<rel-path>` inside the vault.
   The body bytes are untouched (property-tested); the frontmatter gains `archived_at` and
   `superseded_by`. The archive stays git-tracked, so the episodic record remains complete and
   synced; being outside `thoughts_dir`, it is invisible to reindex, to the doctor's markdown
   scans and to capture, so the index stays curated.
2. **A merged thought is a first-class capture with provenance.** It is written through the
   storage facade (validation, slug, 1 MB cap) with `source: engram-consolidate`,
   `consolidated_from: [ids]` and `consolidated_range`, the date span of its sources. Merged
   content is therefore permanently distinguishable from what a user captured. engram writes
   no merged draft itself: a merge proposal must carry its wording, and a report engram
   produced holds keep-newest proposals for exact duplicates and leaves near-duplicate
   clusters for review.
3. **Portability is inherited most-restrictively.** A merged or kept thought takes the most
   restrictive portability among its members (block > sensitive > portable), so curation can
   never widen a thought's reach. `block` thoughts are never contradiction candidates.
4. **Concurrency: a daemon-stopped one-shot.** `--apply` holds the vault's `VaultLock` for its
   whole run and refuses (exit 2) when the daemon holds it; the operator runs
   `engram daemon stop` first. There is deliberately no `--force`. While consolidation holds
   the lock, a daemon auto-spawn fails cleanly instead of wedging the WAL. Report mode takes no
   lock and opens SQLite read-only (URI `mode=ro`).
5. **Apply is journaled and idempotent per cluster.** For each cluster: journal the intent,
   capture the merged thought (embedding computed eagerly, failing rather than leaving it
   pending), archive the originals, then delete their index rows in one transaction. Every
   proposal is pinned to `(thought_id, fingerprint)` at report time and re-checked at apply
   time; a mismatch skips that proposal. A crash leaves the vault consistent after any prefix
   of clusters, and a re-run resumes from the journal. One git commit records every touched
   path under the lock; a vault that is not a git repository skips the commit with a notice.
6. **Detection is honest about its limits.** Staleness is age-only and report-only: engram
   records no retrieval or access data, and inventing a signal would be false precision; a
   recorded check of a thought's sources counts as revalidation (ADR 013). Contradiction
   candidates are pairs in a similarity band below the near-duplicate threshold, reported
   unjudged. `--apply` acts on keep-newest and merge proposals only. Reports record the
   embedding model and refuse similarity passes against an index embedded under another model;
   thoughts with pending or failed embeddings are counted and reported, never silently left
   out.
7. **Per-machine state lives under `.indexes/consolidate/`.** Reports and journals are
   machine-local operational state, under the `.indexes/` tree every vault's `.gitignore`
   already excludes, never in the git-tracked parts of `.engram/`.
8. **Team-write vaults refuse `--apply`.** Merging other people's thoughts breaks
   `captured_by` attribution, and the team `pre-receive` hook would reject relocated files
   whose `captured_by` differs from the pusher. The client-side refusal plus the server hook
   keep the boundary two-layer. Report mode is allowed.
9. **Cloud-synced vault paths refuse `--apply`.** `flock` is unreliable on NFS, SMB and cloud
   sync folders, and a write pass whose lock silently protects nothing is worse than a
   refusal.
10. **numpy is a direct dependency.** Clustering needs a full pairwise similarity pass
    (single-query nearest-neighbour search truncates clusters). numpy already arrives through
    fastembed and onnxruntime, so declaring it costs nothing at install time. Clustering is a
    hand-written complete-linkage partition, with no scipy.

## Consequences

- A consolidated vault converges across machines through ordinary git sync: the consolidation
  commit carries the moves, and the other machine's index shows orphan rows until
  `engram doctor --repair --remove-orphans` runs (`docs/CONSOLIDATION.md`).
- Archived content is kept for good, in `archive/` and in git history. Consolidation is
  curation, not deletion: `engram delete` cannot target an archived file once its index rows
  are gone, and removing personal data from archived content means scrubbing git history.
- Stale and contradiction findings are worth something only when someone reads the report;
  nothing is archived on age or similarity alone.
- The daemon-stop requirement makes apply a deliberate maintenance step rather than a
  background behaviour, which fits a pass run every few weeks.
- Restoring archived thoughts, apply on team vaults, retrieval telemetry and apply through the
  daemon are not built.
