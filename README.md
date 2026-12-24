# engram

> Personal AI memory you own: markdown files, local search, git sync, served over MCP.

`engram` is an MCP server that gives AI assistants (Claude Code, Claude Desktop, any MCP-aware
client) a persistent memory store. Thoughts are plain markdown files, vector and keyword search
run locally, and sync is `git push`.

## Why engram

Models are stateless and interchangeable; the record of what your assistant has learned about
you and your work is not. A memory store behind someone else's API owns that context, and
switching tools means leaving it behind. engram keeps it in files you control:

| Concern | engram's answer |
|---|---|
| Lock-in | Markdown files readable in any editor, by any tool, with or without engram |
| Personal and work boundaries | Separate vaults, on separate machines if you want; each thought carries a portability tier (`portable`, `sensitive`, `block`) |
| Several machines | The vault is a git repository: pull and push, and it works offline |
| A stable interface | Ten MCP tools and two optional ones, changed only by additions within a major version ([ADR 002](docs/adr/002-mcp-tool-surface.md)) |
| Where the data lives | In one directory on your disk |
| A store that grows noisy | `engram consolidate` reports duplicates, stale and contradicting thoughts; nothing merges without your review, and originals are archived, never deleted |
| Model calls | None: the client's model judges, engram stores and retrieves ([ADR 012](docs/adr/012-no-model-calls.md)) |

## Install

Python 3.11.4-3.13 on macOS or Linux (Windows through WSL):

```bash
uv tool install "git+https://github.com/kpachhai/engram@v2.0.0"  # pii-allow:repo-url
```

engram installs straight from its public git repository, pinned to a release tag; it is not
published to a package index, and the install needs no GitHub credentials. If you clone over
SSH, `git+ssh://git@github.com/kpachhai/engram@v2.0.0` works the same way.  <!-- pii-allow:repo-url -->
The distribution is named `engram-mcp-server`, which is the name to use with
`uv tool uninstall` and in a requirement such as
`engram-mcp-server @ git+https://github.com/kpachhai/engram@v2.0.0`.  <!-- pii-allow:repo-url -->

Python 3.14 is not supported yet: the onnxruntime range that keeps Intel Mac wheels available
has no 3.14 wheels (see the dependency comment in `pyproject.toml`).

## Quickstart

```bash
# 1. Create a vault (also writes ~/.config/engram/config.yaml when it is absent)
engram init ~/.local/share/engram/personal

# 2. Fetch the embedding model (once, pinned by hash) and run the health check
engram doctor --download-model

# 3. Connect Claude Code through its plugin (or register by hand - not both: docs/QUICKSTART.md)
claude plugin marketplace add kpachhai/engram   # pii-allow:repo-url
claude plugin install engram@engram
```

Then ask your assistant: *"Capture a thought: [Lesson] engram took five minutes to set up."*
and later *"Search my thoughts for what I've learned about engram."*

Full walkthrough, including Claude Desktop and troubleshooting:
**[docs/QUICKSTART.md](docs/QUICKSTART.md)**.

## Tools exposed via MCP

Ten tools by default, all deterministic; engram calls no model:

- `capture_thought(content, metadata?)` - write a new thought; `metadata` can carry typed `links`, `sources` with `recheck_after` / `recheck_when` / `status` ([docs/PROVENANCE.md](docs/PROVENANCE.md)) and the `entities` it is about ([docs/ENTITIES.md](docs/ENTITIES.md))
- `search_thoughts(query, k?, filter?, mode?, recency_half_life_days?, max_chars?, max_chars_per_result?, expand_links?)` - top-k search; `mode` is `auto` (default), `hybrid`, `semantic` or `keyword`
- `list_thoughts(limit?, offset?, filter?, sort?, max_chars?, max_chars_per_result?)` - filtered, sorted and paginated; `filter.unresolved` finds what no `resolves` link closes, and `filter.entity` finds the thoughts that name an entity
- `thought_stats()` - aggregate counts, including how many thoughts name each entity
- `fetch(id)` - one thought by id, with its `links` and `backlinks`
- `delete_thought(id, confirm)` - call once with `confirm=False` for a preview, then with `confirm=True` only after the user approves (the CLI form is `engram delete <id>`)
- `supersede_thought(id, content, metadata?)` - replace a thought whose fact changed; the original moves to `archive/` and the new thought records what it supersedes
- `link_thoughts(from_id, to_id, link_type?, remove?)` - add or remove a typed link (`relates_to`, `resolves`, `derived_from`) between two thoughts
- `verify_thought(id, refs?, sources?, recheck_after?, recheck_when?, status?)` - record that a thought's evidence was checked; engram reads no source itself
- `get_context(query?, max_chars?, include_sensitive?)` - a compact session brief: core thoughts, open loops, recent decisions and, given a `query`, matching thoughts (the CLI form is `engram brief`)

Two more are off by default. Set `mcp.serve_memory_files: true` or
`mcp.serve_search_collections: true` in `~/.config/engram/config.yaml`, then run
`engram daemon stop`, to serve them:

- `memory_files(command, path?, ...)` - a small tree of text files under `/memories` for clients whose model keeps file-shaped memory; each file is a thought ([docs/MEMORY_FILES.md](docs/MEMORY_FILES.md))
- `search_collections(query, collections?, k?)` - keyword search over folders you declare (a repository's docs, a notes folder) that engram indexes but never writes into ([docs/COLLECTIONS.md](docs/COLLECTIONS.md))

`engram serve` serves the same ten tools whether or not a second vault is mounted; with one,
search spans every mounted vault. `block` thoughts never leave their vault, and
`mcp.withhold_bodies_for` keeps chosen tiers' text out of the client's model
([docs/MODEL_BOUNDARY.md](docs/MODEL_BOUNDARY.md)). Search modes, filters and response budgets
are described in [ADR 010](docs/adr/010-hybrid-retrieval.md) and measured in
[docs/RETRIEVAL_EVAL.md](docs/RETRIEVAL_EVAL.md).

## Beyond the tools

- **Session brief and harvest.** `engram brief` prints the session brief and runs as a Claude
  Code SessionStart hook. `engram harvest scan` reads session transcripts (Claude Code and Codex
  readers ship with engram) and writes proposed thoughts to a review report; nothing reaches the
  vault until `engram harvest apply` captures the ones you accept. Harvest runs when you ask, or
  from `SessionEnd` and `PreCompact` hooks you add yourself. The Claude Code plugin in
  `integrations/claude-code/` sets up the server and the brief hook in one install.
  ([docs/CLAUDE_CODE_HOOKS.md](docs/CLAUDE_CODE_HOOKS.md), [docs/HARVEST.md](docs/HARVEST.md))
- **Several sessions, one vault.** `engram serve` is a thin proxy to a per-vault daemon over a
  Unix socket, spawned on first use, so any number of client sessions share one vault
  ([docs/DAEMON_MODE.md](docs/DAEMON_MODE.md)).
- **Several machines.** `engram sync` and `engram clone-vault` keep a vault in step through a
  git remote you control ([docs/MULTI_MACHINE_SETUP.md](docs/MULTI_MACHINE_SETUP.md)).
- **Several vaults.** One `primary` vault plus read-only and team-write vaults
  ([docs/MULTI_VAULT_SETUP.md](docs/MULTI_VAULT_SETUP.md)); share a snapshot with a friend through
  `engram export` / `engram import` bundles ([docs/FRIEND_SHARE_GUIDE.md](docs/FRIEND_SHARE_GUIDE.md)).
- **Team vaults.** GPG-attributed captures and a `pre-receive` hook that enforces policy on the
  git remote (`engram team-vault`; [docs/TEAM_BRAIN_GUIDE.md](docs/TEAM_BRAIN_GUIDE.md)).
- **Curation.** `engram consolidate` reports, `--apply` acts after confirmation
  ([docs/CONSOLIDATION.md](docs/CONSOLIDATION.md)).
- **Bringing things in.** `engram ingest` converts PDFs, Office files, web pages, an inbox folder
  or voice memos on your machine (optional `ingest` and `voice` extras;
  [docs/INGEST.md](docs/INGEST.md)); `engram import-memory-graph` imports a knowledge-graph
  `memory.jsonl` ([docs/MEMORY_GRAPH_IMPORT.md](docs/MEMORY_GRAPH_IMPORT.md)).
- **Upkeep.** `engram doctor` checks the vault, index, sync and daemon (`--strict` exits non-zero
  when any check did not run); `engram reindex --full` rebuilds the index from the markdown.

## Architecture in one paragraph

Markdown files under `<vault>/thoughts/<prefix>/` are the source of truth. SQLite with
sqlite-vec and an FTS5 keyword table, at `<vault>/.indexes/`, is a regenerable index.
Embeddings (`BAAI/bge-small-en-v1.5` through FastEmbed) run locally on CPU. Sync uses the system
`git` CLI. A per-vault daemon owns the vault, and each `engram serve` is a proxy to it. Details
and diagrams: **[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)**.

## Documentation

**Start here:** [QUICKSTART](docs/QUICKSTART.md) - [USE_CASES](docs/USE_CASES.md) -
[COMPARISONS](docs/COMPARISONS.md) (engram against Mem0, Letta, basic-memory, Obsidian, engraph
and others) - [DEPLOYMENT_MODEL](docs/DEPLOYMENT_MODEL.md) (why there is no hosted engram)

**Guides:** [ARCHITECTURE](docs/ARCHITECTURE.md) - [DAEMON_MODE](docs/DAEMON_MODE.md) -
[MULTI_MACHINE_SETUP](docs/MULTI_MACHINE_SETUP.md) - [MULTI_VAULT_SETUP](docs/MULTI_VAULT_SETUP.md) -
[FRIEND_SHARE_GUIDE](docs/FRIEND_SHARE_GUIDE.md) - [TEAM_BRAIN_GUIDE](docs/TEAM_BRAIN_GUIDE.md) -
[MODEL_BOUNDARY](docs/MODEL_BOUNDARY.md) - [CONSOLIDATION](docs/CONSOLIDATION.md) -
[PROVENANCE](docs/PROVENANCE.md) - [ENTITIES](docs/ENTITIES.md) - [COLLECTIONS](docs/COLLECTIONS.md) -
[MEMORY_FILES](docs/MEMORY_FILES.md) - [INGEST](docs/INGEST.md) -
[MEMORY_GRAPH_IMPORT](docs/MEMORY_GRAPH_IMPORT.md) - [HARVEST](docs/HARVEST.md) -
[CLAUDE_CODE_HOOKS](docs/CLAUDE_CODE_HOOKS.md) - [RETRIEVAL_EVAL](docs/RETRIEVAL_EVAL.md) -
[LESSON_MATCH](docs/LESSON_MATCH.md)

**Design records:** [docs/adr/](docs/adr/), one per major decision.

## Updating

```bash
uv tool install --force "git+https://github.com/kpachhai/engram@<new-tag>"  # pii-allow:repo-url
engram daemon stop   # a running daemon keeps the old code until restarted
engram doctor
```

The next client session spawns a daemon on the new code. If engram refuses an index built with
another schema version, run `engram reindex --full`: the index is rebuilt from the markdown,
never upgraded in place.

## Development

```bash
git clone https://github.com/kpachhai/engram  # pii-allow:repo-url
cd engram
uv sync --all-extras --dev
uv run pytest
uv run ruff check .
uv run mypy
```

An editable install (`uv tool install --editable .`) puts your working copy behind the `engram`
command. [CONTRIBUTING.md](CONTRIBUTING.md) covers the gates, the test layout and the
conventions; [docs/RELEASING.md](docs/RELEASING.md) covers releases.

## License

[Apache-2.0](LICENSE).
