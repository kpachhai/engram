# engram - Architecture

How the storage, sync, and MCP layers fit together. Read this if you want to understand engram's internals, contribute, or fork.

## The thesis in one sentence

Markdown files are the source of truth, SQLite + sqlite-vec is a regenerable index, git is the sync mechanism, MCP is the API.

Everything else is consequences of those four choices.

## Components

```
┌──────────────────────────────────────────────────────────────────────┐
│                         MCP-aware AI client                          │
│              (Claude Code, Claude Desktop, custom)                   │
└─────────────────────────────┬────────────────────────────────────────┘
                              │ stdio MCP (JSON-RPC over stdin/stdout)
┌─────────────────────────────▼────────────────────────────────────────┐
│                  engram serve  (proxy mode, default)                 │
│   Byte shuffler stdio ↔ UDS + MCP-aware initialize replay across     │
│   daemon reconnects. Auto-spawns the daemon on first invocation.     │
└─────────────────────────────┬────────────────────────────────────────┘
                              │ Unix Domain Socket
                              │ <vault>/.indexes/engram.sock (0o600)
                              │ + SO_PEERCRED / getpeereid
┌─────────────────────────────▼────────────────────────────────────────┐
│        engram daemon  (one process per vault; long-lived)            │
│  ┌────────────────────────────────────────────────────────────────┐  │
│  │  FastMCP server: build_multivault_server when                  │  │
│  │  extra_vaults_for returns a vault, else build_server           │  │
│  │  ┌──────────────┐  ┌──────────────┐  ┌──────────────────────┐  │  │
│  │  │capture_thought│  │search_thoughts│  │fetch / list / brief │  │  │
│  │  │(routing+gate)│  │(cross-vault)  │  │(get_context)        │  │  │
│  │  └──────┬───────┘  └──────┬───────┘  └──────────┬───────────┘  │  │
│  │         │                 │                     │              │  │
│  │  ┌──────▼─────────────────▼─────────────────────▼───────────┐  │  │
│  │  │              VaultRegistry                               │  │  │
│  │  │  name -> (VaultStorage, role, SyncCoordinator)           │  │  │
│  │  └──────┬───────────────────────────────────────────────────┘  │  │
│  └─────────┼──────────────────────────────────────────────────────┘  │
│            │                                                         │
│  ┌─────────▼──────────────────┐  ┌──────────────────────────────┐    │
│  │   VaultStorage (per vault) │  │   SyncCoordinator (per vault)│    │
│  │   Markdown SoT + SQLite    │  │   debounce + commit + push   │    │
│  │   sqlite-vec + FTS5 search │  │   persistent push queue      │    │
│  │   FastEmbed (BAAI/bge-     │  │   conflict detection         │    │
│  │     small-en-v1.5)         │  │                              │    │
│  └────────────────────────────┘  └─────────────┬────────────────┘    │
└──────────────────────────────────────────────────┼───────────────────┘
                                                   │ git push/pull
                                            ┌──────▼────────┐
                                            │  Git remote   │
                                            │  (GitHub etc) │
                                            └───────────────┘
```

The proxy / daemon split lets **any number of concurrent AI
sessions** attach to the same vault. Each ``engram serve`` invocation
spawns a thin proxy that auto-spawns or attaches to the per-vault
daemon. The MCP wire format observed by the AI client is unchanged.

The ``engram serve --no-daemon`` flag serves the vault from a
single process for embedded use cases. See
[``DAEMON_MODE.md``](DAEMON_MODE.md) for the operator guide and
[``adr/008-daemon-mode.md``](adr/008-daemon-mode.md) for the design
rationale.

## On-disk layout

A vault is a directory:

```
~/.local/share/engram/personal/         # vault root (you choose the path)
├── engram.config.yaml                  # vault config (committed)
├── archive/                            # originals superseded by consolidation or supersede_thought (committed)
├── .gitignore                          # ensures .indexes/ is never committed
├── README.md                           # operator-facing stub
├── thoughts/                           # markdown SoT
│   ├── lesson/
│   │   └── 2026/05/2026-05-04-engram-architecture-<UUID>.md
│   ├── decision/
│   ├── friction/
│   └── ...                             # one subdirectory per canonical prefix
├── .indexes/                           # regenerable; gitignored
│   ├── engram.db                       # SQLite (sqlite-vec + FTS5 virtual tables)
│   ├── engram.db-wal
│   ├── engram.db-shm
│   ├── engram.lock                     # advisory flock (held by daemon)
│   ├── engram.sock                     # UDS (daemon listener; mode 0o600)
│   ├── engram.spawn.lock               # serializes concurrent spawn dances
│   ├── engram.state.json               # daemon PID + hostname + engram version + config snapshot
│   ├── engram.log                      # daemon log (rotated)
│   ├── consolidate/                    # consolidation reports + apply journals
│   └── harvest/                        # harvest review reports, scanned.json, scan + apply locks
└── .engram/                            # local-only operational state (gitignored)
    ├── identity.local                  # per-machine identity overrides
    ├── push-queue.local                # persistent push queue (team vaults)
    └── orphans/                        # auth-failure orphan tarballs
```

