# Changelog

All notable changes to engram are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `bench/lesson_match.py`, a measurement of whether past lessons fit new prompts well enough to
  come up by themselves. It runs over synthetic data, or read-only over your own vault and
  Claude Code prompts. Nothing in engram raises lessons by itself, and a
  real run argued against building it; see [LESSON_MATCH.md](docs/LESSON_MATCH.md).

### Fixed

- `search_thoughts` with `filter.vault` set to one other mounted vault now searches that vault.
  It used to search the primary and find nothing. The result follows
  the cross-vault rules: `portable` thoughts only.
- Required parameters of `delete_thought`, `supersede_thought`, `link_thoughts` and
  `verify_thought` now reach the client with their descriptions.

## [2.0.0] - 2026-12-22

Two optional MCP tools are now off by default. The store is unchanged: 2.0.0 reads and writes
the same markdown and the same index version as 1.x, so no reindex is needed.

### Upgrading from 1.x

- **`memory_files` and `search_collections` are no longer listed unless you ask for them.**
  Nothing errors: a client just stops seeing the tools. No data is lost; memory files stay
  thoughts that `search_thoughts` finds and sync carries, and collections stay searchable with
  `engram collections search`.
- **To keep them**, upgrade first, then add the ones you use to `~/.config/engram/config.yaml`:

  ```yaml
  mcp:
    serve_memory_files: true
    serve_search_collections: true
  ```

- **Run `engram daemon stop` after upgrading and after changing these keys**, then restart the
  client; a running daemon keeps its old code and tool list.
- **`engram doctor` warns** (`optional_tools`) when a machine has memory files or configured
  collections and the matching key is not set. Setting it to `true` or `false` clears the
  warning.
- **Going back to 1.x: remove both keys first.** Releases before 2.0.0 do not know them and
  refuse a config that has them.
- **The Claude Code plugin stops harvesting on its own** (see Changed). Add the hooks by hand
  if you relied on them.
- **Python 3.11.4 is the new minimum.**

### Security

- **Zip-based documents are capped when unpacked.** `engram ingest` refuses a `.docx`, `.xlsx`,
  `.pptx` or `.epub` whose members add up to more than ten times `--max-bytes` uncompressed,
  before a converter unpacks it.
- **CI actions are pinned to commit SHAs**, each with its version tag in a comment.
- **engram's standard-library log lines go through the configured `log_level`, `log_format` and
  secret redaction**, on stderr for `engram serve --no-daemon` and in the daemon log file. The
  daemon log's text lines change form.
- **Re-vendored the PII and planning-vocabulary gates.** Employer brands are read from an
  `employer_brands` array, the ratchet fails when its scanner cannot run, and `revendor.sh`
  checks source hashes against a manifest; a manifest with a malformed line is refused.

### Added

- `engram init` writes `~/.config/engram/config.yaml` when none exists (`--no-user-config`
  skips it).
- `capture_thought` returns `resolve_candidates` for a new Resolution with no `resolves` link
  (`capture.resolve_candidates_max`, default 3).
- `brief.open_max_age_days` collapses older open loops into one line (off by default).
- `mcp.serve_memory_files` and `mcp.serve_search_collections` decide whether those tools are
  registered.
- `engram doctor` row `optional_tools`, shown only when one of those tools has data here and
  its key is not set.

### Changed

- **Breaking: the default MCP tool set is ten tools, not twelve.** `mcp.serve_memory_files` and
  `mcp.serve_search_collections` default to `false`
  ([ADR 002](docs/adr/002-mcp-tool-surface.md)).
- **Every MCP tool description is written once**; the multi-vault server appends a multi-vault
  note, and `fetch` now states `thought: null` for an unknown id in both.
- **The Claude Code plugin no longer registers the `SessionEnd` and `PreCompact` harvest
  hooks.** Add them by hand per docs/CLAUDE_CODE_HOOKS.md.
- **Install commands use git+https.**
- **Python 3.11.4 or later is required.** Recovering an orphaned team vault extracts its
  archive with tarfile's `data` filter, which Python 3.11.0-3.11.3 lack; on Debian 12's stock
  Python 3.11.2 it failed with a TypeError. The lock no longer solves for Emscripten.
- **click is capped below 9**, beside the typer cap: typer below 0.26 imports Click APIs that
  Click 9 removes. Dependabot now ignores versions past every deliberate cap (onnxruntime, mcp,
  fastmcp, typer, click).
- **pytest-asyncio's fixture loop scope is set** to `function`, so an upgrade cannot change it
  silently.

### Removed

- The generic persona preamble from `.claudecode.md`.
- The unused `engram.cli.serve_multivault` module; `engram serve` and `engram sync` now build
  their sync settings in one place, so `signed_pull_required` cannot be dropped by a copy.

### Docs

- One setup route each for Claude Code and Claude Desktop; the docs state ten default tools
  and two optional ones; CONTRIBUTING names `scripts/release-check.sh` as the gate.

## [1.0.1] - 2026-12-07

### Security

- **pillow 11.3.0 to 13.0.0 in the lock.** The onnxruntime pin moves from `<1.21` to `<1.24`
  (1.23.2, the last release with Intel Mac and macOS 13 wheels), and `[tool.uv] environments`
  keeps Python 3.14+ out of the lock. Together they let fastembed 0.9.1 resolve on every
  supported Python, which lifts its `pillow<12` cap. engram embeds text only and opens no
  images, so the advisories against 11.3.0 are not known to be reachable through engram's own code.

## [1.0.0] - 2026-12-06

The initial release. What it contains:

### Added

- **Storage.** Thoughts are markdown files with YAML frontmatter under
  `<vault>/thoughts/<prefix>/`, the source of truth. SQLite with sqlite-vec and an FTS5
  keyword table, under `<vault>/.indexes/`, is a regenerable index; an index built with
  another schema version is refused with a pointer to `engram reindex --full`. Every file
  write is atomic (temporary file, fsync, rename).
- **Local embeddings.** `BAAI/bge-small-en-v1.5` through FastEmbed, on CPU. The weights are
  fetched only by `engram doctor --download-model`, into a persistent per-user folder
  (`ENGRAM_MODEL_DIR` overrides it), and checked against pinned SHA-256 hashes. A capture
  whose embedding fails is kept with a pending embedding that `engram doctor --repair`
  fills in later.
- **Twelve MCP tools**: `capture_thought`, `search_thoughts`, `list_thoughts`,
  `thought_stats`, `fetch`, `delete_thought`, `supersede_thought`, `link_thoughts`,
  `verify_thought`, `get_context`, `memory_files` and `search_collections`. The surface
  changes only by additions within a major version
  ([ADR 002](docs/adr/002-mcp-tool-surface.md)).
- **Search.** `auto` (default), `hybrid`, `semantic` and `keyword` modes: Reciprocal Rank
  Fusion of BM25 and cosine rankings, identifier-shaped queries routed to hybrid, filters
  that return matching rows whether or not they are near the query, optional recency
  weighting and one-hop link expansion, and character budgets for large result pages
  ([ADR 010](docs/adr/010-hybrid-retrieval.md)).
- **Portability tiers.** Each thought is `portable`, `sensitive` or `block`. `block`
  thoughts never leave their vault; `mcp.withhold_bodies_for` (default `[block]`) keeps
  chosen tiers' text out of MCP responses.
- **No model calls.** engram imports no model vendor SDK and calls no provider; the client's
  model judges and engram records what it sends back
  ([ADR 012](docs/adr/012-no-model-calls.md)).
- **Typed links, supersession, provenance and entities.** `relates_to`, `resolves` and
  `derived_from` links with backlinks; `supersede_thought` archives the original and
  re-points links to it; `sources`, `recheck_after`, `recheck_when` and Decision `status`
  record where a claim came from and when to check it; `entities` names what a thought is
  about.
- **Daemon mode.** `engram serve` is a proxy to a per-vault daemon over a Unix socket
  (mode 0o600, peer-credential checked), spawned on first use and shut down when idle, so
  any number of client sessions share one vault. `engram daemon start | stop | status |
  logs` control it; `engram serve --no-daemon` serves from one process.
- **Multi-machine sync.** The vault is a git repository driven through the system `git` CLI,
  with a sync coordinator, a cross-vault contamination guard, conflict-marker refusal and
  cloud-sync-folder detection. `engram sync` and `engram clone-vault` (which removes
  `.git/hooks/` before checkout).
- **Multi-vault.** One `primary` vault plus `read-only` and `team-write` vaults, routed per
  capture, with cross-vault search.
- **Friend-share bundles.** `engram export` and `engram import` move point-in-time
  snapshots, with path-traversal refusal, size caps, cycle detection and `block` filtering
  at import.
- **Team vaults.** `engram team-vault` sets up a shared vault whose captures are attributed
  to a GPG primary-key fingerprint and enrols, rotates and revokes member keys; a
  stdlib-only `pre-receive` hook, copied to the git remote, enforces policy at push time.
- **Consolidation.** `engram consolidate` reports exact and near-duplicate clusters, stale
  thoughts and contradiction candidates; `--apply` acts on reviewed proposals with the daemon
  stopped, archiving originals with their bodies untouched.
- **Session brief.** `get_context` and `engram brief`, which can run as a Claude Code
  SessionStart hook.
- **Harvest.** `engram harvest scan | list | show | apply | propose` turns session transcripts
  (Claude Code and Codex readers ship with engram; others install as entry points) into a
  review report; nothing is captured until you accept it.
- **Ingest.** `engram ingest` converts PDFs, Office files, web pages, an inbox folder and
  voice memos into `sensitive` thoughts on your machine (optional `ingest` and `voice`
  extras).
- **Collections and memory files.** `search_collections` searches folders engram indexes but
  never writes into (`engram collections`); `memory_files` keeps a file tree under
  `/memories` as thoughts.
- **Import.** `engram import-memory-graph` imports a knowledge-graph `memory.jsonl`.
- **Diagnostics.** `engram doctor` checks the vault, index, sync, team and daemon state, with
  `--repair`, `--download-model` and `--strict` (exits 3 when any check did not run).
- **Other commands.** `engram init`, `engram reindex` (`--full` rebuilds the index from the
  markdown), `engram delete` (typed confirmation, `--dry-run`), `engram move-thought`,
  `engram entities` and `engram verify`.
- **Claude Code plugin** in `integrations/claude-code/`: the server, the brief and harvest
  hooks, and a weekly review.

[Unreleased]: https://github.com/kpachhai/engram/compare/v2.0.0...main <!-- pii-allow:repo-url -->
[2.0.0]: https://github.com/kpachhai/engram/compare/v1.0.1...v2.0.0 <!-- pii-allow:repo-url -->
[1.0.1]: https://github.com/kpachhai/engram/compare/v1.0.0...v1.0.1 <!-- pii-allow:repo-url -->
[1.0.0]: https://github.com/kpachhai/engram/releases/tag/v1.0.0 <!-- pii-allow:repo-url -->
