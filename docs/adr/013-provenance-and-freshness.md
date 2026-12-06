# ADR 013 - Provenance and freshness live in the frontmatter

## Status

Accepted.

## Context

A thought records what someone believed, not why or how recently it was checked. A vault
that grows for years fills with claims that were true once: an API limit, a team decision,
a version number. Age alone is a poor proxy, because an old fact that someone confirmed
last week is fresher than a new one nobody checked. The client's model can check a claim
against its source when asked; engram needs somewhere to record that it did, and to say which
claims are due.

## Decision

Four optional frontmatter fields carry provenance: `sources` (each `{ref, kind,
checked_at, quote?}`), `recheck_after`, `recheck_when` and, on Decision thoughts only,
`status`. They live in the markdown alone and are not indexed: markdown is the source of
truth (pinned invariant 1), and nothing searches on them.

engram reads no source. Checking is the client's job, under ADR 012's serve-then-record
pattern; `verify_thought` and `engram verify` record that a check happened.

`freshness` (`recheck_due`, `sourced`, `unsourced`) is computed at read time from those
fields and today's date, so it cannot go stale on disk.

Every field is additive and every rewrite path keeps keys it does not know, on the thought
and inside a source entry, so a file a later release writes survives an earlier one (pinned
invariant 7). Move-thought is the one exception by design: `links`, `supersedes` and
`superseded_by` name thoughts in the vault being left, so they stay behind.

Writing provenance does not touch `updated_at`.

## Alternatives considered

- **Index the fields in SQLite.** Rejected for now: nothing queries them yet, and a column
  is one more thing `reindex` must rebuild. Revisit if a filter on freshness is needed.
- **Fetch sources from engram.** Rejected: a network path out of the machine, and the
  judgement of whether a source still supports a claim belongs to the client's model.
- **A single `last_verified` timestamp.** Rejected: a thought resting on two sources can
  have one checked and one not, and the quote matters for grounded capture.

## Consequences

- The MCP surface has a `verify_thought` tool, and `capture_thought`'s metadata and every
  returned thought carry the optional fields. Both are additive under the v1.x wire contract.
- `status` gives consolidation and the brief something firmer than a prefix to tell a
  live decision from a replaced one.
- A malformed provenance value never makes a file unreadable; it is left out with a warning.
