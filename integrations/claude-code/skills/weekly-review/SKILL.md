---
name: weekly-review
description: Review a week of engram memory with the user - pending harvest proposals, new proposals from recent sessions tied to verbatim quotes, near-duplicates and stale thoughts, thoughts due a recheck, and vault health. Applies only what the user accepts. Run by hand with /engram:weekly-review.
disable-model-invocation: true
---

# Weekly memory review

Walk the user through what engram has gathered and what needs their judgement. engram calls
no model: you read and propose, engram checks and records, and the user decides. Nothing
reaches the vault, and nothing in it changes, without the user's yes to that item.

Run each `engram` command with the Bash tool. If `engram` is not found, stop and say so: the
plugin's scripts read `ENGRAM_BIN`, but a shell command here does not.

## 1. Proposals waiting for review

```bash
engram harvest list
```

For each report with pending proposals, run `engram harvest show <report>` and show the user
each pending proposal: its text, its kind, and its quote when it has one. Mention a proposal
marked `ungrounded` or as a duplicate of a stored thought before asking about it.

Ask which to accept and which to reject, then record exactly that:

```bash
engram harvest apply <report> --accept <id>[,<id>...] --reject <id>[,<id>...]
```

Never use `--all` unless the user asks for every proposal in that report.

## 2. Anything the harvest missed

Ask whether any session this week holds something worth keeping that step 1 did not show. If
the user names a transcript (Claude Code keeps them as `.jsonl` files under
`~/.claude/projects/`), read it and draft proposals in a JSON file:

```json
{"proposals": [{"content": "[Lesson] ...", "quote": "the passage, copied exactly"}]}
```

Each `quote` must be copied from the transcript character for character, at least 20
characters long; a paraphrase is refused. Then:

```bash
engram harvest propose <transcript> --from <file>
```

Show the user what it reports, then review the new report as in step 1.

## 3. Duplicates, stale thoughts and rechecks

```bash
engram consolidate
```

This only reports. Walk the user through its sections, the thoughts due a recheck first:
for each, ask whether its sources still say what it says. On a yes, record it:

```bash
engram verify <id> --recheck-after <YYYY-MM-DD>
```

For near-duplicates, stale thoughts and contradictions, note what the user wants done.
`engram consolidate --apply` changes the vault and needs `engram daemon stop` first: run it
only when the user asks, and tell them the daemon restarts when a session next needs it.

## 4. Vault health

```bash
engram doctor --strict
```

Report each row that is not OK in one line, with the fix doctor gives. Exit 3 means a check
did not run; say which, since a clean run is not evidence that it passed.

## 5. Close

Sum up in a few lines: what was captured, rejected, verified and left for later.
