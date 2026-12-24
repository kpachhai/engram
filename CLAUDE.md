# CLAUDE.md

This file gives Claude Code (claude.ai/code) the context it needs to work productively on the engram repository.

Contributions: see [CONTRIBUTING.md](CONTRIBUTING.md) - keep changes compatible with both Claude Code and local AI models.

## What engram is

`engram` is a Model Context Protocol (MCP) server that gives AI assistants a persistent, portable, sovereign memory layer. Thoughts are markdown files; vector search runs locally; sync is `git push`. The full positioning + use cases live in `README.md`, `docs/USE_CASES.md`, and `docs/COMPARISONS.md`.

The thesis in one sentence: **markdown files are the source of truth, SQLite + sqlite-vec is a regenerable index, git is the sync mechanism, MCP is the API.**

## Repository layout

```
engram/
├── CLAUDE.md                         # this file
├── README.md                         # public-facing entry point
├── CHANGELOG.md                      # release notes, [Unreleased] at the top
├── CONTRIBUTING.md                   # contributor rules; defers to this file
├── pyproject.toml                    # PEP 621 + ruff + mypy + pytest config
├── uv.lock                           # locked dependencies
├── .pre-commit-config.yaml           # ruff + mypy + pii-scan on changed files
├── .github/workflows/ci.yml          # workflow file; hosted Actions jobs do not run (gate: release-check.sh)
├── .github/dependabot.yml            # weekly uv + GitHub Actions update PRs
├── .githooks/                        # vendored PII + vocabulary gates, verify-gates.sh
├── scripts/release-check.sh          # local release gate (every CI check, plus wheel smoke)
├── docs/
│   ├── QUICKSTART.md                 # 5-minute install + first capture
│   ├── USE_CASES.md                  # 5 personas with examples
│   ├── COMPARISONS.md                # vs Mem0 / Letta / basic-memory / etc.
│   ├── ARCHITECTURE.md               # internals (component diagram, flows)
│   ├── MEMORY_GRAPH_IMPORT.md        # importing a knowledge-graph memory.jsonl
│   ├── MEMORY_FILES.md               # the /memories file tree: MCP tool + client adapter
│   ├── ENTITIES.md                   # client-named entities: capture, filter, stats
│   ├── COLLECTIONS.md                # folders engram searches but does not own
│   ├── INGEST.md                     # documents, pages, inbox, voice memos -> thoughts
│   ├── MULTI_MACHINE_SETUP.md        # personal-machine git sync
│   ├── MULTI_VAULT_SETUP.md          # role taxonomy + per-user config
│   ├── FRIEND_SHARE_GUIDE.md         # bundle export/import flow
│   ├── TEAM_BRAIN_GUIDE.md           # shared team vault + GPG attribution
│   ├── PROVENANCE.md                 # sources, recheck dates, freshness, verify
│   ├── MODEL_BOUNDARY.md             # engram calls no model; what reaches the client's
│   ├── CONSOLIDATION.md              # report-then-action vault curation guide
│   ├── DAEMON_MODE.md                # daemon operator guide
│   ├── HARVEST.md                    # review-gated capture from session transcripts
│   ├── CLAUDE_CODE_HOOKS.md          # Claude Code hooks: SessionStart brief + harvest
│   ├── RELEASING.md                  # release procedure: users install from a git tag. Never
│                                     #   create or push a tag without an instruction naming
│                                     #   the version; a pushed tag is what installs resolve.
│   ├── DEPLOYMENT_MODEL.md           # local-first thesis (why not cloud-hosted)
│   ├── RETRIEVAL_EVAL.md             # fixed search benchmark; judge retrieval changes by it
│   ├── LESSON_MATCH.md               # would past lessons fit new prompts; measured, not built
│   └── adr/                          # one ADR per major design choice
├── src/engram/
│   ├── cli/                          # all engram CLI commands (typer-based)
│   ├── config/                       # 5-layer config loader + Pydantic models
│   ├── models/                       # Frontmatter, Thought, MCP I/O models
│   ├── storage/                      # markdown SoT + SQLite + sqlite-vec
│   ├── embedding/                    # FastEmbed wrapper + hash manifest
│   ├── multivault/                   # registry + cross-vault aggregator
│   ├── sync/                         # git sync coordinator state machine
│   ├── mcp/                          # FastMCP server + tool handlers
│   ├── team/                         # team-vault primitives + pre-receive hook
│   ├── bundle/                       # export/import bundle format
│   ├── daemon/                       # per-vault daemon, UDS protocol, serve proxy client, spawn
│   ├── consolidate/                  # report-then-action vault curation (passes, apply, guards)
│   ├── context/                      # memory brief builder (engram brief, get_context)
│   ├── harvest/                      # transcript parsing, redaction, scan reports, apply
│   ├── memfiles/                     # /memories file commands kept as thoughts
│   ├── collections/                  # folders searched, never owned: chunking, index, search
│   ├── ingest/                       # documents, pages, inbox, voice memos -> thoughts (extras)
│   ├── adapters/                     # client-specific pieces: transcript readers, memory tool
│   ├── importers/                    # memory-graph JSONL import
│   ├── diagnostics/                  # engram doctor; check codes enumerated in check_codes.py
│   └── utils/                        # atomic_write, fingerprint, file_naming, lock
├── integrations/claude-code/         # Claude Code plugin: wraps the CLI and serve, no logic
├── .claude-plugin/marketplace.json   # marketplace entry pointing at that plugin
├── tests/                            # unit + integration + smoke (count: pytest --collect-only -q)
└── bench/                            # search-latency benchmarks + the retrieval eval
```

