# ADR 005 - Sync coordinator state machine and cross-vault contamination guard

## Status

Accepted. Builds on ADR 003 (system git CLI as the sync transport).

Implementation: `engram.sync.coordinator`, `engram.sync.identity`, `engram.sync.startup_probes`.

## Context

ADR 003 fixes the transport: engram drives the system git CLI, never a library. Two questions remain:

1. **When does engram commit and push?** Pushing on every capture produces thousands of single-thought commits; pushing on a long timer risks losing thoughts to a crash. The coordinator must be a state machine so its decisions are auditable and its transitions are testable.
2. **How does engram avoid pushing personal thoughts to a work remote, or the reverse?** Without a guard, a misconfigured remote URL silently leaks one vault's content into another's history.

Several failure modes also need an explicit decision: an upstream force-push, conflict markers left in a thought, and a vault inside a cloud-sync folder.

## Decision

### State machine

The coordinator owns nine explicit states, encoded as `enum.StrEnum`:

| State | Meaning |
|---|---|
| `idle` | Nothing pending. |
| `debouncing` | Captures queued; debounce timer armed. |
| `committing` | Running `git commit`. |
| `committed_not_pushed` | Local commit succeeded; push failed for a non-retry reason. Resumes on the next tick or on startup. |
| `fetching` | Running `git fetch` as part of non-fast-forward recovery. |
| `pushing` | Running `git push`. |
| `auth_required` | An authentication failure; never retried automatically. The operator fixes credentials. |
| `manual_resolution_required` | A terminal error (force-push gap, rebase conflict, unclassified failure). The operator runs `engram sync --resume` after fixing the repository by hand. |
| `disabled` | `sync.disabled: true`; no loop runs. |

Allowed transitions are listed in `ALLOWED_TRANSITIONS`. A disallowed transition raises `SyncError` rather than silently advancing. A separate escape hatch lets crash handling reach `manual_resolution_required` from any state.

### Force-push gap (reflog gate)

Before `git pull --rebase` runs as part of non-fast-forward recovery, the coordinator:

1. records the previous `origin/<branch>` SHA with `git rev-parse`;
2. runs `git fetch`;
3. checks that the previous SHA is still reachable from the new `origin/<branch>` with `git merge-base --is-ancestor`.

If it is not, an upstream force-push has rewritten history past the local view. The coordinator moves to `manual_resolution_required` and does not rebase, so local commits are never silently lost to a remote rewrite.

### Force semantics

- The coordinator never runs `git push --force`.
- It may run `git push --force-with-lease` only after the reflog gate passed and a clean rebase landed.
- `--force` is reserved for work the operator does outside engram.

### Cross-vault contamination guard

Each vault may carry a machine-local file at `<vault>/.engram/identity.local` (gitignored, never committed) with two fields:

```yaml
vault_id: your-username-personal
expected_remote_pattern: '^git@github.com:your-username/.*-personal\.git$'
```

The `vault_identity_remote_match` startup probe reads it, resolves `git remote get-url origin` and refuses to start when the URL does not match the pattern. The check runs again before every push, so a mid-session `git remote set-url` cannot leak. A missing identity file is a WARN rather than a FAIL: the guard is opt-in, and it is the only way to enforce contamination prevention.

### Conflict markers

`engram serve` scans `thoughts/*.md` at startup for paired `<<<<<<<` and `>>>>>>>` markers and refuses to serve when it finds them: indexing such a file would break its YAML frontmatter. A lone `=======` is a markdown horizontal rule and does not trigger the check.

### Cloud-sync refusal

The startup probes FAIL when `.git/` resolves under a known cloud-sync folder (Dropbox, iCloud Drive, Google Drive, OneDrive, Box, pCloud, MEGA). SQLite and `.git/` are unreliable there, because the provider's upload model collides with SQLite's WAL and with git's renames. Multi-machine sync is git's job, from a folder no sync agent watches.

## Consequences

### Positive

- Every transition is auditable through an in-memory ring buffer of the last 256 events and through `engram doctor`.
- The force-push property is a unit test, not operator vigilance.
- A read-only vault (`sync.role: read-only`) is enforced three times: a startup probe FAILs `role: read-only` with `auto_push_on_capture: true`, the push cycle skips immediately, and `engram sync --push` refuses with `vault_read_only`.

### Negative

- The state machine is more code than a flat commit-then-push function. Its invariants are testable as transition properties, which the flat version's are not.
- The reflog gate costs one extra `git rev-parse` per recovery attempt, and only on the non-fast-forward path.

### Operator burden

- Each vault's `.gitignore` must cover `.indexes/` and `*.sqlite*`; a startup probe FAILs otherwise.
- Each vault should have `.engram/identity.local` for the contamination guard (WARN when missing).
- `engram clone-vault` is the recommended way to clone a vault remote, because it removes `.git/hooks/` before checkout, so a hook planted in the remote never runs.

## Alternatives considered

- **Call `git pull` and `git push` directly, without a state machine.** Rejected: transitions cannot be audited from log lines alone, and the recovery states (`committed_not_pushed`, `auth_required`) need persistent state across ticks that a flat function cannot express without the same machinery.
- **A git library instead of the system CLI.** Rejected by ADR 003.
- **Sign every commit by default.** Rejected: most users have no GPG setup on day one, and requiring it would block adoption. `signed_pull_required` is opt-in, and `engram doctor` WARNs when it is on but the trusted-keys file is missing.
- **Resolve conflicts automatically with a merge driver.** Rejected: concurrent edits to the same thought from two machines are a known limitation that git surfaces, rather than one engram papers over. Separate vaults (ADR 006) keep the blast radius small.

## References

- `docs/MULTI_MACHINE_SETUP.md` - operator setup guide.
- `src/engram/sync/coordinator.py` - the state machine.
- ADR 003 - system git CLI transport.
