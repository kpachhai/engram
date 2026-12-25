# Multi-vault setup

Engram supports multi-vault hosting: one engram process serves N
vaults under different roles, including a `team-write` role for
shared team vaults. The "engram process" that holds your mounted
vaults is the per-vault **daemon** (auto-spawned by `engram serve`);
each AI session attaches as a thin proxy. The daemon for a primary
vault mounts its read-only and team-write extras in-process, exactly
as `engram serve --no-daemon` does.

This guide covers the per-user config layout, role semantics, and
the offline-preparation flow (so you don't get caught downloading
an embedding model the first time you try to capture a thought
without network).

## Concepts

* **Primary vault**: the vault that accepts captures by default.
  Exactly one primary per daemon (i.e. per `engram serve` invocation
  in `--no-daemon` mode, or per the per-vault daemon in proxy mode).
* **Read-only vault**: a mirror of someone else's vault, imported
  via `engram import`. Search includes it (with attribution); writes
  refuse with `VaultReadOnlyError`.
* **Team-write vault**: a shared team vault that accepts
  writes from multiple operators after passing a capture-time
  client-side gate (member-enrollment + policy refuse-or-pass) AND
  a push-time server-side `pre-receive` hook. Requires `remote_url`.
  See `TEAM_BRAIN_GUIDE.md` for the full setup walkthrough.
* **Vault registry**: in-process resolver that binds each vault's
  logical `name` to its open storage + role + sync coordinator. The
  registry is the canonical enforcement point for two invariants:
  no two vaults realpath-collide, and at most one is primary.

## Role taxonomy

| Role | Writes? | Cross-vault search? |
|------|---------|---------------------|
| `primary` | yes (default capture target) | yes (own only) |
| `read-only` | refused with VaultReadOnlyError | yes (with attribution) |
| `team-write` | yes (after capture gate + push hook) | yes (with attribution) |

## Per-user config layout

Edit `~/.config/engram/config.yaml` with the `vaults:` list:

```yaml
default_user: your-username
vaults:
  - name: personal
    path: ~/.local/share/engram-vaults/personal
    role: primary
  - name: alice-shared
    path: ~/.local/share/engram-vaults/alice-shared
    role: read-only
  - name: work-readonly
    path: ~/.local/share/engram-vaults/work-mirror
    role: read-only

aggregator:
  min_per_vault_results: 3
  aggregate_timeout_seconds: 5.0
  force_sequential: false

capture:
  dedup_exact: true        # identical content in a primary vault is stored once
  similar_threshold: 0.90  # cosine similarity (0.5 to 1.0) that counts as "similar"
  similar_max: 3           # most `similar` thoughts a capture lists; 0 turns them off
  resolve_candidates_max: 3  # open loops a Resolution capture offers to close; 0 turns them off
```

Validation rules (enforced at config load):

* Exactly zero or one primary vault.
* No two `path:` values resolve to the same realpath (symlinks are
  followed).
* No two vault `name:` values collide (case-sensitive exact match).

## First-time offline preparation

The default embedding model
(`BAAI/bge-small-en-v1.5`) downloads only when you ask for it; no other
command fetches it. Fetch it once, while online:

```bash
engram doctor --download-model
```

The doctor command walks every configured vault and:

* Refuses if the embedding model isn't yet on disk and you're offline.
* Surfaces which vaults are mounted, their role, and the active
  aggregator mode (`ATTACH` vs `SEQUENTIAL`).

## Mounting a friend's vault as read-only

Two flows exist:

1. **Bundle import** (recommended; see
   [`FRIEND_SHARE_GUIDE.md`](./FRIEND_SHARE_GUIDE.md)). The bundle
   import gate enforces path-traversal refusal, per-file 1 MB cap,
   per-bundle 4 GB streaming, YAML safe-load, and
   `portability=block` filtering.
2. **`engram clone-vault <url> <local-path>`**. This runs
   `git clone --no-checkout` then removes
   `.git/hooks/` before the checkout phase fires them. After
   cloning, register the vault in `~/.config/engram/config.yaml`
   under `role: read-only`.

## Cross-vault search

The MCP `search_thoughts` tool defaults to the primary vault. To
search across all mounted vaults, pass `filter.vault = "*"`:

```json
{
  "query": "embedding model drift",
  "k": 10,
  "filter": { "vault": "*" }
}
```

To search one other vault, pass its name (`"vault": "alice-shared"`); to search several, pass a list of
names. A list that names the primary and another vault searches the primary by the cross-vault
rules below.

The result set carries `vault` attribution per row. The aggregator
applies the portability invariant
(`block` NEVER appears regardless of any flag; `sensitive` only when
`include_sensitive=True`) at the SQL push-down layer.

## Per-vault floor

The aggregator's `min_per_vault_results` (default 3) guarantees
every mounted vault contributes at least three results to a
cross-vault search regardless of ranking. This prevents
a small vault from drowning under a much larger primary's results.
The remaining slots up to `k` fill from a global ranking in the
search mode's own order: cosine similarity for `semantic`, the
fused score for `hybrid`, and the rank within each vault for
`keyword` (BM25 scores from different vaults are not comparable).

## Doctor checks the multi-vault config

`engram doctor` runs the multi-vault checks per `docs/adr/006-multi-vault-and-bundles.md`:

| Code | When it fires |
|---|---|
| `multiple_primary_vaults` | FAIL when more than one vault declares `role: primary` |
| `vault_path_collision` | FAIL when two vaults resolve to the same realpath |
| `embedding_model_mismatch_across_vaults` | FAIL when vaults disagree on model + dim |
| `aggregator_mode` | INFO row showing ATTACH or SEQUENTIAL |
| `friend_vault_block_thought_present` | FAIL when a read-only vault carries `portability=block` |
| `user_config_vault_name_mismatch` | WARN when a vault's `name:` in `~/.config/engram/config.yaml` differs from the `vault_name:` in its own `engram.config.yaml` |

## Local two-machine smoke test

The single-machine smoke test (clone the same source vault into
two directories, run `engram serve` against each, exchange captures
via git push/pull) extends naturally to the multi-vault case:
configure both machines with the same `vaults:` list, where one
machine's primary is the other machine's read-only mirror. Captures
still flow through git; multi-vault adds that doctor and search now
see the read-only mirror as a separate vault with attribution.

## See also

* [ADR 006](./adr/006-multi-vault-and-bundles.md) - multi-vault design rationale.
* [DAEMON_MODE.md](DAEMON_MODE.md) - the per-vault daemon process that owns the mounted-vault set.
* [`FRIEND_SHARE_GUIDE.md`](./FRIEND_SHARE_GUIDE.md) - bundle export
  / import workflow.
* [`MODEL_BOUNDARY.md`](./MODEL_BOUNDARY.md) - engram calls no model; what the client's model sees.
* [`MULTI_MACHINE_SETUP.md`](./MULTI_MACHINE_SETUP.md) - single-vault
  multi-machine sync baseline this builds on.