Team-vault adds:

```
.engram/team-policy.yaml                # checked-in: prefix allowlist, embedding model lock, stewards
.engram/members.yaml                    # checked-in: enrolled GPG fingerprints
.engram/setup_complete                  # sentinel; idempotency for setup
```

## Frontmatter schema

Every thought is one markdown file with strict YAML frontmatter:

```yaml
---
schema_version: 1                        # forward-compat
id: 01956f63-1234-7890-abcd-ef1234567890 # UUID-v7 (timestamp-prefix)
prefix: Lesson                           # one of 15 canonical values
portability: portable                    # portable | sensitive | block
source: alice                            # capture source (user / agent / import)
created_at: 2026-05-04T14:23:00Z         # immutable
updated_at: 2026-05-04T14:23:00Z         # bumps on edit
fingerprint: 1c2a... (sha256)            # 64 hex; canonical body fingerprint
tags: [hedera, debugging]                # optional
vault: personal                          # vault attribution (multi-vault deployments)
captured_by: 1234567890ABCDEF...         # GPG fingerprint (team vaults only)
supersedes: 01956f60-... (UUID)          # archived thought this one replaced (optional)
links:                                   # typed links to thoughts in the same vault (optional)
  - to: 01956f61-... (UUID)              # the thought linked to
    type: resolves                       # relates_to | resolves | derived_from
entities: [Ada Lovelace, Engine]         # what the thought is about, named by the client (optional)
---

The body content. Plain markdown.
```

The body is human-edited. Edits made in a text editor, in Obsidian, or anywhere else are detected on next `engram serve` startup (fingerprint compare against SQLite); the index re-syncs.

`links` is written by `link_thoughts` and by `metadata.links` on `capture_thought`; it is recorded only on the thought a link starts from, and the `thought_links` table answers the reverse question (which thoughts link here). A link outlives a deleted target, as any frontmatter does, until it is removed. Changing a link rewrites only `links`: `updated_at` stays, since a link does not edit the thought. A link `type` this release does not know (one a later release adds) and extra keys in an entry are read, kept when the links are rewritten, and left out of the index; an entry no release could use (no `to`, or a `to` that is not an id) is ignored with a warning that names the thought (once per thought per process), and dropped the next time that thought's links are rewritten. Because the index holds rows for the known types only, a thought whose only link to a replaced thought (by `supersede_thought` or consolidation) has an unknown type is not found when links are re-pointed and keeps naming the replaced id; when it also has a known-type link to that thought, its file is rewritten and the unknown-type link is re-pointed with the rest.

`entities` names the people, projects, places or things a thought is about. The client names them (`metadata.entities` on `capture_thought`); engram never extracts them. The `thoughts.entities` column mirrors the list so `filter.entity` and `thought_stats.by_entity` can read the index; two names differing only in case or spacing are one entity. See [ENTITIES.md](ENTITIES.md).

## Storage Flow A: capture

The capture flow has a strict ordering contract:

```
1. Validate inputs (prefix, portability, fingerprint).
2. Run team-vault capture gate (if target is team-write):
   a. Refuse if vault is read-only.
   b. Assert local GPG fingerprint is in members.yaml.
   c. Run policy.refuse_or_pass(thought).
   d. Stamp thought.captured_by with the operator's GPG fingerprint.
3. Deduplicate (primary vaults, `capture.dedup_exact`): if the vault already holds
   a thought with the same body fingerprint, add the request's tags, any
   stricter portability, any `metadata.links` and any `metadata.entities` to it, return it with
   `deduplicated: true`, and stop. (Every `metadata.links` target must already be
   in the vault, checked before this step; an unknown one writes nothing.)
4. Embed, then probe the vault for near-duplicates (cosine similarity at or above
   `capture.similar_threshold`) so the response can list them as `similar`.
5. Write markdown file (atomic: tmp + fsync + rename).
6. Insert SQLite row + embedding + keyword row + link rows (one transaction).
7. Optional sync: enqueue on the SyncCoordinator (debounce + commit + push).
```

**Why markdown first:** if SQLite corruption happens later, the markdown is the truth; we can rebuild the index. If we wrote SQLite first and the markdown failed, we'd have a row with no file.

**Embedding is failure-tolerant:** if FastEmbed crashes, the thought is captured with `embedding_status='pending'` and `engram doctor --repair` regenerates it later.

