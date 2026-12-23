# engram - Quickstart

Five minutes from "no engram" to "AI assistant has memory."

## Prerequisites

- Python 3.11.4-3.13 (not 3.14: the pinned onnxruntime that keeps Intel Mac wheels available ships no 3.14 wheels; see the dependency comment in `pyproject.toml`)
- macOS or Linux (Windows via WSL works)
- Either pip or [uv](https://docs.astral.sh/uv/) (uv recommended)
- An MCP-aware client: Claude Code, Claude Desktop, or any other MCP-compatible AI tool

Optional, only needed for specific features:

- `git` (for multi-machine sync and friend-share - already installed almost everywhere)
- `gpg` (for team-vault sender attribution)

## Step 1: Install

engram installs from its public git repository, pinned to a release tag; the install needs no GitHub credentials (`git+ssh://git@github.com/...` works too if you prefer SSH).

```bash
uv tool install "git+https://github.com/kpachhai/engram@v2.0.0"  # pii-allow:repo-url
```

Or from a source clone (editable - tracks your local `git pull`s, and is the path most contributors use):

```bash
cd engram   # your clone of the repository
uv tool install --editable .
```

Both forms drop the `engram` binary at `~/.local/bin/engram`, which is what Claude Code's MCP launcher needs (it does not source your shell rc; Step 5 covers this - the by-hand route registers the absolute path, and the plugin route takes `ENGRAM_BIN`).

Verify the install:

```bash
engram --version
```

## Step 2: Create your first vault

A "vault" is just a directory containing your thoughts as markdown files plus a SQLite index. Pick a path you want your memory to live at:

```bash
engram init ~/.local/share/engram/personal
```

This creates:

```
~/.local/share/engram/personal/
├── thoughts/                  # one subdirectory per prefix
│   ├── lesson/
│   ├── decision/
│   └── ...
├── .indexes/                  # SQLite + sqlite-vec index (regenerable)
├── engram.config.yaml         # vault config
├── .gitignore                 # so .indexes/ never gets committed
└── README.md                  # stub
```

## Step 3: Tell engram where to find the vault

`engram init` scaffolds the vault directory + writes a per-vault `engram.config.yaml` INSIDE it. But `engram doctor` and `engram serve` need a separate USER-level config at `~/.config/engram/config.yaml` to know which vault(s) to mount on this machine.

When that file does not exist yet, `engram init` writes it for you, with the new vault
mounted as `primary`, and prints the path it wrote. When the file already exists,
`engram init` leaves it unchanged and prints the `vaults` entry to add by hand.
`engram init --no-user-config` scaffolds the vault only. The file `engram init` writes
holds just the `vaults` list; `default_user`, `log_level` and `log_format` are optional
and you can add them by hand.

If `engram init` did not print `Wrote ... mounting this vault as primary` and the file does
not exist (an `engram` release older than this page does not write it), create it by hand:

```bash
mkdir -p ~/.config/engram
cat > ~/.config/engram/config.yaml <<'EOF'
default_user: <your-username>
vaults:
  - name: personal
    path: ~/.local/share/engram/personal
    role: primary
log_level: INFO
log_format: text
EOF
```

What each field does:

- `default_user` - stamped as `source` on captures that don't carry an explicit one. Use your GitHub handle or any identifier you'll recognize later. If you leave it out, engram reads `github_username` from the optional `~/.config/devkit/identity.json` when that file exists, and otherwise uses `$USER`; setting it here is more discoverable than either.
- `vaults` - list of vaults this machine has access to. The path can be absolute or `~`-prefixed; `engram` expands it. The `name` is a stable handle used in CLI commands and frontmatter; the `role` is one of `primary` / `read-only` / `team-write`.
- `log_level` / `log_format` - operational defaults; tweak as needed.

Multi-vault setups (friend-imported corpus, team-shared vault) add additional rows here. See `docs/MULTI_VAULT_SETUP.md`.

## Step 4: Fetch the embedding model and run a health check

engram never downloads its embedding model on its own. The first health check fetches it
(about 130 MB; the files are checked against pinned SHA-256 hashes); later runs need only
`engram doctor`:

```bash
engram doctor --download-model
```

Every row carries one of four statuses, and the run ends with a count line and a
verdict line. Rows elided from a run against a freshly initialized vault that is not a
git repository:

```
  [OK  ] index_consistency: 0 thoughts indexed; matches on-disk count
  [OK  ] fts_index_consistency: 0 thoughts keyword-indexed; matches the index row count
  [OK  ] link_index_consistency: 0 thoughts record links; the link index matches their markdown
  [SKIP] branch_alignment: branch_alignment: skipped (vault is not a git working tree)
  [SKIP] consolidate_journal_orphan: skipped (no consolidation state)

engram doctor: 40 checks - 23 passed, 17 skipped, 0 warnings, 0 failures
engram doctor: no warnings or failures, but 17 of 40 checks did not run
```

The row count and the bucket sizes depend on how the vault is set up; what matters is
that the count line always prints all four buckets, zeros included.

- `[OK  ]` - the check ran and the vault is healthy on that point.
- `[SKIP]` - the check did not run, because what it inspects is not present. A vault
  that is not a git repository skips thirteen of the fourteen sync checks (the
  conflict-marker scan runs either way); a vault that has never run `engram consolidate`
  skips the two consolidation rows; and with no daemon running, the two rows that
  compare a running daemon with the CLI skip. Nothing is wrong, but the row answered
  nothing either, so it is counted apart from the passes.
- `[WARN]` - degraded but serviceable. The row text names the remediation.
- `[FAIL]` - resolve before serving.

Exit codes: `0` when nothing is degraded, `1` when the worst row is a WARN, `2` when
anything FAILed - and `2` as well for a run that produced no rows at all, because a
diagnostic that examined nothing is a wiring failure and not a clean vault.

Skips do not move the exit code. The run above exits 0 with seventeen rows that never
ran, so **the default exit code cannot tell a skipped check from a passing one**. The
verdict line says so in words ("no warnings or failures, but N of M checks did not
run"); `--strict` is how you put it in the exit code:

```bash
engram doctor --strict    # exits 3 when any row did not run
```

`3` is distinct from WARN's `1` and FAIL's `2` so a wrapper can tell "did not run" from
"ran and was unhappy"; a real WARN or FAIL still outranks it. Nothing else about the
run changes - the rows and their statuses are identical either way. Reach for it in CI,
where an unanswered question should stop the job, and leave it off in anything that
branches on the published `0` / `1` / `2` contract.

If anything is `[FAIL]`, the message text on that row tells you what to fix. Common
first-time issues:

- A FAIL row on `thoughts_dir` or `index_dir` means the `path` in `~/.config/engram/config.yaml` doesn't point at the vault `engram init` created. Re-check Step 3.
- A FAIL row on `sqlite_vec` means the SQLite index could not be opened; the row's detail line says why. Most often your Python's stdlib `sqlite3` was built without loadable extensions (sqlite-vec cannot load) or without FTS5 (the keyword index cannot be created). Both are fixed by a uv-managed Python; see the Troubleshooting section below. The same row also fails when the embedding model or dimension recorded in the index disagrees with your config; the detail line then names the fix.
- A WARN row on `pending_embeddings` means the FastEmbed model wasn't ready when some thoughts were captured. Run `engram doctor --download-model` (one-shot, ~130 MB) then `engram doctor --repair`.

## Step 5: Wire engram into your MCP client

### Claude Code

#### Recommended: the plugin

```bash
claude plugin marketplace add kpachhai/engram   # pii-allow:repo-url
claude plugin install engram@engram
```

It registers the engram MCP server and the session-start brief (see [CLAUDE_CODE_HOOKS.md](CLAUDE_CODE_HOOKS.md)). It runs the first `engram` on Claude Code's PATH; if `/mcp` shows the server failed with "not on PATH", set `ENGRAM_BIN` under `env` in Claude Code's settings to the path `which engram` prints.

#### Or: register the server by hand

Register engram as a user-scope MCP server (available across all projects):

```bash
claude mcp add --scope user engram -- "$(which engram)" serve
```

Confirm with `claude mcp list` - you should see an `engram:` line. Under the hood this writes to `~/.claude.json`; don't hand-edit that file - use the `claude mcp` CLI to add or remove servers. Passing the absolute path (`"$(which engram)"`) rather than the bare command matters because Claude Code launches MCP subprocesses with a stripped PATH that does not source your shell rc.

Pick one route, not both: the plugin and a hand registration each start their own engram server, so every engram tool would be offered twice.

Restart Claude Code. On the single-vault setup above you should see ten engram tools registered: `capture_thought`, `search_thoughts`, `list_thoughts`, `thought_stats`, `fetch`, `delete_thought`, `supersede_thought`, `link_thoughts`, `verify_thought`, `get_context`. Two optional tools, `memory_files` and `search_collections`, are off until you turn them on ([MEMORY_FILES.md](MEMORY_FILES.md), [COLLECTIONS.md](COLLECTIONS.md)). Mounting a second vault adds no tools; see [MULTI_VAULT_SETUP.md](MULTI_VAULT_SETUP.md). engram itself calls no model; [MODEL_BOUNDARY.md](MODEL_BOUNDARY.md) says what reaches your client's.

The first session has a small (~1-2s) spawn latency while engram boots its per-vault daemon and loads the embedding model. Subsequent concurrent Claude Code sessions on the same vault attach in milliseconds - you can run two or more sessions against the same vault simultaneously. See [DAEMON_MODE.md](DAEMON_MODE.md) for the operator-facing controls (`engram daemon status`, `engram daemon stop`, etc).

### Claude Desktop

Add engram to `claude_desktop_config.json` (macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`; Windows: `%APPDATA%\Claude\claude_desktop_config.json`), inside its existing `mcpServers` object if it has one:

```json
{
  "mcpServers": {
    "engram": {
      "command": "/absolute/path/to/engram",
      "args": ["serve"]
    }
  }
}
```

Replace `/absolute/path/to/engram` with what `which engram` prints; Claude Desktop starts the server without your shell's PATH, so a bare `engram` is not found. Restart Claude Desktop.

### Other MCP clients

Engram speaks stdio MCP. Any client that can launch a subprocess and speak the MCP protocol over stdin/stdout will work. Point it at `engram serve`.

## Step 6: Capture your first thought

From inside an MCP client, ask the AI to capture something:

> "Capture a thought: [Lesson] Always run `engram doctor` after install - saves time when something's wrong."

The AI calls `capture_thought`. Engram writes a markdown file under `thoughts/lesson/`, indexes the embedding locally, and returns the ID.

Most users capture via the MCP tool - the AI is the natural capture surface. There is intentionally no `engram capture` CLI subcommand; if you need to seed thoughts from scripts, drop markdown files directly into `thoughts/<prefix>/` and run `engram reindex`.

### Teach your assistant the capture format

The `capture_thought` tool description carries this contract, so an MCP client can
discover it on its own - but stating it in your assistant's standing instructions makes
captures consistent from day one:

- **Prefix:** open the thought body with a bracketed marker naming its category. The 15
  canonical prefixes are `Lesson`, `Pattern`, `Decision`, `Friction`, `Resolution`,
  `Action Item`, `Parked`, `Notice`, `Domain`, `Workflow`, `Style`, `Artifact`,
  `Session Summary`, `Meta`, and `Note`. Unmarked content is filed as `Note`; other
  bracketed values are accepted but land outside the standard taxonomy.
- **Portability:** classify privacy at capture via `metadata.portability`. `portable`
  thoughts may sync and appear anywhere; `sensitive` thoughts are left out of
  cross-vault search and briefs unless asked for; `block` thoughts never leave this
  vault (export refuses them and team vaults never receive them). When omitted,
  `Domain` and `Artifact` captures default to `sensitive` and every other prefix to
  `portable` - so anything private under a different prefix needs the explicit value.
- **Source:** `metadata.source` overrides the attribution stamped into frontmatter;
  omitted captures use the configured `default_user`.

The capture response echoes the resolved `portability` and `source`, so a
misclassified capture is visible to the assistant immediately.

## Step 7: Search your memory

> "Search my thoughts for things I've learned about installing engram."

The AI calls `search_thoughts` with your query. Engram embeds the query locally and ranks the thoughts by meaning (sqlite-vec). When a word in the query looks like an identifier (a flag like `--no-verify`, or a token like `SQLITE_BUSY` or `v2.4.1`), it also ranks by exact words (an FTS5 keyword index) and fuses the two rankings; the AI can pass `mode` (`auto`, `hybrid`, `semantic` or `keyword`) to choose. It returns the top results, and the response's `search_mode` says which ranking ran.

## What just happened

- Markdown files are the source of truth - open them in any editor, sync them via git, browse them in Obsidian.
- The index in `.indexes/` is regenerable - `engram reindex` rebuilds it from the markdown if it ever gets corrupted.
- Embeddings are local - `BAAI/bge-small-en-v1.5` runs on CPU; no API calls.
- Capture and search hit your disk only - no telemetry, no analytics, no network.

## Next steps

- **Sync across multiple personal machines:** [docs/MULTI_MACHINE_SETUP.md](MULTI_MACHINE_SETUP.md)
- **Share a curated bundle with a friend:** [docs/FRIEND_SHARE_GUIDE.md](FRIEND_SHARE_GUIDE.md)
- **Mount multiple vaults at once:** [docs/MULTI_VAULT_SETUP.md](MULTI_VAULT_SETUP.md)
- **Run a shared team brain:** [docs/TEAM_BRAIN_GUIDE.md](TEAM_BRAIN_GUIDE.md)
- **See what engram sends to your client's model, and how to hold a tier back:** [docs/MODEL_BOUNDARY.md](MODEL_BOUNDARY.md)
- **Run N concurrent Claude Code sessions on one vault (daemon mode):** [docs/DAEMON_MODE.md](DAEMON_MODE.md)

## Troubleshooting

### `engram doctor` shows `git_version_floor` FAIL

You need git 2.30+. Run `brew install git` or your platform equivalent.

### `engram serve` says "sqlite-vec extension not loaded"

Your Python's stdlib `sqlite3` was built without `--enable-loadable-sqlite-extensions`. The fix is to use a Python that supports loadable extensions; the easiest path is to install via [uv](https://docs.astral.sh/uv/):

```bash
uv python install 3.11
uv tool install --force "git+https://github.com/kpachhai/engram@v2.0.0"  # pii-allow:repo-url
```

### `engram serve` or `engram doctor` says "FTS5 ... is unavailable"

Your Python's SQLite was built without FTS5, so engram cannot create its keyword index and refuses to open the index for writing. The fix is the same uv-managed Python as above, whose SQLite includes FTS5.

### Search returns no results even though I captured thoughts

Check `engram doctor` for a `pending_embeddings` WARN row - it means the embedding model failed to load on capture. Run `engram doctor --repair` to backfill, or `engram reindex` to rebuild from markdown.

### `model integrity check failed ... Refusing to load`

A cached model file no longer matches the SHA-256 pinned in
`src/engram/embedding/model_hashes.py`, so engram refuses to embed through it rather
than loading it anyway. A truncated or interrupted download is the usual cause. Note
that `engram doctor`'s `embedding_cache_integrity` row is a presence check, not a hash
check, so it can report the snapshot intact while the load still refuses. Either way
that row prints the snapshot directory: delete it and re-run
`engram doctor --download-model` to re-fetch.

### My MCP client doesn't see the engram tools

Restart the client after adding the server config. Run `engram daemon status` to check whether the per-vault daemon is healthy - text output should show `pid`, `uptime`, and the socket path. If it says `not running`, that's fine; the daemon spawns lazily on the first `engram serve` invocation. To debug the daemon itself, run `engram daemon start` in a terminal and inspect its log (`engram daemon logs --follow`).
