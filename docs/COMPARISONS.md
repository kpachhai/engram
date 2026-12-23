# engram vs Other AI Memory Tools

A clear-eyed look at what makes engram different - and when other tools are the better choice.

## TL;DR

| Tool | Storage SoT | MCP-native | Local embeddings | Multi-machine sync | Team-shared writes | Multi-session per vault | License |
|---|---|---|---|---|---|---|---|
| **engram** | Markdown + SQLite | Yes (12 tools) | Yes (FastEmbed) | Yes (git) | Yes (GPG-attributed) | Yes (per-vault UDS daemon) | Apache-2.0 |
| Mem0 | Vector DB (Qdrant/pg) | Yes (cloud + self-host) | Optional | Cloud only | Cloud only | Yes (cloud) | Apache-2.0 |
| Letta (MemGPT) | Postgres / SQLite | Yes | Internal tiered | DB replication | n/a (single tier) | Yes (DB-backed) | Apache-2.0 |
| basic-memory | Markdown + SQLite | Yes (FastMCP) | Yes (FastEmbed) | git (DIY) | n/a (single project) | One stdio client per vault | AGPL-3.0 |
| Obsidian + Smart Connections | Markdown vault | Community plugins | Yes (bge-micro) | Obsidian Sync (paid) or community | n/a | One Obsidian instance per vault | Various |
| engraph | Markdown + SQLite | Yes (25 tools) | Yes (bundled llama.cpp) | git | n/a | One stdio client per vault | MIT |
| TencentDB Agent Memory | SQLite by default; Tencent Cloud VectorDB or MongoDB (experimental) optional | No MCP server needed (a proxy at the client's base URL) | Off by default (provider `none`) | - | Team visibility and ACLs | - | MIT |
| Raw markdown + grep | Markdown only | No | No (keyword only) | git | DIY | n/a | n/a |

The TencentDB Agent Memory row was read from its [README](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/README.md) and [`MemoryCore/src/config.ts`](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/MemoryCore/src/config.ts) at commit `37b1629`, as of 2026-10-14; a dash marks a column not checked against its source. engraph's tool count was read from its [`src/serve.rs`](https://github.com/devwhodevs/engraph/blob/f9a95bc/src/serve.rs) (25 tools in its `#[tool_router]` block) at commit `f9a95bc`, as of 2026-10-29.

## Detailed comparisons

### vs Mem0

**Mem0 wins when:**

- You're building a production AI agent that needs autonomous memory management. Mem0 is built for "the agent decides what to remember" + has graph features (Neo4j integration) for entity relationships.
- Your team already uses LangChain / LlamaIndex / Vercel AI SDK and wants the integrations.
- You don't care about the data living in your filesystem - a managed cloud store is fine.

**engram wins when:**

- You want markdown source-of-truth so you can read every captured thought in any text editor.
- You need to run on a work laptop that blocks external services.
- You want git as the sync mechanism, not a Docker stack with Qdrant + optional Neo4j.
- You're optimizing for "the human decides what to remember" (BYOC discipline) rather than agent-driven capture. `engram harvest` proposes memories from session transcripts, and only the proposals you accept are captured ([HARVEST.md](HARVEST.md)).
- You run multiple AI sessions against the same memory (engram's per-vault daemon lets N concurrent Claude Code sessions share a vault - most local-first competitors lock one client per vault).

**Why not Mem0:** Mem0 is solving production-agent memory; engram is solving personal-knowledge-worker memory. Different problems, both legitimate.

### vs Letta (formerly MemGPT)

**Letta wins when:**

- You need tiered memory (core / recall / archival) for long-running agents that exceed context window limits and need explicit memory management policies.
- Your application has cost / latency tradeoffs across memory tiers and you want the framework to manage them.
- You prefer a Postgres-backed deployment.

**engram wins when:**

- Your "agent" is a human at a keyboard, not a long-running autonomous process. Personal corpora fit comfortably in a single tier; tiering is overhead without payoff at this scale.
- You want markdown SoT.
- You want local-first with no DB to operate.

**Why not Letta:** Letta is research-grade infrastructure for stateful agents. Engram is a tool for humans who want their AI assistant to remember things.

### vs basic-memory

**basic-memory wins when:**

- You're already invested in the AGPL-3.0 ecosystem and the license is not a concern.
- You want the simplest possible markdown + MCP wrapper today, without engram's prefix taxonomy or portability discipline.

**engram wins when:**

- You need Apache-2.0 licensing for compatibility with future enterprise distribution.
- You want first-class multi-vault from the start (basic-memory's vault story is single-project).
- You want the prefix taxonomy (`[Lesson]`, `[Friction]`, `[Decision]`, `[Postmortem]`, etc.) and portability classification (`portable` / `sensitive` / `block`) baked in.

**Why not basic-memory:** This was seriously considered as a build-on-top-of option. Three reasons engram is a separate implementation: (1) AGPL conflicts with future enterprise paths, (2) basic-memory's schema doesn't naturally fit engram's prefix-as-subdirectory + portability-tag-as-frontmatter model, (3) tying release cadence to basic-memory constrains engram's roadmap (especially team-vault patterns). Credit where due - engram borrows basic-memory's storage recipe.

### vs Obsidian + Smart Connections

**Obsidian wins when:**

- You want a polished GUI for browsing your knowledge.
- You're already an Obsidian user and have hundreds of plugins configured.
- You like the wiki-style `[[link]]` graph and the Canvas plugin.

**engram wins when:**

- You need a HEADLESS backend that runs on a work laptop without an app open.
- You want git as the sync mechanism (Obsidian Sync is paid; community plugins vary).

**They compose:** point Obsidian at the same `thoughts/` directory engram serves. You browse in Obsidian, your AI captures via engram. Both speak markdown.

**Why not Obsidian + Smart Connections:** the GUI dependency is the blocker on locked-down work machines. Engram is the memory backend; Obsidian is the browser. Use both.

### vs engraph

**engraph wins when:**

- You want a single Rust binary with no Python install required.
- You want bundled llama.cpp embeddings (no separate model download).
- You like its hybrid 5-lane search (semantic + FTS + graph + reranker + temporal).

**engram wins when:**

- You want a small, stable MCP surface: ten tools by default against engraph's 25 (its [`src/serve.rs`](https://github.com/devwhodevs/engraph/blob/f9a95bc/src/serve.rs), commit `f9a95bc`, as of 2026-10-29).
- You want the prefix taxonomy + portability discipline baked in.
- You prefer the Python ecosystem.

**Why not engraph:** engraph is the most architecturally similar surveyed tool and is genuinely tempting. Its 25-tool surface is wider than engram wants a client's model to choose among, and a Rust implementation would slow delivery. Engraph informs any future engram-rust port (especially the bundled-llama.cpp pattern and multi-lane search).

### vs TencentDB Agent Memory

What follows was read from the [TencentDB Agent Memory repository](https://github.com/TencentCloud/TencentDB-Agent-Memory/tree/37b1629) at commit `37b1629` (2026-10-14, after release v2.0.3-beta.1); each claim is as of that date, and nothing in it was built or run.

**TencentDB Agent Memory wins when:**

- You want capture with no tool calls. Claude Code is connected by pointing `ANTHROPIC_BASE_URL` at the memory proxy, which archives the conversation and injects memories, skills and knowledge into the system prompt ([`agents/claude-code/README.md`](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/agents/claude-code/README.md)). The [README](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/README.md) lists seven clients connected the same way (DeepSeek Harness, Claude Code, Codex, CodeBuddy, WorkBuddy, Hermes and OpenClaw) and says no plugin, hook or MCP server is required.
- You want memories distilled for you. Raw conversations (L0) are distilled into atoms such as facts, preferences, constraints and events (L1), then scenario blocks (L2) and a persona (L3) ([README](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/README.md)). At write time an LLM prompt decides whether each new memory is stored, skipped, used to update an existing one, or merged with it ([`l1-dedup.ts`](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/MemoryCore/src/core/prompts/l1-dedup.ts)).
- You want a cold start from past sessions: [`agents/asset-import.ts`](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/agents/asset-import.ts) reads the session files of seven clients, Claude Code and Codex among them.
- You want a web panel to browse and manage memory, and visibility levels (`private`, `team`, `restricted`, `agent`) with user, role and agent ACLs ([README](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/README.md)).

**engram wins when:**

- You want nothing stored that you did not ask for or review. A thought enters the vault through an explicit `capture_thought` call; `engram harvest` proposes memories from Claude Code and Codex transcripts and captures only the proposals you accept ([HARVEST.md](HARVEST.md)).
- You want a correction to keep its history. `supersede_thought` moves the original to `archive/` with `superseded_by` instead of deleting it, and a vault kept in git holds every version in its history. TencentDB Agent Memory's dedup prompt describes `update` as the new memory taking precedence over the old one while keeping the old one's still-correct details, and its `target_ids` as the ids of old memories to delete and replace ([`l1-dedup.ts`](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/MemoryCore/src/core/prompts/l1-dedup.ts)); whether a replaced record survives elsewhere was not checked.
- You want to run with no LLM at all. engram makes no LLM calls at all and embeds on the local CPU. TencentDB Agent Memory's [README](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/README.md) asks for two sets of LLM parameters (memory and proxy), and its embedding provider defaults to `none`, which turns vector search off ([`MemoryCore/src/config.ts`](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/MemoryCore/src/config.ts)).
- You want per-thought portability enforced in code. `block` thoughts never leave their vault and `sensitive` ones stay out of cross-vault search unless asked for. `mcp.withhold_bodies_for`, `[block]` by default, also keeps the text of a listed tier, and of every stricter tier, out of MCP responses and `engram brief` (the SessionStart hook included); it hides bodies, not that a thought exists ([MODEL_BOUNDARY.md](MODEL_BOUNDARY.md#keeping-tiers-out-of-the-clients-model)).
- You want plain markdown in git, with history, offline use and multi-machine sync.
- You want the memory layer out of the path between your client and its model provider. engram is an MCP server the client calls; TencentDB Agent Memory's proxy sits in that path, since the client's base URL points at it.

**Why not TencentDB Agent Memory:** it is built for capture without the user in the loop, as several TypeScript services; its [README](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/README.md) starts three of them with one command: a memory core, a hub with a web panel, and the proxy. engram is built for memory a person reviews, as one MCP server over markdown files. The README reports PersonaMem accuracy of 48% without its memory and 76% with it; that figure is vendor-reported. engram's retrieval numbers come from a fixed benchmark in this repository that anyone can rerun ([RETRIEVAL_EVAL.md](RETRIEVAL_EVAL.md)).

### vs LlamaIndex DIY stack

**LlamaIndex wins when:**

- You want maximum flexibility - pick every component (vector store, embedding model, MCP wrapper).
- You're already deep in the LlamaIndex ecosystem.

**engram wins when:**

- You want opinionated defaults that work today, not a library you assemble into a tool.
- You don't want to depend on LlamaIndex's release cycle.

**Why not LlamaIndex:** LlamaIndex is a library, not a tool. Building engram on top would still require all the same decisions (which vector store, which markdown loader, which MCP wrapper) without saving meaningful work. Engram uses lower-level libraries (FastMCP, FastEmbed, sqlite-vec) directly for tighter dependency control.

### vs Raw markdown + grep

**Raw + grep wins when:**

- You have under ~100 thoughts. Grep is fine; engram is overkill.
- You don't have a daily AI workflow yet.

**engram wins when:**

- You've crossed the threshold where keyword search misses paraphrases, synonyms, conceptually-related thoughts.
- You want MCP integration so an AI assistant can search your memory autonomously.
- You want metadata querying (filter by prefix, portability, source, date) on top of semantic search.

**Why not just grep:** one append-only markdown file with grep-able content works for under 100 thoughts. Past that, semantic search is a step-change in usefulness. Engram is the next step up that keeps the "it's just files" virtue.

## What engram is NOT trying to replace

To be clear about scope:

- **Not a wiki / KM tool.** Notion, Confluence, Obsidian as a wiki - those are general-purpose KM and they win at curated, reviewed, link-graph-navigable knowledge. Engram is the **capture layer**; wiki tools are the **curation layer**. Promoting an engram thought into a curated wiki page is a deliberate authoring step. Most teams need both.
- **Not a vector DB for production apps.** Pinecone, Weaviate, Qdrant exist for production embedding workloads. Engram is personal memory; the workload shape is different.
- **Not a note-taking app.** Apple Notes, Bear, Drafts win at general note-taking. Engram is for AI-mediated capture and retrieval.
- **Not a backup tool.** `git push` is engram's backup; backup tools serve a different layer.

## What engram borrows from each tool

| From | What engram borrows |
|---|---|
| TencentDB Agent Memory (commit `37b1629`, as of 2026-10-14) | Hybrid retrieval: its [README](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/README.md) describes "BM25 + vector retrieval + RRF", and [`l1-candidate-recall.ts`](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/MemoryCore/src/core/tools/l1-candidate-recall.ts) fuses full-text and vector recall by Reciprocal Rank Fusion at `k = 60` with equal weights ([ADR 010](adr/010-hybrid-retrieval.md)); memory blocks injected into each request's system prompt, optionally prewarmed per session ([`pipeline.ts`](https://github.com/TencentCloud/TencentDB-Agent-Memory/blob/37b1629/MemoryProxy/src/injection/pipeline.ts)), which `engram brief` does at session start, as a SessionStart hook |
| basic-memory | Storage recipe (markdown + SQLite + FastEmbed + FastMCP), atomic writes, schema validation |
| engraph | Bundled-embeddings deployment story (target for any future Rust port), file watching for external edits |
| Obsidian | Markdown frontmatter conventions, vault terminology, multi-vault model |
| Letta | Audit log structure (future enterprise enhancement) |
| Mem0 | Source attribution patterns for multi-source corpora |
| Logseq | Org-mode-friendly markdown (compatible with Logseq's daily journal patterns) |

## Decision tree

1. **Are you running an autonomous production AI agent that decides what to remember?** Use Mem0 or Letta.
2. **Are you on Windows without WSL?** Use basic-memory or engraph.
3. **Do you want a single Rust binary with no Python install?** Use engraph.
4. **Do you have under 50 captured thoughts and want zero infrastructure?** Use a single markdown file + grep until you cross the threshold.
5. **Do you want a polished GUI to browse your knowledge?** Use Obsidian, Logseq, or another markdown-based note-taking app - and run engram alongside them on the same `thoughts/` directory if you want AI integration.
6. **Anything else - solo knowledge worker, multi-machine personal user, friend-share, or small team?** engram is built for you.