**Deduplication is best-effort:** the fingerprint lookup and the write are not one atomic step, so two concurrent captures of the same content can both be stored. A portability tier is never loosened by a duplicate; the strictest of the indexed, requested and in-file tiers (`block` > `sensitive` > `portable`) wins and is written to both the markdown and the index whenever either differs from it, so a stricter hand edit that has not been reindexed yet is kept, and a file loosened by hand or by a pulled change is tightened again instead of loosening the index at the next reindex. The tags written are the union of the indexed, in-file and requested ones, so tags added by hand are kept and a tag removed by hand is restored. The other frontmatter fields (`source`, `prefix`) are rewritten from the index when a duplicate writes, so run `engram reindex` after editing frontmatter by hand. Team-write captures are never deduplicated, so each member's attribution is kept.

## Multi-vault: roles + routing

A vault has one of three roles:

| Role | Writes? | Cross-vault search? |
|------|---------|---------------------|
| `primary` | yes (default capture target) | yes |
| `read-only` | refused with `VaultReadOnlyError` | yes (with attribution) |
| `team-write` | yes (after capture gate + push hook) | yes (with attribution) |

At most one `primary`; arbitrary number of `read-only` and `team-write`.

The routing dispatcher (`engram.team.routing.resolve_target_vault`) decides where a capture lands when the user has multiple vaults mounted:

1. **`portability=block`** → primary (always; pinned invariant).
2. **`portability=sensitive`** + target's `accept_sensitive=False` → primary.
3. **Explicit `meta.vault` arg** → that name.
4. **`auto_route=true` + matching routing rule** → rule's target.
5. **Otherwise** → primary.

## Sync coordinator state machine

Per-vault git sync runs as one asyncio task. State transitions are validated against an explicit table:

```
IDLE ─enqueue─▶ DEBOUNCING ─timer─▶ COMMITTING ─ok─▶ PUSHING ─ok─▶ IDLE
                                    │                │
                                    ▼ retry          ▼ auth-fail
                              MANUAL_RESOLUTION    AUTH_REQUIRED
```

The full transition table is in `src/engram/sync/coordinator.py:ALLOWED_TRANSITIONS`. Disallowed transitions raise `SyncError` rather than silently advancing.

**Debouncing:** captures within `debounce_window_seconds` (default 60s) are coalesced into a single commit. A `max_deferral_seconds` ceiling (default 5min) ensures continuous activity still flushes.

**Push retry + persistent queue:** team-write vaults keep a persistent push queue at `<vault>/.engram/push-queue.local`. Engram restart replays pending pushes from disk. Auth-failure during push moves affected files to an orphan tarball under `<personal>/.engram/orphans/` for the operator's `engram team-vault orphan-recover` flow.

## Two-layer security boundary (team vaults)

The team-vault model uses two independent enforcement layers:

| Concern | Client-side gate | Server-side hook |
|---------|------------------|------------------|
| `block` portability | refuses at routing dispatcher | refuses at push (defense-in-depth) |
| Member enrollment | refuses at capture gate | n/a (push fails on its own when fingerprint not in members.yaml) |
| Prefix allowlist | refuses at capture gate | refuses at push |
| Source allowlist | refuses at capture gate | refuses at push |
| `captured_by` ↔ committer match | n/a (set by gate) | refuses at push |
| `.indexes/` containment | `.gitignore` | refuses at push |
| Force-push refusal | engram strips `--force` flags | `denyNonFastForwards` + hook check |
| Steward-only mutation of policy / members | n/a | refuses at push if committer not in stewards |

A client-side bypass (older client, hand-edited markdown, forked engram) does NOT breach the boundary because the server-side hook catches it.

The hook is a stdlib-only Python 3.10+ script at `src/engram/team/server_hooks/pre_receive.py`. It is COPIED to the team-vault remote's `hooks/pre-receive` by the operator at setup time; engram does not require Python on the git host (the hook can run on any host that has Python 3.10+).

## Process model: proxy + daemon

``engram serve`` runs in **proxy mode** by default:
a short-lived process that connects to (or auto-spawns) a per-vault
**daemon** over a Unix Domain Socket. The daemon owns the long-lived
resources (``VaultLock``, ``VaultStorage``, ``SyncCoordinator``,
``FastEmbedProvider``, ``FastMCP``) and accepts N concurrent proxy
connections sharing one vault.

### Why this exists

A vault is owned by whichever process holds its advisory lock. Without a
daemon, a second session against the same vault would fail with
``LockError``, and two client sessions on one personal vault are an
ordinary way to work. With the daemon owning the vault, every session is
a proxy, and the proxy is still ``engram serve`` from the AI client's
point of view, so no MCP config changes.

### Topology

- **One daemon per vault.** The daemon for a primary vault also mounts
  any configured read-only or team-write extras, with the same
  multi-vault semantics as a single process.
