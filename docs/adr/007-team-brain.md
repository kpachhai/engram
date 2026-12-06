# ADR 007 - Team Brain (multi-target write, GPG-bound attribution, per-prefix routing, server-side hook)

## Status

Accepted.

## Context

A small group (2-12 people) wants to capture into the same vault concurrently, with sender
attribution they can trust, policy enforced when a push arrives and a clear story for removing
someone.

The team vault builds on the multi-vault primitives of ADR 006. A new role, `team-write`,
joins `primary` and `read-only`. Where `primary` is "the one vault this engram captures into
by default" and `read-only` is "observable, never written", `team-write` is "accepts writes,
but only after a capture-time client-side gate and a push-time server-side hook".

Three risks shape the design:

1. **Attribution forgery.** A free-form user name is too weak when several people share a
   vault: anyone can `git config user.email alice@example.com` and write thoughts as Alice.
   Attribution has to bind to something the sender holds: their GPG primary key.
2. **Cross-machine index pollution.** A member running `git add -A` from the vault root would
   commit `.indexes/` SQLite files to the team remote and clobber every other member's index
   on each pull. A bundled `.gitignore` and a server-side `pre-receive` hook that refuses any
   push containing `.indexes/` paths close it from both sides.
3. **Recall is impossible.** Once someone has cloned the vault, the markdown is on their
   disk. Revocation stops future writes and reads against the live remote; it cannot delete
   copies already made. This is a structural property, stated as such.

## Decisions

### D1. A `team-write` role distinct from `primary` and `read-only`

`VaultMount.role` accepts `"primary"`, `"read-only"` and `"team-write"`. Any number of
`team-write` vaults may sit beside the single primary. A `team-write` vault requires
`remote_url`; config load refuses one without it (`team_write_requires_remote`).

**Why a new role rather than overloading `primary`**: there is exactly one primary per user,
and overloading it would make "which vault takes this capture by default" ambiguous. A new
role is additive; single-user configurations see no change.

### D2. The per-thought portability gate beats routing rules

`portability=block` always lands in the personal primary, whatever the explicit `vault:`
argument, the per-prefix routing rules or the team policy say. `sensitive` follows routing
only when the destination team vault's policy declares `accept_sensitive: true`. `portable`
follows the routing chain unrestricted.

**Why**: portability is the user's hard contract about where a thought may travel. Routing is
a convenience layer and never overrides it.

### D3. Two-layer enforcement

The client side is canonical for **capture-time** policies: `block` routing and the
member-enrollment refusal. These fire before any disk write or push attempt; the server hook
can only inspect what reaches it.

The server side is canonical for **push-time** policies: the prefix allowlist, the source
allowlist, `captured_by` against the git committer, `.indexes/` refusal, force-push refusal,
and steward-only changes to `members.yaml` and `team-policy.yaml`.

The layers compose: a client-side bypass (an old client, a fork, a hand-edited file) does not
breach the boundary, because the server hook catches it.

### D4. Sender identity binds to the GPG primary-key fingerprint

The canonical sender id is the member's GPG primary signing key fingerprint (40 hex).
Members are enrolled in `members.yaml`, which is committed to the team remote. A capture into
a `team-write` vault refuses with `team_member_not_enrolled` when the local key is not
enrolled.

**Subkey resolution**: `git verify-commit` may report a signing subkey. The hook resolves it
to its primary through `gpg --with-colons`; `members.yaml` always stores the primary.

Rotating a subkey needs no change to `members.yaml`. Rotating a primary key does, and is a
steward operation (`engram team-vault rotate-member-key`).

### D5. Cross-vault `move-thought` metadata contract

`engram move-thought <vault>/<id> --to <vault>` keeps `id`, `created_at` and `captured_by`:
the thought is the same human capture, and moving it resets neither its time nor its author.
The `source` chain gains `moved-from:<source-vault>:<source-vault-id>` so every move is
auditable; a chain deeper than 5 raises a doctor WARN and one deeper than 10 is refused.

The source vault keeps a `[MovedTo]` tombstone (`Thought <id> moved to <target-vault> on
<timestamp>`), so its git history records the move.

**Locking**: locks are taken in lexicographic order of vault name, so concurrent moves cannot
deadlock.

### D6. A persistent push queue survives restarts

