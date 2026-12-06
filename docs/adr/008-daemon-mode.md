# ADR 008 - Daemon mode (per-vault UDS daemon and auto-spawning proxy)

## Status

Accepted.

## Context

A vault is owned by one process at a time: whoever holds its `fcntl.flock` advisory lock
holds the SQLite index, the sync coordinator and the loaded embedding model. One MCP client
session per vault fits that model directly. Two sessions against the same personal vault (one
for the feature work, one for the documentation) do not: the second process would fail to
take the lock, and every workaround (one vault per session, taking the lock from the first
session, a separate memory service) is worse than the problem.

engram therefore runs a per-vault daemon that owns the vault, and `engram serve` is a thin
proxy that starts the daemon on first use and attaches to it as one of many clients. The MCP
wire format a client sees is the same either way, so a client's configuration names only
`engram serve`. The implementation lives in `src/engram/daemon/` and
`src/engram/cli/daemon.py`.

Three constraints shape the design:

1. **The MCP wire format is stable** (pinned invariant 6). Every byte the proxy sends a client
   is a byte the daemon's FastMCP handler produced. The daemon invents no MCP semantics; it is
   the same server behind a Unix Domain Socket multiplexer.
2. **Two-layer enforcement at security boundaries** (pinned invariant 4). Same-user access
   combines socket file permissions (0o600 in an owner-only directory) with `SO_PEERCRED` /
   `getpeereid` on every accepted connection. Either alone is weaker than both.
3. **Portability is enforced where the vault is opened.** The daemon owns the single storage
   facade for its vault, so every portability check runs in one long-lived process.

## Decisions

### D1. One daemon per vault

The daemon owns the `VaultLock`, the `VaultStorage` (with its one shared SQLite connection),
the `SyncCoordinator`, the `FastEmbedProvider` and the built FastMCP server. It listens on a
per-vault socket at `<vault>/.indexes/engram.sock`.

**Why per vault rather than per user.** The multi-vault primitives of ADR 006 already mount
extra vaults read-only inside one server, so the daemon for a primary vault mounts its extras
through the same path and cross-vault search keeps working in-process. A per-user daemon would
need its own mount and permission rules.

### D2. Auto-spawn on first `engram serve`

The proxy half of `engram serve` tries to connect to the socket first. On a miss it takes a
per-vault spawn lock, forks and executes `engram daemon start --vault-path <path>
--readiness-fd <fd>`, waits for `ready\n` on the readiness pipe, then attaches.

**Why auto-spawn rather than a separately started service.** The user experience is "open the
client, the engram tools are there". A required manual `engram daemon start` step would break
that. A login-time service is possible for anyone who wants to avoid the first session's
start-up cost; auto-spawn is the default.

### D3. Unix Domain Socket rather than HTTP on loopback

The wire is `AF_UNIX` `SOCK_STREAM` with newline-delimited JSON-RPC framing. No TCP, no TLS,
no Authorization header.

**Why a Unix socket.** File permissions plus peer credentials give a same-user security model
with no extra moving parts. HTTP on loopback needs a port allocation scheme, an auth token and
its rotation (`127.0.0.1` cannot be trusted on a multi-user host) and a TLS decision. A Unix
socket sidesteps all of them.

### D4. Daemon startup order

Before anything else, the daemon calls `os.setsid()` to start its own session and process
group and redirects file descriptors 1 and 2 to `/dev/null`. A SIGTERM sent to the spawning
proxy's process group (for example when a client session closes) therefore never reaches the
daemon, and writes to an inherited stdout cannot fail with `BrokenPipeError` after the proxy
exits.

Then, in order: install signal handlers, acquire the `VaultLock`, run the startup probes,
detect cloud-sync paths, open the storage and build the coordinator and the FastMCP server,
unlink any stale socket file, bind, `chmod 0o600`, write `engram.state.json` with the PID and
hostname, write `ready\n` to the readiness pipe and enter the accept loop.