This repo is authoritative for what engram does; `docs/adr/` records why. Source comments read as a finished product: no planning vocabulary (phase or iteration numbers, step numbers), which `.githooks/planning-vocab-ratchet.sh` holds to its baseline.

## Pinned invariants (DO NOT VIOLATE)

These are the load-bearing properties that every change must preserve:

1. **Markdown is the source of truth.** SQLite + sqlite-vec is a *regenerable* cache. If markdown and SQLite disagree, markdown wins. `engram reindex --full` rebuilds the index from markdown.
2. **engram calls no model and imports no vendor SDK.** The only model it runs is the on-device embedder, and its weights download only on `engram doctor --download-model`. Judging belongs to the MCP client: engram serves material and records what the client sends back. `tests/test_no_vendor_sdks.py` and the offline guard in `tests/conftest.py` enforce it.
3. **Portability governs where a thought goes.** `block` never leaves its vault (export refuses it, import drops it, a team vault never receives it); `sensitive` is left out of cross-vault search and `get_context` unless the caller asks for it.
4. **Two-layer enforcement at security boundaries.** Client-side is canonical for capture-time policies (block routing, member enrollment); server-side is canonical for push-time policies (allowlists, attribution integrity, `.indexes/` containment, force-push refusal). The two layers compose - a single bypass doesn't breach the boundary.
5. **Sender identity binds to GPG primary-key fingerprint** (40 hex), not a free-form string. Team-vault captures refuse if the local key isn't in `members.yaml`.
6. **MCP wire format is stable within a major version.** Only non-breaking additions (new optional fields, new tools) are permitted. Breaking changes, a changed default included, wait for the next major version.
7. **Forward-compatible markdown.** Files written by today's engram MUST be readable by every future version. New schema versions add fields with safe defaults; existing fields are never removed.

## PII Discipline

This repo is publicly forkable, so nothing committed may identify a person, an employer or a machine. Before writing any committed file, check it for real names, email addresses, employer or company brand names, home-directory paths, companion-repo paths, keys and secrets; the rules below say where each is allowed:

