# Provenance and freshness

A thought can record where its claim came from, when someone last checked that the
evidence still says so, and when to look again. engram reads no source itself: the MCP
client (or you, at the command line) checks the evidence, and engram records that it was
done. The design record is [ADR 013](adr/013-provenance-and-freshness.md).

## The fields

Four optional frontmatter fields, all additive. A thought without them reads exactly as
before.

```yaml
sources:
  - ref: https://example.org/spec      # what the claim rests on
    kind: url                          # url | file | transcript | thought
    checked_at: 2026-11-01T00:00:00Z   # last confirmed to say what the thought says
    quote: "the passage relied on"     # optional, verbatim
recheck_after: 2027-02-01              # check again from this date
recheck_when: when the spec reaches v2 # or under this condition, in words
status: active                         # Decision thoughts only: active | superseded | revisit
```

- A source is identified by its `ref` and `kind` together. Recording one that is already
  there keeps its place, takes the newer `checked_at`, and fills in a `quote` only where
  none was recorded. A thought records at most 50 sources.
- `status` is refused on anything but a `[Decision]` thought. Superseding a Decision writes
  `status: active` on the replacement and flips the archived original from `active` to
  `superseded`.
- Writing provenance never changes `updated_at`: checking evidence is not editing the
  thought.

Reading is lenient. A malformed value (an unparseable date, a source entry with no `ref`)
is left out of the parsed thought with a warning and stays in the file until something
rewrites that field. A key engram does not know, on the thought or inside a source entry,
is kept through every rewrite: linking, verify, supersede, a consolidation merge,
`move-thought` and bundle import.

## Freshness

Every read thought carries a `freshness` flag, worked out at read time and never stored:

| Flag | When |
|---|---|
| `recheck_due` | `recheck_after` is today or earlier |
| `sourced` | otherwise, at least one source is recorded |
| `unsourced` | otherwise |

`search_thoughts` and `fetch` return `sources`, `recheck_after`, `recheck_when`, `status`
and `freshness` on every result. `mcp.withhold_bodies_for` strips a source's `quote` along
with the body, since a quote is text from the thought's evidence.

## Recording provenance

At capture, through `capture_thought`'s `metadata`:

```json
{
  "content": "[Decision] keep the index regenerable",
  "metadata": {
    "sources": [{"ref": "docs/adr/001-storage-recipe.md", "kind": "file"}],
    "recheck_when": "when the storage format changes",
    "status": "active"
  }
}
```

A source given without `checked_at` is stamped with the time of capture. A capture that
lands on an existing thought as a duplicate adds its sources to that thought.

`engram harvest apply` records the transcript a thought came from as a source of kind
`transcript`. For a proposal made by `engram harvest propose`, whose quote was found in that
transcript, the source carries the quote too. An ungrounded proposal captured by name keeps a
plain transcript source: its quote was never found, so it is not recorded as evidence. See
[HARVEST.md](HARVEST.md#proposals-from-your-client-tied-to-a-quote).

## Verifying

`verify_thought` (MCP) and `engram verify` (CLI) record that a thought's evidence was
checked: the named sources, or all of them, get a fresh `checked_at`.

```bash
engram verify 0190f3c2-...                       # every recorded source checked now
engram verify 0190f3c2-... --ref https://example.org/spec
engram verify 0190f3c2-... --add url=https://example.org/v2 --recheck-after 2027-06-01
engram verify 0190f3c2-... --status revisit       # Decisions only
```

A `recheck_after` that has been reached is cleared by a verify that does not set a new
one; a later date is kept, and `recheck_when` is never cleared. A verify that would change
nothing, names a source the thought does not record, or sets `status` on a non-Decision is
refused and writes nothing. `engram verify` refuses while a serve or daemon process holds
the vault (exit 2); use the MCP tool then.

## Consolidation

A consolidation merge carries every member's sources onto the merged thought and the
earliest `recheck_after` among them; the archived members keep theirs.

The report reads the fields too (`engram consolidate`, which reads each thought's
frontmatter and never its body):

- **Staleness** anchors on the latest `checked_at` among a thought's sources when that is
  later than its `updated_at` (or `created_at`). A year-old thought
  verified last week is not stale; the candidate's `anchor` reads `checked_at`.
- **Recheck due** (`recheck_candidates`) lists every thought whose `recheck_after` date has
  arrived, oldest date first, then every Decision with `status: revisit`. Each entry carries
  its `recheck_when` text. Confirm one with `verify`, or supersede it.
- **Contradictions**: a pair in the contradiction band where both thoughts are Decisions
  with `status: active` is marked `both_active_decisions: true`, says so in its rationale,
  and is listed before every other pair, where the pair cap cannot cut it. Two live
  decisions on one topic is the case to settle first; engram still judges nothing.

## The brief

`engram brief` and `get_context` end a line, after its date, with what to know before
acting on it: `recheck due`, `revisit` or `superseded` (Decisions), and `unsourced` for a
thought of a `brief.mark_unsourced_prefixes` prefix (default `Decision` and `Domain`) that
records no source. See [CLAUDE_CODE_HOOKS.md](CLAUDE_CODE_HOOKS.md#tune-it).
