# ADR 003 - Sync model: system git CLI, no library

## Status

Accepted. ADR 005 builds the sync coordinator on this transport.

## Context

engram is a multi-machine personal-memory backend. The same vault (markdown plus index) needs to converge across a personal laptop, a work laptop, a remote shell and so on. The sync transport is the single biggest design risk: get it wrong and the user loses thoughts or, worse, silently overwrites them.

Three constraints shape the choice:

1. **Conflicts are inevitable.** Two machines edit the same thought between syncs. The transport must either prevent conflicts (server-side locking, which needs a hosted service engram refuses to depend on) or expose them as first-class events.
2. **Users already trust git.** Every developer-adjacent user already has a git remote (GitHub, GitLab, a self-hosted forge). A custom replication protocol would ask them to trust a new service.
3. **Cross-machine privacy boundaries are real.** A personal vault must not be reachable from a work laptop. Two physically separate git remotes are the simplest possible enforcement.

## Decision

The sync transport is the **system `git` CLI**, invoked through `subprocess.run([...])` with a curated environment. No `pygit2`, no `dulwich`, no embedded library.

* **Why system git, not a library?** Battle-tested on every supported platform. No version skew between engram's bundled code and the user's git. Transparent to the user, who can `git log` their own vault. Conflict resolution is git's well-understood model.
* **Why a curated environment?** Four variables are set on every invocation: `GIT_TERMINAL_PROMPT=0` (never prompt for credentials), `GIT_MERGE_AUTOEDIT=no` (never open an editor), `GIT_ASKPASS=true` (no interactive password fallback) and `GIT_LFS_SKIP_SMUDGE=1` (never fetch LFS objects on the hot path). The wrapper is `run_git` in `src/engram/utils/run_command.py`.
* **When does sync run?** A capture calls the storage layer's post-capture hook, which the sync coordinator (ADR 005) turns into a debounced background `git add`, `commit` and `push`.

## Consequences

### Positive

* No new infrastructure for the user to manage.
* Conflict semantics are git's. engram does not invent CRDTs, last-write-wins or vector clocks.
* The privacy boundary is enforced by physically separate remotes: the work vault's repository simply has no personal remote configured.
* `engram doctor` shells out to git for sync health checks.

### Negative

* Sync latency is bounded by `git push`, typically one to three seconds for a small commit. Acceptable at personal scale; real-time collaboration is out of scope.
* Conflict UX is git's: a merge conflict in a markdown file lands as conflict markers. `engram serve` detects paired markers at startup and refuses to serve until they are resolved (ADR 005).
* Git over SSH needs SSH keys. engram adds no new key surface: it uses the keys the user already manages for their development work.

## Alternatives considered

* **A custom replication protocol over an engram-run service** - rejected. It creates a hosted dependency and breaks the sovereignty property engram exists for.
* **Dropbox / iCloud / Google Drive as the transport** - rejected as the primary mechanism. Cloud-sync agents can pick up `<file>.tmp` mid-rename and break atomic writes, and SQLite and `.git/` are unreliable under them; a `.git/` under a known cloud-sync root fails the startup probe (ADR 005).
* **Filesystem replication (Syncthing, rsync)** - viable for advanced users, not the primary path. Same atomic-write concern as cloud sync.
* **An embedded git library (`pygit2`, `dulwich`)** - rejected. A large dependency for no gain over the system git the user already trusts.

## References

* `src/engram/utils/run_command.py` - `run_git` with the curated environment.
* `src/engram/sync/gitops.py` - the git operations the coordinator runs.
* `docs/MULTI_MACHINE_SETUP.md` - operator guide.
