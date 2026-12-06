# Claude Code hooks: a memory brief at session start, a harvest at session end

`engram brief` prints a short memory brief: the thoughts a session should know about
before you type anything. As a Claude Code `SessionStart` hook it puts that brief at the top
of every session, so the model starts from your standing rules, your open work and your recent
decisions instead of an empty context. The MCP tool `get_context` returns the same brief to a
client that asks for it.

`engram harvest scan` works the other end of the session: as a `SessionEnd` and `PreCompact`
hook it reads the session's transcript and proposes the thoughts it finds there for review. See
[Harvest each session when it ends](#harvest-each-session-when-it-ends).

## Install the Claude Code plugin

The plugin in `integrations/claude-code/` sets up everything on this page in one step: the
engram MCP server, the brief at `SessionStart`, the harvest at `SessionEnd` and `PreCompact`,
and a `/engram:weekly-review` skill. It is packaging only. Each part runs the `engram`
command you installed, with the same options this page describes, so the plugin adds no
behaviour of its own and needs no network.

Install engram first (`uv tool install engram-mcp-server`, or pipx), then in Claude Code:

```text
/plugin marketplace add <owner>/engram
/plugin install engram@engram
```

`<owner>/engram` is the GitHub repository you install from; a local clone works too
(`/plugin marketplace add /path/to/engram`). The marketplace file is
`.claude-plugin/marketplace.json` at the repository root.

Three environment variables, read by the plugin's scripts only, adjust it:

| Variable | Effect |
|---|---|
| `ENGRAM_BIN` | the `engram` executable to run, when it is not the one on `PATH` |
| `ENGRAM_VAULT` | passed as `--vault` to every command |
| `ENGRAM_CONFIG` | passed as `--config` to every command |

When engram cannot be found or does not run, the plugin says so rather than carrying on as
if memory were empty:

- the `SessionStart` hook still exits 0, and tells both you and the model that engram memory
  is unavailable this session and why, so the model does not assume earlier memories exist;
- the harvest hook exits 1 with one line naming the problem, which Claude Code shows without
  blocking the session;
- the MCP server's launcher exits 127, so the server shows as failed in `/mcp`.

The weekly review never starts on its own: its skill sets `disable-model-invocation`, so
it runs only when you type `/engram:weekly-review`. It walks the pending harvest reports
(accepting or rejecting only what you choose), drafts quoted proposals from a transcript you
name for `engram harvest propose`, runs `engram consolidate` as a report, and finishes with
`engram doctor --strict`.

If you use the plugin, leave out the settings below; both would run each hook twice.

## What the brief contains

One header line, then up to four sections, in this order:

| Section | What it lists | Default |
|---------|---------------|---------|
| Core | The newest thoughts of each standing prefix | `Style`, `Workflow`, `Domain`; 3 per prefix |
| Open loops | Action items and parked work that no `resolves` link closes | `Action Item`, `Parked`; up to 6 |
| Recent | Decisions and lessons updated lately | `Decision`, `Lesson`, `Friction`, `Resolution` updated in the last 14 days; up to 8 |
| Relevant | Thoughts that match the query | up to 6 |

A thought appears once, in the first section that lists it. Each item is one line: its
prefix, its text cut to 400 characters (a cut ends with ` [...]`), its full id (the one
`fetch` takes) and the date it was last updated. The header gives the number of thoughts, an
estimate of their tokens and the date:

```text
Memory brief from engram: 2 thoughts, about 53 tokens, as of 2026-10-20. Full text: fetch(id) or search_thoughts.

## Core
- [Style] Answer in short plain sentences. (id 01a14e3d-4280-7a3c-84f1-9e02b7d4c815, 2026-10-18)

## Open loops
- [Action Item] Write the migration notes for the index change. (id 01a15363-9e80-7b41-8e07-a9c3d2f60e91, 2026-10-19)
```

When harvest proposals wait for review, the header gains a second line with their count:

```text
Pending harvest proposals: 3 (review with: engram harvest list)
```

It counts the proposals still pending that duplicate no stored thought; with none, the header
is one line. See [HARVEST.md](HARVEST.md).

The whole brief, header included, stays within a character budget: 6000 by default. The
thoughts that do not fit are left out from the end; `--format json` counts them as `omitted`.

## Privacy default

The brief goes into the model's context, so by default it holds `portable` thoughts only:

- `block` thoughts never appear, whatever you pass.
- `sensitive` thoughts appear only with `--include-sensitive` (the `include_sensitive`
  argument of `get_context`).

A `[Domain]` thought is captured as `sensitive` unless the capture sets another portability,
so the Core section lists `[Domain]` thoughts only with `--include-sensitive` or once they are
marked `portable`.

## Enable it

Without the plugin, add this to `~/.claude/settings.json`:

```json
{
  "hooks": {
    "SessionStart": [
      {
        "matcher": "startup|resume|clear|compact|fork",
        "hooks": [{ "type": "command", "command": "engram brief --format claude-hook", "timeout": 10 }]
      }
    ]
  }
}
```

If Claude Code reports that `engram` was not found, replace `engram` in `command` with the
absolute path that `which engram` prints.

The matcher runs the hook on every way a session starts, including after `/clear` and after
the context is compacted, when an earlier brief is no longer in the context.

With `--format claude-hook` the command:

- reads the hook's JSON from stdin and takes its `cwd`;
- matches the Relevant section against the name of the git repository that holds `cwd`
  (its top-level directory), or the name of `cwd` itself outside a repository; `--query`
  replaces that;
- prints one JSON object, `{"hookSpecificOutput": {"hookEventName": "SessionStart",
  "additionalContext": "<the brief>"}}`, or nothing when the brief has no thought;
- caps the budget at 9000 characters, below the 10,000 characters Claude Code accepts from a
  hook before it moves the text to a file and shows the model only a preview;
- never fails the session: when anything goes wrong (no vault configured, no index yet,
  unreadable stdin, a mistyped option) it exits 0, prints nothing on stdout and writes one
  line on stderr.

The command opens the index read-only, so it is safe while the engram daemon runs, and it
loads no embedding model.

To use another vault than the primary one, add `--vault <name>` (a vault from your per-user
`vaults:` list) or `--config <path to the vault's engram.config.yaml>` to the command.

## Limits

- Relevant is keyword-only in the hook: a thought worded differently from the query appears
  only through `get_context`, which also ranks by meaning.
- Keyword search keeps function words such as "the" and "to", so a natural-language `--query`
  can bring in weak matches that share only those words; the default query rarely does.
- The default query is the name of the top-level directory, so a worktree or a clone under
  another name matches that name.
- The brief reads the index, not the markdown: a thought that git pulls in appears once the
  daemon reindexes it. A thought whose markdown file is gone is left out, and until the
  reindex its section shows one item fewer.
- On `resume` and `fork` the hook adds a fresh brief, whatever the restored transcript already
  holds.
- The exit-0 guarantee starts once `engram brief` is running: with the settings above, a
  missing binary or a broken install fails before it. The plugin's hook reports both instead
  (see [Install the Claude Code plugin](#install-the-claude-code-plugin)).
- The default brief leaves out `sensitive` thoughts, which includes `[Domain]` thoughts by
  default; pass `--include-sensitive` to add them.

## Try it by hand

```bash
engram brief                       # the brief as text
engram brief --format json         # text, included_ids, omitted, sections
engram brief --query "index migration" --include-sensitive
echo "{\"cwd\": \"$PWD\"}" | engram brief --format claude-hook
```

## Tune it

The `brief:` block of the per-user config, `~/.config/engram/config.yaml`, sets what the
brief holds. Every key is optional; these are the defaults:

```yaml
brief:
  max_chars: 6000        # budget for the whole brief, 500 to 50000
  per_item_chars: 400    # longest text shown for one thought, at least 80
  core_prefixes: [Style, Workflow, Domain]
  core_per_prefix: 3
  open_prefixes: [Action Item, Parked]
  open_max: 6
  recent_prefixes: [Decision, Lesson, Friction, Resolution]
  recent_days: 14
  recent_max: 8
  relevant_max: 6
  mark_unsourced_prefixes: [Decision, Domain]
```

A line ends, after its date, with what to know before acting on it: `recheck due` once the
thought's `recheck_after` date has arrived, `revisit` or `superseded` for a Decision with that
status, and `unsourced` for a `mark_unsourced_prefixes` thought that records no source. An empty
list turns the last one off. [PROVENANCE.md](PROVENANCE.md) covers the fields.

A count of 0 (`core_per_prefix`, `open_max`, `recent_max`, `relevant_max`) leaves that section
out. `--max-chars` overrides `max_chars` for one run. An unknown key or an out-of-range value
makes the config invalid: the text and json formats exit 2 and name the field, and the hook
format writes that message on its one stderr line.

The MCP tool is described in the [README](../README.md) and in
[ARCHITECTURE.md](ARCHITECTURE.md); the per-user config layout in
[MULTI_VAULT_SETUP.md](MULTI_VAULT_SETUP.md).

## Harvest each session when it ends

`engram harvest scan --format claude-hook` reads the session's transcript when the session ends
and before its context is compacted, and writes the thoughts it proposes to a review report.
Nothing is captured until you apply the proposals; [HARVEST.md](HARVEST.md) covers the review.

Add this to `~/.claude/settings.json`, beside the `SessionStart` entry:

```json
{
  "hooks": {
    "SessionEnd": [{ "hooks": [{ "type": "command", "command": "engram harvest scan --format claude-hook", "timeout": 30 }] }],
    "PreCompact": [{ "hooks": [{ "type": "command", "command": "engram harvest scan --format claude-hook", "timeout": 30 }] }]
  }
}
```

If Claude Code reports that `engram` was not found, replace `engram` in `command` with the
absolute path that `which engram` prints.

With `--format claude-hook` the command:

- reads the hook's JSON from stdin and takes its `transcript_path`, the one field it reads;
- scans that file with the deterministic extractors only (marked paragraphs and
  `capture_thought` calls); engram calls no model;
- writes any new proposals to a report under `<vault>/.indexes/harvest/`, and records the
  file as scanned, so the `SessionEnd` scan after a `PreCompact` scan offers only what is new;
- waits at most 5 seconds for another scan of the same vault, and skips the transcript when
  that scan is still running;
- prints nothing on stdout and exits 0 on every path; when anything goes wrong (no vault
  configured, no `transcript_path`, a file it cannot read, a busy scan lock) it writes one
  line on stderr.

The `timeout` of 30 seconds gives a long transcript time to finish; a transcript that outruns
it is finished by a manual `engram harvest scan <file>`. `--vault <name>` and
`--config <path>` select another vault here as they do for `engram brief`.

Try it by hand:

```bash
echo "{\"transcript_path\": \"$HOME/.claude/projects/<project>/<session>.jsonl\"}" | engram harvest scan --format claude-hook
engram harvest list
```