- **N proxies per daemon.** Each AI session gets its own proxy
  process. On the hot path the proxy is a pure byte-shuffler between
  stdio (toward the AI) and UDS (toward the daemon). It also
  observes - without modifying - client→server frames to cache the
  latest MCP ``initialize`` + ``notifications/initialized`` so the
  session can be replayed transparently to a freshly-restarted
  daemon after a mid-session UDS EOF, avoiding the JSON-RPC
  ``-32602`` "server not initialized" trip on the very next request.
  Two limits stop it retrying forever: each reconnect makes at most
  three connect attempts, and the proxy reconnects after at most three
  sessions in a row that end before the daemon sends a byte (a session
  whose replayed ``initialize`` was answered does not count). Past
  either one it exits non-zero, first answering a still-unanswered
  ``initialize`` with an error that names the daemon log.
- **No network listener.** UDS is local IPC, mode 0o600, plus
  ``SO_PEERCRED`` (Linux) / ``getpeereid`` (macOS) on every accepted
  connection. Same-UID is the trust boundary.
- **Auto-spawn + auto-idle-shutdown.** The first ``engram serve``
  forks the daemon and waits for ``ready\n`` on a readiness pipe.
  After the last proxy disconnects, the daemon idles for
  ``daemon.idle_shutdown_seconds`` (default 30s), then exits
  cleanly. On shutdown, the daemon issues ``PRAGMA
  wal_checkpoint(TRUNCATE)`` before closing the SQLite connection so
  the WAL is fully flushed to the main database file; this prevents
  stale WAL/SHM state from causing ``SQLITE_IOERR`` in the next
  daemon startup. The next ``engram serve`` re-spawns it
  transparently.
- **Process group isolation.** After fork, the daemon calls
  ``os.setsid()`` to place itself in a new session, detaching from
  the proxy's process group. This ensures that SIGTERM sent to the
  proxy's PGID (e.g. on Claude Code session close) does not reach the
  daemon. File descriptors 1 and 2 are redirected to ``/dev/null``
  after fork for the same reason - the inherited stdout would trigger
  ``BrokenPipeError`` in the rich console handler once the proxy exits.
- **``--no-daemon`` escape hatch.** ``engram serve --no-daemon``
  serves the vault from one stdio process for one-shot scripts,
  embedded use cases, or debugging.

### What callers see

| Caller | Behaviour |
|---|---|
| AI client (Claude Code etc) | a stdio MCP server, as with any other |
| Operator running `engram serve` | the proxy attaches to the daemon, or spawns one |
| Concurrent sessions | each gets its own proxy; all share one daemon |
| First-session latency | ~1-2s to spawn a cold daemon (mostly the FastEmbed load); later sessions attach at once |
| `--no-daemon` | takes `VaultLock` itself, so it and a daemon exclude each other; whichever holds the lock first wins |

See [``DAEMON_MODE.md``](DAEMON_MODE.md) for the operator guide
(start/stop/status/logs, config knobs, troubleshooting) and
[``adr/008-daemon-mode.md``](adr/008-daemon-mode.md) for the design
rationale (per-vault topology, UDS-over-HTTP, the FastMCP dispatch
compat shim).

## MCP API surface

Ten tools by default, stable within a major version:

| Tool | Purpose | Side effects |
|------|---------|--------------|
| `capture_thought` | Write a new thought | markdown + SQLite + (optional) embedding + (optional) sync enqueue |
| `search_thoughts` | Top-k search; `mode` is `auto` (default), `hybrid`, `semantic` or `keyword`; optional `recency_half_life_days`, `expand_links` and character budgets (`max_chars`, `max_chars_per_result`) | none |
| `list_thoughts` | Filtered + sorted + paginated list (`filter.unresolved` finds what no `resolves` link closes, `filter.entity` what names an entity); optional character budgets | none |
| `thought_stats` | Aggregate counts, including `by_entity` | none |
| `fetch` | Lookup by id, with the thought's `links` and `backlinks` | none |
| `delete_thought` | Delete a thought by id (mandatory two-call confirm contract) | unlinks markdown + deletes SQLite row + embedding + enqueues git commit |
| `supersede_thought` | Replace a thought whose fact changed; the original is archived, not deleted | new markdown + SQLite row + embedding; moves the original to `archive/`, removes its rows; re-points links to it; enqueues git sync |
| `link_thoughts` | Add or remove a typed link (`relates_to`, `resolves`, `derived_from`) between two thoughts in one vault | rewrites the `links` frontmatter of the `from` thought + its link rows; enqueues git sync |
| `verify_thought` | Record that a thought's sources were checked: bumps their `checked_at`, optionally adds sources and sets `recheck_after`, `recheck_when` or a Decision's `status` | rewrites the provenance frontmatter only (`updated_at` stays); enqueues git sync |
| `get_context` | Compact session brief (core thoughts, open loops, recent decisions, matches for an optional `query`); `block` thoughts never, `sensitive` only with `include_sensitive`; optional `max_chars` budget | none |

Two more are off by default; `mcp.serve_memory_files: true` and
`mcp.serve_search_collections: true` in the per-user config serve them:

| Tool | Purpose | Side effects |
|------|---------|--------------|
| `memory_files` | View, create, edit, delete and rename files under `/memories`; each file is a `Note` thought tagged `memory-file` whose path is its `legacy_id` | a write rewrites, captures or deletes a thought's markdown + SQLite row + embedding; enqueues git sync |
| `search_collections` | Keyword (BM25) search over configured folders engram indexes but does not own; each hit gives a path, heading, line range and the folder's `contexts`, never a thought ([ADR 014](adr/014-external-collections.md)) | none; reads each collection's index read-only |

`engram serve` builds the server with `build_multivault_server`, whose search
spans every mounted vault, only when `extra_vaults_for` in
`src/engram/cli/serve.py` returns a vault: an entry whose name differs from the
served vault's `vault_name` in the per-user `vaults:` list, whether or not its
path exists, and the served vault is itself one of the listed vaults. Otherwise
it uses `build_server`. `engram serve` serves the same ten tools whether or not
a second vault is mounted, plus the optional ones that are turned on.

The `delete_thought` tool takes a required `confirm: bool`. AI clients
MUST call once with `confirm=False` to obtain a metadata + body-preview
response, show that preview to the user, and only call again with
`confirm=True` after explicit approval. Unknown ids return
`deleted: false` with a `"Not found"` message (not an error).

`supersede_thought(id, content, metadata?)` writes `content` as a new thought whose
frontmatter records `supersedes: <old id>`, then moves the original to
`<vault>/archive/` (the directory consolidation uses) with `superseded_by` and
`archived_at` added, and removes its index, embedding and keyword rows. The new
thought keeps the original's prefix and tags unless the request sets them, and
takes its `source` from the request or the server's default user as a capture
does; its `portability` is the strictest of the original's tier and the tier the
request resolves to, so it is never looser. It never deduplicates. The order is
new markdown, archive move, row delete, so an interrupted call can leave both
thoughts live (the new one carrying `supersedes`) but never loses either. In the
multi-vault server it acts on the primary vault; an unknown or already-archived
id, a read-only vault, an id held only by another mounted vault, or any other
vault error returns `superseded: false` with a message that says no replacement
was written. An id that was itself superseded is named with its replacement
(`<id> was superseded by <new id>; use that id`), as it is by `link_thoughts` and
by `metadata.links` on `capture_thought`; the replacement is found by following
`superseded_by` through the vault's `archive/` to the thought that is live now. If the replacement was written but the original then could not be
archived, the message says so and `new_id` names the live replacement. There is no CLI form: it would have to
refuse while the daemon holds the vault. Links survive a supersede: the new
thought records the original's links plus `metadata.links`, and every link
another thought records to the original is pointed at the new thought (that
file's `links` frontmatter is rewritten, then its rows), so a superseded
Resolution still resolves its Friction and a superseded Friction keeps its
Resolution. A linking file that cannot be rewritten is skipped and the response
message names that thought. Re-pointing runs after the archive move, so a crash
between the two leaves links naming the archived id; `engram doctor` reports them
in its `link_index_consistency` row and `engram reindex` points them at the
replacement (the linking file first, then its rows). The archive is
`<vault>/archive/` for supersede, consolidation and doctor alike, also when
`thoughts_dir` sits deeper in the vault.

`link_thoughts(from_id, to_id, link_type?, remove?)` adds (or removes) one typed
link: `relates_to` (the default), `resolves` (a Resolution closes a Friction) or
`derived_from`. The link is written to the `from` thought's `links` frontmatter
first and its `thought_links` rows second, and the file is queued for git sync.
Both thoughts must be in the same vault (the primary vault in the multi-vault
server): a link never crosses vaults. `changed: false` with a message covers a
link already present, a link to remove that is not there (removing a link whose
target was deleted works), and the refusals: an unknown id, a self-link, a
read-only vault. `fetch` lists a thought's `links` and `backlinks` from its own
vault's index, and `list_thoughts(filter={"prefix": "Friction", "unresolved":
true})` lists the Frictions that no `resolves` link closes (`unresolved: false`
lists the closed ones). Like `supersede_thought` it has no CLI form.

Links never cross vaults, and `engram move-thought <vault>/<id> --to <vault>`
does not carry them: the moved thought arrives in the target vault with no
`links`, its rows in the source vault go with it, and links other thoughts in
the source vault record to it keep naming its id, which that vault no longer
holds (`fetch` lists them as stored). Remove those with
`link_thoughts(from_id, to_id=<moved id>, link_type, remove=True)` (primary
vault) or by editing the `links` frontmatter and running `engram reindex`, and
re-create any links the moved thought needs in its new vault.

`search_thoughts` ranks by `mode`. `semantic` orders by cosine similarity of
embeddings; `keyword` orders the thoughts matching any query term by BM25 over
the `thought_fts` table; `hybrid` fuses the two rankings with Reciprocal Rank
Fusion (`k = 60`, equal weights); `auto`, the default, runs `hybrid` when a word
in the query looks like an identifier and `semantic` otherwise. The facade
`VaultStorage.search` defaults to `semantic`; `auto` is the MCP default. A
filter returns up to `k` matching rows even when none of them is among the
vault's nearest neighbours. Each result carries
`similarity` (cosine), `score` (the value the list is ranked by) and
`matched_by`, and the response names the mode that ran as `search_mode`. A
multi-vault search merges vaults by the mode's own key (similarity, fused
score, or rank within each vault for `keyword`). `expand_links` (hybrid only,
accepted with `auto` and applied when the query routes to hybrid, refused with
`semantic` or `keyword`, like `recency_half_life_days`) adds the thoughts one
link away from the top results, in either direction, up to `k // 2` of them,
each at half the score of the result it is linked to (or at its own fused score
when that is higher, for a thought the ranking already placed below the top `k`)
and with `"link"` added to its `matched_by`, then cuts the list back to `k`, so
a neighbour appears only when its score beats the weakest result kept. A
neighbour must pass the request's
filter as a fused row does (the multi-vault portability push-down and the
pending-embedding exclusion included), and each vault expands through its own
links before the cross-vault merge. See
[``adr/010-hybrid-retrieval.md``](adr/010-hybrid-retrieval.md) for the design
and [``RETRIEVAL_EVAL.md``](RETRIEVAL_EVAL.md) for the measurements.