**Why this order.** Signal handlers before resources, so a SIGTERM during start-up still
cleans up. The lock before the bind, so two racing spawners cannot both get past it. Unlink
before bind, so recovering from a stale socket is part of the spawn. The state file after the
bind, so a status reader can trust the file whenever it exists. `ready` last, so the proxy
attaches only to a daemon that can serve.

### D5. Graceful shutdown drain and two-phase idle shutdown

Shutdown runs in a fixed order with explicit budgets: close the listener, wait for in-flight
calls (`shutdown_drain_seconds`), flush the coordinator (`coordinator_flush_seconds`, separate
from the 60-second wait in `engram daemon stop`, so a long git push does not race the CLI's
timeout), close storage, release the vault lock, and unlink the socket and the state file.

Idle shutdown is two-phase: an `asyncio.Lock` guards both the re-check of connected proxies
and the listener close, so a client that reconnects during the countdown is never dropped.

### D6. FastMCP per-connection dispatch through the low-level server

FastMCP exposes only entry points that own the event loop and the process's stdio
(`run_stdio_async` and similar). To serve one MCP session per socket connection, the daemon
drives FastMCP's underlying `mcp.server.lowlevel.server.Server` (`FastMCP._mcp_server`) with
anyio in-memory streams for each accepted connection. Every access to that attribute goes
through one shim, `src/engram/daemon/fastmcp_dispatch.py`, and a contract test
(`tests/daemon/test_dispatch_isolation.py`) fails loudly if a fastmcp release moves or renames
it.

The contract is the upstream MCP SDK's, not fastmcp's own: the stream, `SessionMessage` and
`Server.run` pattern belongs to the `mcp` package, which changes far less often than fastmcp's
internals. The shim and the test bound the risk of relying on an underscore-prefixed
attribute.

## Alternatives considered

### A1. One daemon per user, mounting every vault

Rejected. The per-vault daemon reuses the existing read-only mount path for extras. A per-user
daemon would need its own cross-vault routing and permission rules: a larger blast radius for
no clear benefit.

### A2. An HTTP server on a per-vault loopback port

Rejected. It brings port allocation, auth-token rotation, an optional TLS layer and
CORS-shaped questions. A Unix socket has a smaller threat surface and strictly stronger
same-user guarantees.

### A3. Daemon mode behind an opt-in flag

Rejected as the default: an opt-in leaves the common case (several sessions on one vault)
broken. `engram serve --no-daemon` remains as an escape hatch for embedded use and debugging.

### A4. Reuse `run_stdio_async` through per-connection pipe pairs

Rejected. `run_stdio_async` reads `sys.stdin` and writes `sys.stdout`; it owns the process's
stdio. Multiplexing connections through it would mean forging file descriptors per
connection, which is more invasive than driving the documented low-level `Server.run`
contract.

## Consequences

### Positive

- Any number of client sessions attach to the same vault at once.
- The MCP wire format is unchanged; a client's configuration names only `engram serve`.
- An idle daemon exits after `daemon.idle_shutdown_seconds` (default 30) with no attached
  sessions, so an unused vault does not keep a Python process alive.
- `engram daemon start | stop | status | logs` give direct control and introspection.
- Dedicated `engram doctor` checks report daemon health.

### Negative

- The first session after a cold start pays about one to two seconds, mostly the embedding
  model load. Later sessions attach immediately.
- One more process per active vault in the user's process tree.
- `--no-daemon` and daemon mode exclude each other through the `VaultLock`: stop the daemon
  before running `--no-daemon` against the same vault.
- The dispatch shim touches an underscore-prefixed fastmcp attribute. A fastmcp release may
  move it; the contract test catches that, and the shim is the one place to fix.

### Neutral

- Per-vault daemon state lives at `<vault>/.indexes/engram.{sock,spawn.lock,state.json,log}`,
  beside the existing `engram.lock`.

## See also

- `docs/DAEMON_MODE.md` - operator guide.
- `docs/ARCHITECTURE.md` - where the daemon sits among the other components.
