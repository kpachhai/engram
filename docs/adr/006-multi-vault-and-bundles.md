# ADR 006 - Multi-vault routing and friend-share bundles

## Status

Accepted.

## Context

One person rarely has one body of memory. A personal vault, a work vault kept on the work
machine, a friend's shared notes and a team's vault each have their own owner, their own
remote and their own privacy rules. engram needs to:

1. **Serve several vaults from one `engram serve` process** - one `primary` vault that
   accepts captures, plus any number of `read-only` mirrors (and the `team-write` vaults of
   ADR 007) - with cross-vault search that keeps each result's vault attribution.
2. **Let one person share thoughts with another** without giving them access to their
   repository.

The design must keep the single-vault behaviour unchanged for a user who never mounts a
second vault: search defaults to the primary, and the tool shapes are the same.

## Decisions

### D1 - Aggregator: ATTACH for up to 10 vaults, SEQUENTIAL beyond

`engram.multivault.aggregator.aggregate_search` reports `mode_used = "ATTACH"` when at most
10 vaults are mounted and `force_sequential` is false, and `"SEQUENTIAL"` otherwise.
`engram doctor` shows the active mode in its `aggregator_mode` INFO row, so a latency cliff
at the 11th vault is visible rather than mysterious. Both modes run the same per-vault
queries, each in its own connection, and merge the results; the label reports the fan-out
regime, not a different query plan.

### D2 - Portability is checked per thought in cross-vault search

Cross-vault search never returns a `block` thought and returns `sensitive` thoughts only when
the caller asks for them (`include_sensitive`). The check is per thought, not per vault,
because one result set can mix tiers from several vaults: a per-vault gate would either
over-block (one sensitive thought disqualifies a vault) or under-block (a sensitive thought
hides behind a portable vault's label).

### D3 - Friend-share through bundles, not live git pull

Friend-share runs through `engram export`, any transport the two people choose, and
`engram import`. A friend's git history is attacker-influenceable (account compromise,
careless hygiene) and holds arbitrary markdown that engram would otherwise index with no
reception rules. The bundle importer is the one place those rules apply to someone else's
content: a 1 MB cap per file, a 4 GB streamed cap per bundle, `yaml.safe_load` only,
path-traversal refusal, id-collision refusal and dropping every `block` thought. Export
refuses `block` thoughts at the source as well.

### D4 - Read-only vaults are refused on every write path

Mounting a vault with `role: read-only` sets the storage facade's read-only flag. Every
public write entry point (capture, metadata and body updates, delete, pending-embedding
repair, reindex) refuses with `VaultReadOnlyError`: a hard refusal, not a soft skip.
`engram doctor --repair` catches the refusal and reports the pending embeddings it skipped on
that vault as an INFO row.

### D5 - Cycle detection by `bundle_id` chain, not by sender

An imported thought's `source` records the chain of bundles it came through
(`bundle:<id> <- bundle:<id> <- ...`). The importer walks every stored thought's chain for the
incoming bundle's `bundle_id` and refuses with `BundleCycleDetected` when it finds it. Every
export gets a fresh UUID-v7 `bundle_id`, so the same person importing between their own
machines is allowed, while an A -> B -> C -> A loop is caught at the third hop.

## Consequences

* **Performance**: cross-vault search queries each vault in turn. At ten vaults or fewer the
  cost is small; beyond that, the doctor row makes the mode visible.
* **Compatibility**: a client that never names a vault sees single-vault behaviour; one that
  passes `filter.vault = "*"` searches every mounted vault.
* **Threat model**: a friend's bundle is treated as attacker-influenceable. The reception
  rules bound what it can do to the vault; they do not make its content true. Text from a
  friend's vault reaches the client's model only through the tools the client calls, and
  `mcp.withhold_bodies_for` decides which tiers' text the model sees
  (`docs/MODEL_BOUNDARY.md`).
* **Operational state**: bundle reports and per-vault locks live under each vault's
  `.indexes/`, which every vault's `.gitignore` excludes from sync.

## Alternatives considered

* **Live git-pull friend-share** - rejected per D3.
* **A per-vault portability gate** - rejected per D2.

## See also

* `docs/MULTI_VAULT_SETUP.md` - operator setup guide.
* `docs/FRIEND_SHARE_GUIDE.md` - the export and import walkthrough.
* `docs/adr/005-sync-coordinator.md` - per-vault sync, which each mounted vault runs on its own.
