# The model boundary

engram calls no model. It sends no thought, query or transcript to a language
model, local or hosted, and it imports no model vendor's SDK. The only network
it uses is the git remote you configure for sync, the download of a model's
weights when you ask for it, and a web page you name to `engram ingest`
([INGEST.md](INGEST.md)).

A client that mounts engram over MCP has its own model. That model reads what
engram returns, and decides what to capture; engram serves material, the client
judges, and engram records the result ([ADR 012](adr/012-no-model-calls.md)):

| Where a model's judgement helps | What engram does |
|---|---|
| Summarising or synthesising thoughts | The client asks `search_thoughts`, `fetch` or `get_context` and writes its own summary |
| Spotting contradictions and merging near-duplicates | `engram consolidate` reports candidate pairs unjudged and leaves every near-duplicate cluster for review ([CONSOLIDATION.md](CONSOLIDATION.md)) |
| Proposing memories from a session | `engram harvest` runs fixed-rule extractors, and checks the client's own proposals against the transcript ([HARVEST.md](HARVEST.md)) |
| Checking a claim against its source | The client checks; `verify_thought` records that it did ([PROVENANCE.md](PROVENANCE.md)) |

## What runs on your machine

Embeddings come from `BAAI/bge-small-en-v1.5` through FastEmbed, on CPU. The
weights are pinned by hash and download only when you run:

```bash
engram doctor --download-model
```

No other command fetches them. They are kept in a per-user folder that the
operating system does not clear: `~/Library/Application Support/engram/models` on
macOS, `$XDG_DATA_HOME/engram/models` (default `~/.local/share/engram/models`) on
Linux, `%LOCALAPPDATA%\engram\models` on Windows, or `$ENGRAM_MODEL_DIR` when set.
The download, every load and the doctor's integrity check all read that one folder.
Until they are present, capture still works and
records `embedding_status: pending`; `engram doctor` reports the missing model as
a warning and names the command above.