`search_thoughts` and `list_thoughts` accept `max_chars` (cap on the
characters of all result bodies together; minimum 200) and
`max_chars_per_result` (cap on any one body; minimum 50). Bodies are cut after
ranking or paging and never reordered: a body that is cut ends with ` [...]`,
the first result is always returned, and the response lists the shortened and
left-out ids in `truncated_ids` and the count left out in `omitted_for_budget`.
`total_found` and `total_count` still count every match. When paging
`list_thoughts` with a budget, advance `offset` by the number of results
returned, not by `limit`: the results left out are the end of the page. A row in
`truncated_ids` keeps the stored `fingerprint`, which no longer matches its
trimmed `content`; fetch the thought by id for the full body or a matching
fingerprint.

**API stability commitment:** these signatures and field shapes are stable within a major version. Only non-breaking additions (new optional fields, new optional filter dimensions, new tools) are permitted. Breaking changes, a changed default included, warrant a new major version.

## Session brief

`get_context` and `engram brief` return the same brief, assembled in
`src/engram/context/` by `engram.context.build_brief` in four sections: Core
(the newest thoughts of the standing prefixes), Open loops (action items and
parked work no `resolves` link closes), Recent (decisions and lessons updated
lately) and Relevant (matches for a query), within a character budget. `block`
thoughts never appear; `sensitive` ones only on request. The `brief:` block of
the per-user config sets the prefixes, counts and budget. With
`brief.open_max_age_days` set, open loops older than that collapse into one
counting line.

The tool runs in the daemon over `VaultStorage` and embeds its query, so
Relevant ranks by meaning when the embedder answers and by keyword when it does
not. The CLI runs beside the daemon, which owns the vault, so it never opens a
writable connection: it reads through `engram.context.reader.ReadOnlyVaultReader`
over `open_connection_readonly`, loads no embedding model and ranks Relevant by
keyword. `engram brief --format claude-hook` is a Claude Code SessionStart hook
that never fails the session; see [`CLAUDE_CODE_HOOKS.md`](CLAUDE_CODE_HOOKS.md).

`build_brief` does no I/O of its own. When harvest proposals wait for
review, the caller counts them with `engram.harvest.report.count_pending_proposals`
over the vault's index directory and passes the count in; above 0 the header gains
a second line, which counts toward the budget. `get_context` counts the primary
vault's reports. No output field changes: the count appears only in `text`.

## Identity model

Three identity surfaces, depending on context:

1. **`default_user`** - for personal vaults, the free-form source attribution string. Resolved from per-user config; failing that, from `github_username` in the optional `~/.config/devkit/identity.json` (a machine-local file most installs will not have); failing that, from `$USER`.
2. **`captured_by`** - for team vaults, the GPG primary fingerprint (40 hex; canonical upper-case). Set by the team-vault capture gate before write.
3. **`stewards`** - list of GPG fingerprints in `team-policy.yaml` with disaster-recovery + policy-mutation + member-mutation + redaction permission.

GPG identity is discovered via `gpg --list-secret-keys --with-colons`; the colon-format walker resolves subkeys back to their primary so `git verify-commit` outputs map to the canonical fingerprint stored in `members.yaml`.

## Consolidation

``engram consolidate`` curates the semantic index without touching the
episodic record: near-duplicate clusters merge into provenance-marked
distilled thoughts and the superseded originals move to ``archive/``
(git-tracked, bodies untouched, invisible to reindex); their typed links move
to the thought that replaced them. Report mode is a
read-only pass safe beside a live daemon; ``--apply`` is a
daemon-stopped one-shot that holds the vault lock for its full run. See
[``CONSOLIDATION.md``](CONSOLIDATION.md) for the operator guide and
[``adr/009-consolidation.md``](adr/009-consolidation.md) for the design
rationale.