- **A real maintainer name is permitted in exactly two places** in committed content: the `pyproject.toml` `authors` field (the project-attribution exception, same as `package.json` `"author"`) and the copyright line in `LICENSE`'s appendix. Nowhere else.
- **No employer or company brand names** in source, tests, docs, ADRs, or commit messages. The pinned-invariants list, the ADRs and the guides should all be readable by any forker without context about who built engram.
- **No hardcoded `/Users/<name>/` paths.** Examples in docs use `~/.local/share/engram/personal` or similar generic paths; tests use `tmp_path` fixtures.
- **No companion-repo paths bearing the maintainer's GitHub username.** Cross-references to other repos use generic terms (`your dotfiles`, `your meta-stack repo`, `your persistent-memory MCP`). Do not cite a path in an unpublished repo at all: a reader cannot open it, so it is a dead pointer whether or not it carries a username.
- **No GPG fingerprints, API keys, MCP URLs with secrets, or test fixtures derived from real keys** in committed content. Test GPG keys are generated in `tmp_path` per-test.

Run the Pre-Write Checklist before writing or editing any file in this repo. If candidate PII slips in, flag it before staging - active guidance over silent rewrites.

## Coding conventions

Use hyphens or semicolons instead of em dashes; no emojis unless asked; fail fast and loudly, never swallowing an error; use descriptive names; make surgical changes, touching only what the task needs. Engram-specific additions:

- **Pydantic at every boundary.** All MCP I/O, all config files, all bundle manifests use Pydantic models with `model_config = ConfigDict(extra="forbid")` for inputs and `extra="ignore"` for outputs. New fields are additive only.
- **Atomic writes.** All file mutations go through `engram.utils.atomic_write.atomic_write_text` or `atomic_write_bytes` (tempfile + fsync + rename). Never write to the destination path directly. Enforced by `test_file_mutations_go_through_atomic_write`, which holds a reasoned allowlist of the remaining direct-write sites; a new one fails there.
- **Parameterized SQL.** All queries in `engram.storage.sqlite_queries` use `?`-placeholders. Never f-string user input into SQL. ruff S enforces this.
- **No shell=True.** Subprocess calls in `engram.utils.run_command` and `engram.sync.gitops` use list-form `subprocess.run(["cmd", "arg"], shell=False)`. ruff S enforces this.
- **Type-strict mypy.** `pyproject.toml` has `[tool.mypy] strict = true`. Every new function has type hints; `Any` is a code smell.
- **Per-vault locking.** Long-running serve processes acquire a `VaultLock` (advisory file lock via `fcntl.flock`) per vault. Never modify a vault from multiple processes without flock.
- **Failure-tolerant embedding.** If the embedder raises during capture, the thought is captured with `embedding_status='pending'` and `engram doctor --repair` regenerates later. Capture itself never fails because of embedding issues.

## Testing

```bash
uv sync --all-extras --dev          # install + lock deps
uv run pytest -q                     # full suite; its `integration` tests download the model, so it needs network
uv run pytest -m "not integration" -q  # offline suite, as release-check.sh runs it on its later Pythons
uv run ruff format                   # auto-format
uv run ruff check --fix              # lint + auto-fix
uv run mypy                          # strict type-check (prints its own file count)
uv run pytest --cov=src            # coverage gate (floor: pyproject.toml)
```

Test taxonomy:

- `tests/<module>/test_*.py` - unit tests; one file per source module.
- `tests/integration/` - cross-subsystem flows (multi-vault, sync convergence).
- `tests/properties/` - Hypothesis property tests for invariants.
- `tests/test_*_cli_smoke.py` - **hermetic CLI smoke against the installed binary**, one file per command group. This catches wiring bugs the handler-level tests miss (Typer registration, argument plumbing, exit codes, --help output). Add a smoke test for every new CLI subcommand.
- `tests/team/` also holds an end-to-end scenario suite covering the team-vault pinned invariants through in-process composition.

**Tests must be hermetic.** No network calls: the offline guard in `tests/conftest.py` fails any test that opens a socket, unless it carries the `integration` marker. Never touch the USER's GPG keyring: unit tests mock `gpg --list-secret-keys` output via a `subprocess` substitute; security-boundary tests (signature parsing, attribution, enrollment) instead use a real `gpg` in an ephemeral `GNUPGHOME` on a short `/tmp` path with a cert-only primary + signing subkey, skipif-gated when gpg is absent - see `tests/team/test_pre_receive_gpg_integration.py` (mock-only coverage of gpg status output shipped a P0). No cross-test SQLite reuse (every test owns its own `tmp_path`).