Voice memos given to `engram ingest` are transcribed on CPU by a faster-whisper
model, installed with the optional `voice` extra. It is the same kind of model as
the embedder: its weights are on disk, and its output is the memo's own words. It
downloads only when you run `engram ingest --download-voice-model SIZE`, into
`whisper/` inside the folder above; every load checks the hashes that download
recorded and runs with the model hub set offline, so nothing is fetched on first
use. See [INGEST.md](INGEST.md#voice-memos).

## Portability

A thought's `portability` decides where it may go:

- `block` thoughts never appear in cross-vault search, are dropped by bundle
  export and import, and never route to a team vault.
- `sensitive` thoughts are left out of cross-vault search and `get_context`
  unless the caller asks for them.
- `mcp.withhold_bodies_for`, below, keeps the text of chosen tiers out of what
  the client's model reads.

## Keeping tiers out of the client's model

engram sends no thought to a model, but the MCP client does: whatever
`search_thoughts`, `list_thoughts` and `fetch` return, the client hands to its
own model, which may be a hosted one. By default engram keeps the text of
`block` thoughts out of every MCP response. The `mcp:` block in your per-user
config chooses which tiers' text stays out of every MCP response and out of
`engram brief`:

```yaml
mcp:
  withhold_bodies_for: [sensitive]   # withholds sensitive and block
```

Tiers stack, loosest to strictest: `portable`, `sensitive`, `block`. A listed
tier withholds itself and every stricter tier, so `[sensitive]` also withholds
`block`, `[block]` withholds `block` alone, and `[portable]` withholds every
tier. Listing a tier twice changes nothing. An unknown tier is a config error
that names `mcp.withhold_bodies_for`: `engram serve` refuses to start and
exits 2. With no `mcp:` block the list is `[block]`, so only `block` bodies
are withheld. An explicit empty list, `withhold_bodies_for: []`, withholds
nothing: every tool returns every body, and `withheld_ids` is empty.

A withheld thought still comes back, so the client can say what exists and
fetch or delete it by id. Its id, prefix, portability, source, tags, vault,
timestamps and fingerprint are kept; its `content` is a marker, and its
`file_path` names only the directory the file is in, because a thought's file
name carries a slug of its first 30 characters:

```json
{
  "id": "0199f0a4-5b7e-7c1d-9a4e-2f6b8c1d3e5a",
  "prefix": "Decision",
  "portability": "block",
  "content": "[withheld: portability=block]",
  "file_path": "/path/to/vault/thoughts/decision"
}
```

`search_thoughts`, `list_thoughts` and `fetch` list the withheld ids, in
result order, in a `withheld_ids` field. A character budget
(`max_chars`, `max_chars_per_result`) runs first, on the real bodies, so a
result the budget shortened and then withheld is in both `truncated_ids` and
`withheld_ids`. A marker is longer than a body of a few words; when markers
would carry a page past `max_chars`, the results at the end of the page are
shortened or left out and listed in `truncated_ids`, so the page still fits.

The other tools follow the same rule:

| Tool | A thought of a withheld tier |
|---|---|
| `capture_thought` | Listed in `similar` and `resolve_candidates` with `preview: null`, as `block` thoughts always are |
| `delete_thought` | In the `confirm=false` preview, `body_preview` is null |
| `supersede_thought` | `archived_path` and the message name the archive directory, not the file |
| `get_context` | Not eligible for the brief: it takes no place and no budget, and its id is not in `included_ids`. Withholding `portable` leaves a brief of the header alone |

`thought_stats` counts every thought, withheld or not, and `link_thoughts` answers
with ids. Each thought is judged by its own tier, whatever vault it comes
from, so a cross-vault search withholds per thought. While any tier is
withheld, a refusal or a file error from `supersede_thought`,
`link_thoughts` or `delete_thought` names a thought by its id and directory,
never by its file name; a call that fails still fails.

The setting covers what engram returns over MCP, and one command: `engram
brief` leaves a withheld tier out in every format, the Claude Code
SessionStart hook format included, as `get_context` does. Other commands print
to your terminal and are not covered. A client that can read files can still
open the vault's markdown directly.

Limits. The setting keeps bodies out of the client's model; it does not hide
that a thought exists or what it is about:

- Search still ranks withheld results on their real bodies, so `matched_by`,
  `similarity`, `score` and the order of results let a client test whether a
  word occurs in a withheld body.
- A withheld result keeps its `fingerprint`, a hash of its body. A client that
  guesses a withheld body exactly can confirm the guess through the
  fingerprint, or by capturing the guess and seeing `capture_thought` report
  it as a duplicate.
- `capture_thought` hints still list a withheld neighbour's id, prefix and
  similarity, and a withheld open loop's id and prefix in `resolve_candidates`.
- Tags, prefix, source and timestamps are kept, so a tag you write can carry
  sensitive words.
- A withheld result takes the budget its body would have had, so it can crowd
  visible results off a page. Set `max_chars` with that in mind, or page with
  `offset`.
- A withheld body's length can be bracketed: its id appears in `truncated_ids`
  when the real body passes `max_chars_per_result`, and `omitted_for_budget`
  shows the same at page level.
- The floor judges the tier the index records, while the body is read from the
  markdown file. After tightening a thought's tier by hand or pulling one from
  another machine, run `engram reindex`.
- No command reports the withhold list a running daemon loaded. After any
  change, stop the daemon.

In the default proxy mode the vault's daemon answers the tools and keeps the
setting it read when it started, so restarting `engram serve` alone changes
nothing. Stop the vault's daemon; the next `engram serve` starts a new one,
which reads the new setting. With `engram serve --no-daemon`, restart
`engram serve` instead. Fix an invalid `mcp:` block first, because
`engram daemon stop` reads the same per-user config:

```bash
engram daemon stop --config /path/to/vault/engram.config.yaml
```
