# Harvest: propose memories from session transcripts

Much of what a session learns is never captured: the agent says "[Decision] keep the export on
the read replica" in passing and moves on. `engram harvest` reads Claude Code and Codex session
transcripts, proposes the thoughts it finds there, and writes them to a review report. Nothing
reaches the vault until you apply a proposal.

The flow has three steps:

1. `engram harvest scan` reads transcripts and writes a report of new proposals.
2. `engram harvest list` and `engram harvest show` let you read the reports.
3. `engram harvest apply` captures the proposals you accept, through `engram serve`.

Every command takes `--vault <name>` (a vault from your per-user `vaults:` list) or
`--config <path to the vault's engram.config.yaml>`; without either it uses the primary vault.

## Cold start

Point a scan at the directory Claude Code keeps its transcripts in:

```bash
engram harvest scan ~/.claude/projects
```

A directory is searched for `*.jsonl` files, in sorted order; a file named on the command line
is read as given. Codex rollout files are read the same way: pass the files, or a directory
that holds them. The scan prints a summary:

```text
Scanned 1 transcript; 0 unchanged since the last scan; 0 lines could not be parsed.
2 new proposals: 2 marked.
0 duplicates of stored thoughts.
1 with redactions.
Report: ~/.local/share/engram/personal/.indexes/harvest/report-20261029T130253544999Z-a8a4.json
Review it with: engram harvest show ~/.local/share/engram/personal/.indexes/harvest/report-20261029T130253544999Z-a8a4.json
```

`--format json` prints the same counts as one JSON object.

A scan proposes two kinds of thought:

- **marked**: a paragraph of a user or assistant message that opens with a canonical prefix
  marker such as `[Decision]` or `[Lesson]`. A paragraph ends at a blank line. The marker
  matches in any case and is written in its canonical case. A paragraph shorter than
  `min_chars` (25) is dropped, and one longer than `max_chars` (2000) is cut and ends with
  ` [...]`.
- **capture-call**: a call to a tool whose name ends in `capture_thought` that the agent
  already made in the session. Its content is proposed as the call sent it, with secrets
  redacted, and the length limits do not apply. Codex transcripts give marked paragraphs only.

A scan run again on the same transcripts proposes nothing new: a proposal an earlier scan
offered is left out, and a transcript whose size and modification time are unchanged is not
read again. When the vault's index exists, a proposal whose content is already stored is
marked as a duplicate of that thought; the scan opens the index read-only, so it is safe while
the daemon runs. One scan writes at most `max_proposals_per_scan` (200) proposals; scan again
for the rest. A line that is not JSON is counted as "could not be parsed" and the scan goes on.

## Review

`engram harvest list` prints one line per report, newest first, with its counts by status:

```text
20261029T130253544999Z-a8a4  2026-10-29 13:02 UTC  pending 2  applied 0  rejected 0  failed 0  duplicates 0
```

`engram harvest show <report>` takes a report id from `list`, or a report's path, and prints
each proposal: its id, kind, prefix, portability and status, then the start of its text.
`--status pending` (or `applied`, `rejected`, `failed`) shows only those.

```text
Report 20261029T130253544999Z-a8a4: vault personal, 2 proposals from 1 transcript scanned
8ba2ee5598d1f670  marked  Lesson  sensitive  pending
    [Lesson] The export job needs the read replica; the primary refuses long reads after 30 seconds.
579b73ff71de1bc3  marked  Decision  sensitive  pending  redacted: assignment
    [Decision] Keep the export token in the job env: api_key=[REDACTED:assignment] is rotated weekly.
```

The memory brief (`engram brief`, `get_context`) reminds you of the proposals waiting for
review with a second header line:

```text
Pending harvest proposals: 2 (review with: engram harvest list)
```

It counts the proposals still `pending` that duplicate no stored thought, across every report
scanned for the vault's name. Failed proposals show in `engram harvest list`, not in the
brief. A report that cannot be read is left out of the count with one warning that names its
file; the brief is still printed. The line counts toward the brief's character budget, and a
SessionStart hook whose brief has no thought still prints nothing.

## Apply

```bash
engram harvest apply 20261029T130253544999Z-a8a4 --accept 8ba2ee5598d1f670 --reject 579b73ff71de1bc3
engram harvest apply 20261029T130253544999Z-a8a4 --all
```

- `--accept ID[,ID...]` captures those proposals, rejected ones too. It can be repeated.
- `--all` captures every proposal not yet applied or rejected; failed ones are tried again.
  Give `--accept` or `--all`, not both.
- `--reject ID[,ID...]` marks proposals rejected, so `--all` never captures them. `--reject`
  alone only marks proposals.
- A proposal that duplicates a stored thought is skipped, whether `--accept` names it or
  `--all` reaches it, unless you add `--include-duplicates`.

Every id is checked before anything is captured, and the report must have been scanned for the
vault the command targets.