## Harvest

`src/engram/harvest/` turns agent session transcripts into proposed thoughts that
wait for review. `engram harvest scan` streams session transcripts through the
reader that knows their format (`transcripts.py`; see [Adapters](#adapters)), proposes marked paragraphs and earlier `capture_thought` calls
(`extract.py`) and redacts secret-shaped strings (`redact.py`); it asks no
model. The scan opens the index
read-only, only to mark duplicates of stored thoughts, and writes a review report
(`scan.py`, `report.py`). `engram harvest apply` re-checks the selected proposals
for duplicates, again read-only, then captures the accepted ones through
`engram serve` into the vault the scan ran for, so every write reaches the daemon
that owns the vault (`apply.py`); harvest itself never opens a writable connection. Harvest is
CLI-only and adds no MCP tool.

Its state is per machine, in `<vault>/.indexes/harvest/`: the reports
(`report-<id>.json`), the scan state (`scanned.json`, which makes a repeated scan
propose nothing new), the scan lock (`scan.lock`) and one apply lock per report
(`report-<id>.json.lock`). The directory sits under `.indexes/`, which is ignored
by git in every vault, so transcript excerpts are never committed or synced.
`engram harvest scan --format claude-hook` runs as a Claude Code SessionEnd or
PreCompact hook. See [`HARVEST.md`](HARVEST.md) for the operator guide and
[`adr/011-review-gated-capture.md`](adr/011-review-gated-capture.md) for the
design rationale.

## Adapters

The core names no client. What is particular to one lives at the edge, behind an
interface the core defines:

- **Transcript readers.** `harvest/transcripts.py` defines `TranscriptReader`: a
  `name`, `identifies(line)` to recognise the format, and `read(line, n, parsed)` to
  turn a line into turns and capture calls. The readers are found at run time
  through the `engram.transcript_readers` entry-point group, in name order. engram
  ships two in `src/engram/adapters/` (`claude-code` and `codex`); a reader for
  another client can ship in its own package and register under the same group,
  with nothing in engram changed. A reader that will not load, is not a reader, or
  repeats another's name stops the harvest with an error naming it, rather than
  being skipped.
- **The Claude Code plugin.** `integrations/claude-code/` packages the generic CLI
  and MCP server for Claude Code: its `.mcp.json` runs `engram serve`, its one hook
  runs `engram brief`, and its `weekly-review` skill drives the review commands. It holds only manifests and short shell scripts, ships in the
  git repository rather than the wheel, and is described in
  [CLAUDE_CODE_HOOKS.md](CLAUDE_CODE_HOOKS.md#install-the-claude-code-plugin).

The CLI composes these and may name a client (the `claude-hook` output format of
`brief` and `harvest scan` is Claude Code's hook protocol). Below it, no module
names a client or imports an adapter; `tests/adapters/test_transcript_readers.py`
checks both.

## No model calls

engram calls no model. engram's MCP tools are deterministic, consolidation
reports contradiction candidates without judging them, and harvest extracts with
fixed rules. The client's own model reads what engram returns and decides what
to capture. The one model engram runs is the on-device embedder, whose weights
download only on `engram doctor --download-model`. `tests/test_no_vendor_sdks.py`
fails on an import of a model vendor's SDK, and an offline guard blocks sockets
across the test suite. See [docs/MODEL_BOUNDARY.md](MODEL_BOUNDARY.md).

## Doctor + diagnostics

`engram doctor` runs probes that map 1:1 to startup-time checks:

- Git version, branch alignment, conflict markers, cloud-sync drift, `.indexes/` gitignore, signed-commits, autocrlf, submodule containment, GPG agent reachability.
- Multi-vault: at-most-one-primary, vault-path collision, embedding-model uniformity.
- Team-vault: member enrollment, pending push queue depth, membership revocation, policy-violation orphans, branch-drift, stale serve config.
- Daemon: liveness, socket permissions, stale socket, log rotation, uptime, UDS path length, version match against the installed CLI, config drift against the running process. See [DAEMON_MODE.md](DAEMON_MODE.md).

Each probe maps to a stable string code (see `src/engram/diagnostics/check_codes.py`). Codes are part of the public API - operators script against them.

Each row reports one of four statuses. `OK` and `SKIP` both exit clean; `WARN` exits 1, `FAIL` exits 2. `SKIP` is not a pass: it means the probe's precondition was absent - the vault is not a git working tree, no daemon is listening, no consolidation has ever run - so the row answered nothing. Rendering the two alike is how "20 ran and 14 did not" reads as "34 passed", so the closing summary line prints the size of every bucket and a run that exits 0 with skipped rows says so on its verdict line rather than claiming all-green.

The exit code itself still cannot tell those two apart, and it stays that way on purpose: it is a published contract that wrappers and CI jobs branch on, so it does not move without a version bump. `engram doctor --strict` is the opt-in that exits 3 when any row did not run. A report holding no rows at all is the one case that fails in both modes, exiting 2: a diagnostic that examined nothing cannot certify anything.

## Embedding model

`BAAI/bge-small-en-v1.5` is the pinned default. 384-dim. ~130MB model file. Runs on CPU in milliseconds via FastEmbed. Local; no API calls.

The embedding model is recorded in the SQLite settings table on first capture. Subsequent opens with a different model raise `EmbeddingModelMismatch` until you run `engram reindex --full`, which regenerates every embedding under the model named by the `embedding_model` config key.

Multi-vault deployments require all vaults to agree on the embedding model - cross-vault similarity scores are not comparable across embedding models.

## What's regenerable, what's not

| Layer | Regenerable | Source of truth |
|-------|-------------|------------------|
| Markdown files | NO (source of truth) | Themselves |
| SQLite index | YES (`engram reindex`) | Markdown |
| Embeddings | YES (`engram reindex` or `doctor --repair`) | Embedding model + body |
| Keyword index (`thought_fts`) | YES (`engram reindex` repairs missing, stray and changed rows; `engram reindex --full` rewrites every row; `engram doctor` reports drift as `fts_index_consistency`) | Markdown |
| Link index (`thought_links`) | YES (`engram reindex` brings each thought's rows to its `links` frontmatter and points links to a superseded thought at its replacement; `engram reindex --full` rewrites every row; `engram doctor` reports drift, and links that still name a superseded thought, as `link_index_consistency`) | Markdown (`links` frontmatter) |
| Push queue | NO (durable on disk) | Itself |
| Orphan tarballs | NO | Themselves |
| Members.yaml + team-policy.yaml | NO (checked-in) | The team's git remote |

If `.indexes/engram.db` corrupts, you can rebuild it in a single command. The index records its schema version (`PRAGMA user_version`), and an open refuses an index built with another version, naming `engram reindex --full`: the index is never upgraded in place, only rebuilt from the markdown. If a markdown file goes missing, it's gone - but `git log` recovers the prior version.

## File-naming conventions

`thoughts/<prefix-lowercase>/<YYYY>/<MM>/<YYYY-MM-DD>-<slug>-<UUID-tail>.md`

Example: `thoughts/lesson/2026/05/2026-05-04-engram-architecture-1234abcd.md`

The slug is derived from the first ~80 characters of the body; the UUID tail keeps filenames unique even when slugs collide. Year/month subdirectories keep the per-prefix dir from getting unmanageably large at 10K+ thoughts.

## Frontmatter schema drift handling

When engram reads a markdown file, the frontmatter is validated against the strict Pydantic schema. Drift falls into four categories:

1. **Missing required field:** structured warning, file is skipped (not indexed).
2. **Schema-version mismatch:** missing `schema_version` is treated as `1` for back-compat (a hand-edit might omit it).
3. **Unknown extra field:** preserved on round-trip (write-side serializer keeps the field, allows future schema additions).
4. **Type violation:** structured warning, file is skipped.

All drift surfaces in `engram doctor` so operators can clean up.

## Forward compatibility

The `schema_version` integer in every thought's frontmatter lets future versions of engram up-convert old files on read. A markdown file written by today's engram (`schema_version: 1`) MUST be readable by every future engram. New schema versions add fields with safe defaults; existing fields are never removed.

This is the contract that makes "your data outlives every vendor" actually true: even if engram itself is forked or replaced, the markdown corpus loads in any future tool that respects the schema.

## See also

- `docs/adr/` - Architecture Decision Records for each major design choice.
- `docs/QUICKSTART.md` - five-minute install + first capture.
- `docs/USE_CASES.md` - five concrete personas with example flows.
- `docs/COMPARISONS.md` - engram vs Mem0, Letta, basic-memory, Obsidian, engraph, TencentDB Agent Memory.
- `docs/MULTI_VAULT_SETUP.md` - role taxonomy + per-user config layout.
- `docs/MULTI_MACHINE_SETUP.md` - git-based sync across personal devices.
- `docs/FRIEND_SHARE_GUIDE.md` - bundle export / import flow.
- `docs/TEAM_BRAIN_GUIDE.md` - shared team vault setup + policy + revocation.
- `docs/MODEL_BOUNDARY.md` - engram calls no model; what the client's model sees.
- `docs/DAEMON_MODE.md` - daemon-mode operator guide.
- `docs/CLAUDE_CODE_HOOKS.md` - the memory brief as a Claude Code SessionStart hook, and harvest as a SessionEnd and PreCompact hook.
- `docs/HARVEST.md` - propose memories from session transcripts, review them, apply the accepted ones.