## Common operations

The CLI is self-documenting (`engram --help`, `engram <cmd> --help`); recipes for serve / doctor / reindex / export / import / team-vault / model-hash printing live there and in the docs. Two gotchas that are NOT obvious from `--help`:

- `engram consolidate` (report) is safe beside the running daemon; `engram consolidate --apply` requires `engram daemon stop` first.
- `engram doctor` exiting 0 does not mean every check ran - a skip exits clean, and on a vault that is not a git repository many rows never run. Pass `--strict` (exits 3 when any row did not run) whenever a green doctor run is being offered as evidence that something works.

## When making changes

**Discipline that's been load-bearing on this project:**

1. **Wire new components into the user-facing path (CLI / `build_multivault_server` / `engram doctor`) in the same change that adds them.** Deferred wiring is a repeat failure mode here.
2. **At exit:** hermetic CLI smoke per the Testing section above (smoke catches wiring bugs the handler tests miss); defense-in-depth per pinned invariant 4 (client-side AND server-side, where applicable); `verify-before-done` for any shipped claim.
3. **Docs-vs-implementation audit before claiming "done".** Cross-check the relevant ADR and guide against `src/engram/`; a claim the code does not back is a bug in one of them.

## Operational reality

- **Embedding model:** `BAAI/bge-small-en-v1.5` is pinned. The hash manifest in `src/engram/embedding/model_hashes.py` is populated; mismatched files raise `EmbeddingError`. Recompute via `engram doctor --download-model --print-hashes` after any model upgrade.
- **Index location:** `<vault>/.indexes/engram.db` (gitignored).
- **Locks + state:** `<vault>/.engram/` holds per-machine state (identity, push queue, orphan tarballs); always gitignored.
- **Harvest state:** `<vault>/.indexes/harvest/` holds per-machine harvest state (review reports, scan state, locks); gitignored with the rest of `.indexes/`.
- **MCP server:** stdio at the client boundary. No HTTP. No network listener. No telemetry. A per-vault Unix Domain Socket sits between the ``engram serve`` proxy and the daemon process that owns the vault - UDS is local IPC, not a network listener. Filesystem perms (0o600) plus ``SO_PEERCRED``/``getpeereid`` enforce same-UID access. The daemon calls ``os.setsid()`` after fork so it survives proxy exit (e.g. Claude Code session close) and does not die with the proxy's process group.
- **`delete_thought` confirmation contract:** the MCP `delete_thought(id, confirm)` tool requires `confirm` to be passed explicitly (no default). Always call once with `confirm=False` first - the response carries metadata + the first ~200 chars of the body - show that preview to the user, then call again with `confirm=True` only after explicit user approval. Each call deletes at most one thought; bulk delete-by-search is intentionally not supported via MCP. The `engram delete <id>` CLI parallels this with a typed-string (`delete`) confirmation gate and a `--dry-run` flag.
- **Gate:** GitHub Actions jobs do not run for this repository. `scripts/release-check.sh` runs ruff, ruff-format, mypy, the repo gates and pytest across Python 3.11, 3.12 and 3.13 locally (coverage on the first), then builds and smoke-tests the wheel.

## See also

- `docs/adr/` - the ADRs (storage, MCP, sync, embedding, sync coordinator, multi-vault, team brain, daemon mode, consolidation, hybrid retrieval, review-gated capture, no model calls, provenance, external collections, ingest).
- `docs/DAEMON_MODE.md` - operator guide for daemon mode.
- `docs/CONSOLIDATION.md` - report-then-action vault curation.
- `docs/RETRIEVAL_EVAL.md` - the fixed retrieval benchmark; judge any change to search by its scores before and after (`uv run python -m bench.retrieval_eval`).

@.claudecode.md
