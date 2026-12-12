# ADR 011 - Review-gated capture (harvest proposals from session transcripts)

## Status

Accepted.

## Context

engram captures a thought only when an agent calls `capture_thought` or a user runs a capture
command. Most durable knowledge never gets that call: a session settles a decision, finds the
cause of a failure or learns a preference, says so in a sentence, and ends. The text is still
on disk, in the session transcript the agent client writes, but nothing reads it.

Writing everything a session says into the vault is the opposite failure. A memory that fills
itself fills with restatements, half-finished ideas, model guesses presented as facts and the
occasional secret pasted into a prompt. Retrieval then ranks that noise beside what was meant
to be kept, and every bad entry costs a `delete_thought` or a `supersede_thought` to undo.

Constraints that shaped the design:

1. **The daemon owns the vault.** A second SQLite writer beside the running daemon can wedge
   it (ADR 009), so harvest opens no writable connection: anything it writes goes through the
   server.
2. **Transcript text is unclassified.** It can hold client names, credentials, private paths
   and anything a user pasted. It has no portability of its own, so it has to be given one
   before anything is stored.
3. **engram calls no model** (pinned invariant 2, ADR 012). Reading a transcript for meaning
   is the client's model's job; engram's own extraction is fixed rules.
4. **Hooks must not hurt the session.** A Claude Code `SessionEnd` or `PreCompact` hook runs
   while the user waits, and a hook that blocks or fails changes what the session does.
5. **Markdown is the source of truth.** Whatever is accepted must become an ordinary thought,
   indistinguishable in storage from one captured by hand except for its recorded source.

## Decision

1. **Propose, review, apply.** `engram harvest scan` reads transcripts and writes the
   candidates it finds to a review report. Nothing reaches the vault until
   `engram harvest apply` names the proposals to capture (`--accept`, `--all`) or to drop for
   good (`--reject`). `list` and `show` read the reports.
2. **Deterministic extractors, plus grounded proposals from the client.** A scan proposes
   paragraphs that open with a canonical prefix marker (`[Decision] ...`) and the
   `capture_thought` calls the agent already made. No model is asked. A client's model that
   read the session can hand its own proposals to `engram harvest propose`, which keeps each
   one only when its quote is found word for word in the transcript; every proposal goes
   through the same review.
3. **Transcript text is `sensitive` by default.** Secret-shaped strings are redacted before a
   proposal is written. A marked paragraph or a client proposal is never proposed as more
   portable than `sensitive`; a capture call keeps the tier its original call chose.
4. **Apply writes through `engram serve`.** Apply runs `engram serve`, which reaches the
   vault's daemon or spawns one, and calls `capture_thought` for each accepted proposal with
   the tag `harvested` and the source `harvest`. A proposal is marked `applied` only with the
   thought id the server returned; any other result marks it `failed` and the run goes on.
   Capture deduplication by content fingerprint makes a retried proposal land on the thought
   already stored.
5. **Scans are read-only and repeatable.** A scan opens the index read-only, and only to mark
   proposals that duplicate a stored thought. `scanned.json` records each transcript's size,
   modification time and proposal ids, so a second scan of the same files proposes nothing
   new and skips unchanged files. One scan runs per vault at a time.
6. **Harvest state is per-machine.** Reports, the scan state and the locks live in
   `<vault>/.indexes/harvest/`, under the `.indexes/` tree every vault's `.gitignore` already
   ignores: transcript excerpts are never committed or synced.
7. **The hook never fails the session.** `scan --format claude-hook` reads the
   `transcript_path` from the hook's stdin, runs the deterministic extractors, waits at
   most 5 seconds for another scan, prints nothing and exits 0 on every path.
8. **The brief points at the backlog.** When proposals wait for review, the memory brief adds
   one header line with their count, so the review step is not forgotten. Harvest adds no MCP
   tool.

## Alternatives considered

**Unreviewed auto-capture.** Capture every marked paragraph at session end, with no report.
It is the shortest path to a vault that remembers more, and it fails on every point in the
context: the model's own wording becomes stored fact without a reader, a misplaced marker or a
pasted secret lands in synced markdown, and cleaning up costs more than reviewing would have.
Rejected; the review report is the price of keeping the vault worth searching.

**An LLM-API proxy.** Sit between the agent client and its model provider, see every request
and response, and capture from the traffic. It sees everything, including thinking, tool output
and every secret in a prompt, and it puts engram on the network path of every session, which
contradicts engram's local-only process model (no HTTP, no network listener). It also depends
on each provider's wire format. Rejected; the transcript the client already writes holds the
same conversation without engram standing in the request path.

**Per-turn capture.** A hook on every user prompt or every assistant turn that captures as the
session goes. It adds latency to each turn, spends the hook's time budget on every message,
and judges a remark before the session has shown whether it held. It still needs a reviewer
or it pollutes like auto-capture. Rejected; reading the transcript once, at session end or
before compaction, sees the whole exchange at the cost of one hook.

## Consequences

- Durable knowledge the session only said in passing can now reach the vault, and every
  harvested thought is marked by its `harvested` tag and `harvest` source.
- Review is a step someone has to take. Proposals accumulate until reviewed; the brief's
  pending line keeps the count in view, and `--all` with duplicates skipped is the fast path.
- Redaction is pattern-based. A secret of a shape it does not know is proposed as written,
  which is one reason a human reads the proposal before it is captured.
- Transcript text never leaves the machine through harvest: no model is called, and reports
  stay under the gitignored `.indexes/` tree.
- Harvested thoughts are `sensitive` or stricter, except a capture call that chose its own
  tier. The default memory brief holds `portable` thoughts only, so it leaves a harvested
  thought out until the thought is relabelled or the brief is built with
  `--include-sensitive` (`include_sensitive` for `get_context`): an accepted proposal reaches
  the vault, not the next session's default brief.
- The parser depends on the transcript formats as they are today. A line that is not JSON
  or has an unexpected shape is skipped and counted, a line of an unknown type is ignored, and
  a file with no recognised format yields no proposals, so a format change shows up as fewer
  proposals and more unparsed lines rather than as a crash.
- Harvest is CLI-only; the MCP tool surface and its counts are unchanged.
- The operating limits (hook timeouts, lock contention, re-proposal after an interrupted scan)
  are listed in [`docs/HARVEST.md`](../HARVEST.md).