A scan's duplicate marks are as old as the scan, so before the first capture apply opens the
index read-only and checks each proposal it would send again. The fresh result is written to
the report: a proposal whose text was stored since the scan is skipped as a duplicate, and one
whose stored twin was deleted is captured. With no index yet, apply prints one line saying
duplicates were not checked, and the scan's marks stand.

`--include-duplicates` sends a duplicate anyway, and capture then changes the stored thought:
when the proposal's portability is stricter than the stored thought's, the stored thought
takes it, and it gains the tag `harvested`. Its prefix and source stay as they were.

Apply writes through `engram serve`, which reaches the vault's daemon or spawns one, and calls
`capture_thought` with the proposal's text, prefix marker included, its prefix and
portability, the tag `harvested`, the source `harvest`, and the report's vault as the target.
It also records the transcript as the thought's evidence: a `transcript` source whose `ref` is
the transcript's file name followed by its session and message ids
(`session.jsonl#session=...&message=...`), checked as of the apply, because accepting a proposal
in review is the check. See [PROVENANCE.md](PROVENANCE.md).
Because the vault is named, routing rules (`auto_route`) never move a harvested thought: it
lands in the vault the scan ran for. It prints a line as each proposal finishes, then the
totals:

```text
applied   8ba2ee5598d1f670  01a15363-9e80-7b41-8e07-a9c3d2f60e92
rejected  579b73ff71de1bc3
Applied 1, failed 0, skipped 0, rejected 1. Report: ~/.local/share/engram/personal/.indexes/harvest/report-20261029T130253544999Z-a8a4.json
```

Each outcome is written back to the report as it happens. A proposal is marked `applied` only
with the id of the thought the server stored; any other result marks it `failed` with a
one-line error, and the run goes on. Apply exits 1 when a capture failed; apply again to retry
the failed ones. Only one apply runs on a report at a time.

## Privacy

Transcript text is unclassified user data, so harvest treats it as `sensitive`:

- **Redaction.** Secret-shaped strings are replaced with `[REDACTED:<kind>]` before a proposal
  is written to a report. The kinds are `private-key` (a
  PEM private key block), `anthropic`, `openai`, `github`, `aws`, `slack` and `jwt` tokens,
  `authorization`: the credentials after `Bearer` or `Basic` in an `Authorization` header,
  quoted or not, and `assignment`: the value, eight characters or more, of a key named like
  `api_key`, `secret`, `token`, `password` or `passwd` set with `=` or `:`, including a JSON
  object printed inside a JSON string, whose quotes are escaped. `engram harvest show` lists
  the kinds a proposal had. Redaction matches these shapes only, so read a proposal before you
  apply it.
- **Sensitive by default.** A marked paragraph is never proposed as more portable than
  `sensitive`. A capture call keeps the portability the original call chose, and is
  `sensitive` when the call named none.
  `apply` captures each proposal at the portability the report shows. A harvested thought is
  therefore `sensitive` or stricter unless a capture call chose its tier, and the default
  brief, which holds `portable` thoughts only, leaves it out until it is relabelled or the
  brief runs with `--include-sensitive` (`include_sensitive` for `get_context`).
- **Reports stay on this machine.** Reports and the scan state live in
  `<vault>/.indexes/harvest/`. Every vault's `.gitignore` ignores `.indexes/`, so a report is
  never committed or synced. Report files are written with mode `0600`, and a report records
  each transcript's file name, never its full path.

## What a scan never takes text from

The parser (`src/engram/harvest/transcripts.py`) reads each file one line at a time and hands
each line to the reader for its format (`src/engram/adapters/`), which keeps only message text
and capture calls. A file no reader recognises gives nothing. The readers skip:

- in a Claude Code transcript, every line whose `type` is not `user` or `assistant`, and every
  `user` line marked `isMeta` (text the client injected, not the user's words);
- inside a Claude Code message, every content block other than `text` and a `tool_use` call to
  a tool whose name ends in `capture_thought`: thinking blocks, tool results and every other
  tool call are never read;
- in a Codex transcript, every line other than an `event_msg` whose payload is a
  `user_message` or an `agent_message`; a `session_meta` line gives the session id only, and
  `response_item` and `turn_context` lines are skipped.

Sidechain (subagent) turns are skipped for marked paragraphs unless
`harvest.include_sidechains: true` is set; a capture call is proposed whichever turn made it.

## No model is asked

A scan asks no model. The proposals come from fixed rules only: marked paragraphs and earlier
`capture_thought` calls. To have a model propose thoughts, let the client's own model read the
session and hand what it found to `engram harvest propose` (below), or call `capture_thought`;
harvest reviews what it finds.

## Proposals from your client, tied to a quote

engram cannot read a transcript for meaning, but your client's model can. `engram harvest
propose` takes what it found and checks each item against the transcript before anything is
written:

```bash
engram harvest propose ~/.claude/projects/<project>/<session>.jsonl --from proposals.json
```

`proposals.json` holds one object:

```json
{
  "proposals": [
    {
      "content": "[Lesson] The export job must read from the replica",
      "quote": "we moved the export to the replica after it locked the primary twice",
      "message_id": "optional: the message the quote is in"
    }
  ]
}
```

Each `quote` is copied from the transcript word for word. It is found when one message holds
it, comparing with every run of whitespace as one space; with `message_id`, only that message
counts. Case and punctuation must match, and a quote under 20 characters grounds nothing,
because so short a passage matches too easily. A quote copied from a redacted copy of the
transcript is found too.

An item whose quote is found becomes a proposal of kind `client` in an ordinary review report,
with the quote shown under it by `engram harvest show`. An item whose quote is not found is
left out, and the run names it and says why. With `--keep-ungrounded` it is kept, marked
`ungrounded`: `apply --all` skips it, and `apply --accept <id>` captures it when you decide
the paraphrase is fair. The content is redacted and held to `min_chars` and `max_chars` as a
marked paragraph is, and its tier is never looser than `sensitive`; an item may name a
stricter `portability`.

Applying a grounded proposal records its quote on the transcript source of the captured
thought, so the thought keeps the passage it rests on (see [PROVENANCE.md](PROVENANCE.md)).
A propose run takes the same lock as a scan, and leaves the transcript due its next scan.
There is no MCP tool for it: the command reads a transcript path you give it, and an MCP
tool that read any path a client named would read files the client should not reach.
`--format json` prints the summary as one object.

## Run it from Claude Code hooks

`engram harvest scan --format claude-hook` runs as a Claude Code `SessionEnd` or `PreCompact`
hook: it reads the hook's JSON from stdin, scans the `transcript_path` it names with the
deterministic extractors only, prints nothing, and exits 0 on every path; a failure is one
line on stderr. The registration is in [CLAUDE_CODE_HOOKS.md](CLAUDE_CODE_HOOKS.md). The Claude
Code plugin does not register these hooks; add them yourself to harvest each session.

A hook waits at most 5 seconds for another scan of the vault; a manual scan waits 30. It also
spends at most 5 seconds in all marking duplicates of stored thoughts: once that time is up,
the remaining proposals are left unmarked, the report's `duplicates_unchecked` counts them,
and apply checks them before capturing.

## Tune it

The `harvest:` block of the per-user config, `~/.config/engram/config.yaml`, sets what a scan
proposes. Every key is optional; these are the defaults:

```yaml
harvest:
  include_sidechains: false     # also read sidechain (subagent) turns
  max_proposals_per_scan: 200   # most proposals one scan writes, 1 to 5000
  min_chars: 25                 # shortest marked paragraph, marker included, at least 1
  max_chars: 2000               # longest marked paragraph before it is cut, at least 100
```

## State on disk

Everything harvest keeps is in `<vault>/.indexes/harvest/`, per machine:

| File | What it holds |
|------|---------------|
| `report-<id>.json` | One scan's proposals and each one's status |
| `report-<id>.json.lock` | The apply lock of that report |
| `scanned.json` | Each transcript's size and modification time at its last full scan, and the proposals it gave |
| `scan.lock` | The scan lock: one scan of the vault at a time |

## Limits

- A long transcript can outrun the hook's timeout; a manual `engram harvest scan <file>` finishes it.
- A hook that finds another scan running skips its transcript. Scan reads only the paths it is given, so that session is harvested when a later scan names its file or directory.
- A kill between writing a report and saving the scan state can make the next scan propose the same items again.
- While the index opens but cannot be queried (a missing table, say), every scan and every apply fails with one message, and nothing is proposed or captured until the index is fixed; an index that cannot be opened is skipped with a note and duplicates go unchecked.
- Deleting a report drops its proposals for good; moving `scanned.json` aside re-offers everything.
- A capture call whose tool result was an error is still proposed.
- Marker case is folded: `[lesson]` is proposed as `[Lesson]`.
- A marked paragraph inside a fenced code block is never proposed.
- A capture that times out after the server stored it is marked `failed` until the next apply, which deduplicates to the stored id.
- If the report cannot be rewritten after a capture (a full disk, say), that proposal stays `pending` while the thought exists; the next apply deduplicates.
- A capture call's own target vault is not kept: its proposal is applied to the vault the report was scanned for, like every other proposal.
- After a vault is renamed, its old reports name the old vault: apply refuses them and the brief no longer counts them, and a rescan proposes nothing because `scanned.json` has seen every id. To start over, move the old reports and `scanned.json` aside, then scan again.
- Nothing prunes a report once every proposal in it is resolved, so `list` grows by one report per scanned session.

Design rationale: [ADR 011](adr/011-review-gated-capture.md).
