# ADR 002 - MCP tool surface: a small stable core, extended only additively

## Status

Accepted.

## Context

engram exposes its functionality to AI assistants over the Model Context Protocol. The tool surface is the API: any prompt, skill or agent that targets engram couples to it. Stability matters more than completeness, because every breaking change forces every downstream prompt to be re-tested.

MCP is also the hot path. Operations that a person runs deliberately and rarely (reindexing, health checks, sync recovery, imports, exports, team-vault administration) belong on the command line, where a typed confirmation and a terminal are available, not in a tool any model can call.

## Decision

engram serves ten MCP tools by default. Five form the read/write core:

| Tool | Purpose |
|---|---|
| `capture_thought(content, metadata?)` | Persist a thought. Embedding is best-effort; a failure sets `embedding_status='pending'`. |
| `search_thoughts(query, k?, filter?, ...)` | Ranked search over indexed thoughts (ADR 010). Excludes pending rows. |
| `list_thoughts(limit?, offset?, filter?, sort?, ...)` | Paginated listing with filters and sort. |
| `thought_stats()` | Aggregate counts by prefix and portability. |
| `fetch(id)` | Return one thought by id. Returns null, not an error, for an unknown id. |

Five more cover curation and context:

| Tool | Purpose |
|---|---|
| `delete_thought(id, confirm)` | Delete one thought; `confirm` has no default, so a client must preview with `confirm=False` before deleting with `confirm=True`. |
| `supersede_thought(id, content, metadata?)` | Replace a thought and archive the original. |
| `link_thoughts(from_id, to_id, link_type?, remove?)` | Add or remove a typed link between two thoughts. |
| `verify_thought(id, ...)` | Record that a thought's sources were checked (ADR 013). |
| `get_context(query?, max_chars?, include_sensitive?)` | A compact session brief. |

Two more serve optional stores and are off by default:

| Tool | Turned on by | Purpose |
|---|---|---|
| `memory_files(command, ...)` | `mcp.serve_memory_files: true` | A `/memories` file tree kept as thoughts, for clients whose model expects file-shaped memory. |
| `search_collections(query, collections?, k?)` | `mcp.serve_search_collections: true` | Keyword search over configured folders engram does not own (ADR 014). |

Every listed tool costs a client context whether or not it is called, which buys nothing on a machine that keeps neither store. The flags live in the per-user config. Both defaulted to `true` through v1.x; a changed default is a breaking change, so the switch to `false` waited for v2.0. `engram doctor` warns when a machine uses one of these stores and never set its flag.

The surface is stable within a major version. New capabilities arrive as new tools or new optional fields; existing tools never change shape. A field rename, a removed field or a changed default is a breaking change and waits for the next major version.

Every tool is deterministic: engram calls no model (ADR 012).

## Consequences

### Positive

* A prompt written against any release keeps working against every later release of the same major version.
* The freeze is a forcing function on design: new ideas land as new tools, not as changes to existing ones.
* The MCP surface stays small enough to read in one sitting; everything operational lives in the CLI.

### Negative

* Some shapes are fixed early and cannot be redesigned within a major version (for example metadata as a dict instead of named parameters).
* `fetch` returning null for an unknown id requires clients to tell null from an error response. That is the right answer, since it separates "no row" from "tool failed", but it needs the contract stated in the schema.

## Alternatives considered

* **A bigger surface (export, vault management, model swaps as tools)** - rejected. CLI commands (`engram reindex`, `engram doctor`, `engram export`, `engram team-vault`) cover these. MCP is for the read/write hot path.
* **A smaller surface (capture and search only)** - rejected. Listing, stats and fetch-by-id are what prompts use to page, audit and follow up on a search.
* **Versioned tool names from day one (`capture_thought_v1`)** - rejected as premature. A major version that changes a tool's shape can introduce new names then.

## References

* `src/engram/mcp/tools.py` - the pure async handlers.
* `src/engram/mcp/server.py` - FastMCP wiring for the single- and multi-vault servers.
* `tests/docs/test_tool_surface_docs.py` - fails when the served tools and the documented ones disagree.