Pending pushes persist to `<vault>/.engram/push-queue.local`, one line per pending thought.
A full disk at enqueue raises `PushQueuePersistenceFailed`, which reaches the capture as a
refusal, so the user knows the thought was not durably queued. An authentication failure
during a push moves the affected files to an orphan tarball under
`<personal>/.engram/orphans/`, which `engram team-vault orphan-recover` triages.

A partial trailing line left by a kill mid-append is dropped on reload and reported as a
doctor INFO row.

### D7. A globally unique `vault_id`; the user-facing name is a per-machine alias

`vault_id = sha256(remote_url)[:16]`. Two machines may use different aliases for the same
team vault; the registry indexes by id. `engram team-vault join --as <local-alias>` picks an
alias when the preferred name is already taken on that machine.

### D8. Stewards are GPG fingerprints in `team-policy.yaml`

Stewards may rotate keys, redact history, restore from a local clone to a new remote and
change policy or membership. Whoever runs `engram team-vault setup` becomes the first steward;
an existing steward adds others with `engram team-vault add-member --steward <fingerprint>`.

The server hook enforces steward-only changes: a push that modifies
`.engram/team-policy.yaml` or `.engram/members.yaml` is refused unless the committer's primary
fingerprint is in the `stewards:` list of the tree before the push.

### D9. A removed member's local clone remains readable

When someone is removed, their push access is revoked at the remote, and their local mount of
the team vault degrades to `frozen-read-only`: captures refuse, and `engram doctor` reports
`team_membership_revoked`. The markdown already on their disk stays there, and the operating
system lets them copy it. `engram team-vault unmount --remove-local <name>` is the exit ramp;
the team accepts that revocation does not delete copies already distributed.

### Defaults

| Question | Default | Why |
|----|----------|-----------------|
| GPG required at setup? | Yes | Without it, attribution collapses. `docs/TEAM_BRAIN_GUIDE.md` walks through `gpg --gen-key`. |
| `auto_route` default? | Off (opt-in) | A capture should land where the user expects; routing by prefix is a choice. |
| Does `move-thought` rewrite history? | No; it leaves a tombstone | A rewrite needs a force-push, which conflicts with concurrent writers and with the hook's non-fast-forward refusal. |
| `--adopt-existing` scope? | Minimal | It adds the canonical team files to an existing repository; it does not infer a prefix taxonomy from existing markdown. |
| GPG key rotation? | Prior thoughts stay under the old fingerprint | History is immutable; `members.yaml` lists several fingerprints per member, and `rotate-member-key` adds the new one and marks the old one `superseded_by:`. |
| Push queue per vault or global? | Per vault | Each vault has its own remote, credentials and retry semantics; a global queue would couple unrelated failures. |

## Consequences

### Positive

* **Trustworthy attribution**: a GPG-bound sender id makes "postmortems by alice" verifiable.
* **Defense in depth**: two enforcement layers compose; one bypass does not breach the
  boundary.
* **Compatible**: a client that passes no `vault:` argument, with `auto_route: false`, sees
  plain multi-vault behaviour.
* **Visible**: dedicated doctor checks report team-vault health (pending pushes, missing
  enrollment, stale policy and so on).

### Negative

* **GPG bootstrap friction**: non-technical teams may struggle with `gpg --gen-key`. The guide
  walks through it; a managed identity layer would remove the step.
* **No recall**: removed members keep their clones (D9).
* **Server-hook complexity**: the `pre-receive` hook is its own code surface (Python 3.10+,
  standard library only, with a small vendored YAML parser) and has to be installed on the
  remote.

## Alternatives considered

* **A free-form sender id** - rejected; see risk 1. If GPG friction proves too high for
  non-technical teams, a managed identity layer is the place to look.
* **Server-side enforcement only** - rejected: `block` routing must happen before a thought is
  written to the team vault at all, which only the client can do.
* **Capability tokens for fine-grained access** - not built. Revisit when an organisation
  needs per-prefix or per-thought scopes for compliance.
* **An HTTP API beside MCP over stdio** - not built; engram has no network listener
  (`docs/DEPLOYMENT_MODEL.md`).
* **Live git-pull friend-share with capability tokens** - not built; friend-share uses
  bundles (ADR 006).

## See also

* `docs/TEAM_BRAIN_GUIDE.md` - operator setup walkthrough.
* `docs/adr/006-multi-vault-and-bundles.md` - the multi-vault primitives the team vault
  builds on.
* `docs/adr/005-sync-coordinator.md` - the sync coordinator each writer runs.
