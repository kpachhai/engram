# engram Daemon Mode

Daemon mode lets **any number of concurrent MCP client sessions** attach to
the same engram vault at once. It is the default: an MCP config that
runs ``engram serve`` gets it with no extra setup.

This guide is for engram operators: what daemon mode does, how to
inspect it and how to control it.

---

## Quick start

**No daemon-specific MCP config is required.** ``engram serve``, the
command your MCP config points at, runs in proxy mode by default: it
auto-spawns a per-vault daemon on first invocation and attaches as one
of many concurrent clients.

The first session after a cold start has a small (~1-2s) spawn
latency dominated by FastEmbed's model load inside the daemon
process. Subsequent concurrent sessions attach in tens of
milliseconds because the daemon is already warm.

```text
Session 1 (cold): Claude Code -> engram serve (proxy) -> spawn daemon (~1s)
                                                        |
Session 2 (warm): Claude Code -> engram serve (proxy) - + (instant attach)
                                                        |
Session 3 (warm): Claude Code -> engram serve (proxy) -+
```

---

## Checking a new setup

### 1. Point your MCP client at ``engram serve``

```json
{
  "mcpServers": {
    "engram": {
      "command": "/absolute/path/to/engram",
      "args": ["serve"]
    }
  }
}
```

Use the path `which engram` prints; [QUICKSTART.md](QUICKSTART.md) Step 5 has the Claude Code and Claude Desktop forms.

Open a client session and call an engram tool once; engram spawns a
daemon for your primary vault.

### 2. Confirm the daemon is running

```bash
engram daemon status
```

You should see something like:

```text
vault     : personal (~/.local/share/engram/personal)
daemon pid: 47832
started at: 2026-05-13T17:04:21+00:00
uptime    : 134s
socket    : ~/.local/share/engram/personal/.indexes/engram.sock
log file  : ~/.local/share/engram/personal/.indexes/engram.log
```

JSON form for scripting:

```bash
engram daemon status --json | jq .daemon.running
# -> true
```

### 3. Confirm several sessions share it

Open a second client session against the same vault and call an engram
tool there too. Back in the terminal:

```bash
engram daemon status --json | jq .socket.connected_proxies
```

Both sessions are attached to the one daemon process; no
``LockError``, no ``--force`` takeover.

### Stopping the daemon explicitly

When you close all client sessions, the daemon idles for 30 seconds
(default) then shuts itself down. To stop it immediately:

```bash
engram daemon stop
# -> daemon stopped (pid 47832)
```

### After upgrading engram

A running daemon keeps serving the code it loaded at spawn. After you
install a new engram, run ``engram daemon stop`` so the next session
spawns a daemon on the new code, then ``engram doctor`` (the
``daemon_version_matches_cli`` row checks it).

---

## When the daemon spawns and when it shuts down

The daemon is **demand-spawned**:

- The first ``engram serve`` invocation against a cold vault forks
  the daemon and proxies as one of its clients.
- Subsequent ``engram serve`` invocations against the same vault
  detect the live socket and attach as additional proxies.

The daemon shuts down when:

- The idle timer fires (``daemon.idle_shutdown_seconds`` in
  ``engram.config.yaml``, default 30s). The timer counts down only
  while zero proxies are connected.
- An operator runs ``engram daemon stop`` (SIGTERM + bounded wait;
  ``--force`` SIGKILLs after the timeout).
- The host shuts down.

Auto-wake: after an idle shutdown, the next ``engram serve``
invocation spawns a fresh daemon. The transition is invisible to
Claude Code; same first-session latency cost.

---

## ``engram daemon status``

Default human-readable output:

```text
vault     : personal (~/.local/share/engram/personal)
daemon pid: 47832
started at: 2026-05-12T14:20:04+00:00
uptime    : 5027s
socket    : ~/.local/share/engram/personal/.indexes/engram.sock
log file  : ~/.local/share/engram/personal/.indexes/engram.log
```

When the daemon is not running, the command exits 0 (not-running is
a normal state) and prints:

```text
vault     : personal (~/.local/share/engram/personal)
daemon    : not running
socket    : not present at <path>
state file: not present at <path>
hint      : run `engram serve` (auto-spawn) or `engram daemon start --vault personal`
```

JSON form for scripting:

```bash
engram daemon status --json
```

Returns the full payload - ``daemon.running`` is the key consumers
should branch on.

---

## ``engram daemon stop``

Graceful stop:

```bash
engram daemon stop
```

SIGTERMs the daemon, waits up to 60s for the coordinator to flush
its push queue + storage to close cleanly, then exits. If the
daemon does not exit within that budget, the command exits 1 and
suggests ``--force``.

If the daemon process is already dead when ``stop`` runs (e.g. after a
prior SIGKILL or a reboot left behind a stale state file), ``stop``
reports ``already stopped`` and unlinks the stale state file and socket
so the next ``start`` sees a clean slate.

Forced stop:

```bash
engram daemon stop --force
```

SIGKILLs after the timeout. Use this only when a graceful stop has
already failed; the daemon's drain contract (see ``docs/adr/008-daemon-mode.md``)
handles in-flight git pushes correctly under SIGTERM.

---

## ``engram daemon logs``

Tail the last 200 lines:

```bash
engram daemon logs
```

Tail with custom count:

```bash
engram daemon logs --tail 1000
```

Follow:

```bash
engram daemon logs --follow
```

The follower reopens the file on rotation (inode-change detection)
so you don't lose lines when the log rolls.

**PII note.** By default the daemon's per-request log line redacts
thought content - it emits ``request=capture_thought fingerprint=<hex>
bytes=<int> proxy_pid=<int>`` rather than the raw text. If you flip
``daemon.log_redact_thought_content=false`` to debug a content-
related issue, ``engram daemon logs`` prints a banner warning that
the log may contain PII and should be treated accordingly.

---

## Troubleshooting

### "stale socket" warning in ``engram doctor``

The daemon left a socket file behind without a listener (most often
after SIGKILL). Run ``engram daemon start`` - the daemon's spawn
dance unlinks any stale socket before binding fresh.

### "spawn timeout" error

The daemon's startup took longer than ``daemon.spawn_timeout_seconds``
(default 30s). The most common cause is a large WAL file at startup
that needs replay; engram already pads the effective timeout by
``daemon.wal_recovery_grace_seconds`` (default 60s) when
``engram.db-wal`` exceeds 10 MiB. If your environment needs more,
bump either knob in ``engram.config.yaml``.

### "the engram daemon closed N sessions in a row without answering"

The MCP client shows this as the error on ``initialize``. The daemon
is running and accepting connections, but fails every session before
it answers, so ``engram daemon status`` looks healthy. The proxy
retries three times and then gives up rather than loop. Read the
reason with ``engram daemon logs``: a traceback repeated once per
attempt is the failure. The case seen in practice was an install that
resolved an MCP library major version engram does not support -
reinstall, then ``engram daemon stop`` so the next session spawns a
daemon on the new code.

### "peer-cred reject" lines in the log

The daemon refused a UDS connection because the connecting process
had a different UID than the daemon. This should never happen on a
single-user machine; investigate any non-engram process touching
``<vault>/.indexes/engram.sock``.

### ``LockError`` when running ``engram serve --no-daemon``

A daemon is holding the vault lock. ``--no-daemon`` and daemon mode
are mutually exclusive. Either run ``engram daemon stop`` first, or
drop the ``--no-daemon`` flag and let the proxy attach normally.

### Daemon restarts every time a client session opens

The daemon calls ``os.setsid()`` immediately after fork, placing itself
in its own session and process group, so a SIGTERM a client sends to
the proxy's process group on session close does not reach it. If the
daemon nonetheless restarts with every session, check that it is its
own session leader:

```bash
ps -o pid,pgid,command | grep engram
```

The daemon's PID and PGID should be equal, and differ from the
proxy's. A daemon that shares the proxy's PGID is one started some other
way (for example by a wrapper that does not detach it).

### First tool call in a new session fails

Symptom: the first engram tool call in a new client session returns an
error, and later calls succeed. The daemon was not running and had to
spawn, and the spawn (about half a second, plus the model load)
overlapped the client's MCP initialization handshake. If this happens
with every session rather than after a cold start, check that the
daemon survives the previous session closing (see above).

### UDS path too long on macOS

macOS limits ``sun_path`` to 104 bytes including the trailing NUL.
If your vault directory lives under a deep path
(``/Users/.../some-very-long/path/...``), the resolver refuses with a
``DaemonError`` before it binds anything. Two fixes work: move the
vault to a shorter path and point engram at the new location, or run
``engram serve --no-daemon``, which serves the vault in one process and
binds no socket. A symlink does not work: engram resolves the vault path
before it places the socket, so a short link to a deep vault still binds
the socket under the deep path.

---

## ``DaemonConfig`` reference

Every knob lives under ``daemon:`` in the vault's
``engram.config.yaml``. The table below documents each default and what
the knob does, so operators can tune deliberately.

| Field | Default | Range | Meaning |
|---|---|---|---|
| ``auto_spawn`` | ``true`` | bool | If false, ``engram serve`` errors out when no daemon is running. Use when you run daemons via launchd / systemd-user units and want to refuse silent fallbacks. |
| ``idle_shutdown_seconds`` | ``30`` | ``>= 0`` | Seconds after the last proxy disconnects until the daemon auto-exits. ``0`` means never. |
| ``spawn_timeout_seconds`` | ``30`` | ``>= 1`` | How long the proxy waits for ``ready\n`` from a spawning daemon. |
| ``spawn_lock_timeout_seconds`` | ``10`` | ``>= 1`` | How long the proxy waits for the per-vault spawn flock when a concurrent spawner is mid-dance. |
| ``wal_recovery_grace_seconds`` | ``60`` | ``>= 0`` | Extra grace added to ``spawn_timeout_seconds`` when the daemon detects a large WAL at startup. |
| ``shutdown_drain_seconds`` | ``5`` | ``>= 1`` | Per-connection-task force-cancel budget during shutdown drain. |
| ``coordinator_flush_seconds`` | ``30`` | ``>= 1`` | ``coordinator.force_flush`` budget. Distinct from the outer ``engram daemon stop`` 60s wait so long git pushes get their own time. |
| ``connection_idle_timeout_seconds`` | ``86400`` | ``>= 0`` | Per-connection idle timeout (24h). ``0`` means never time out an idle proxy. |
| ``max_frame_bytes`` | ``16777216`` | ``>= 65536`` | Maximum single JSON-RPC frame size (16 MiB default). The proxy mirrors this limit. |
| ``log_max_size_mb`` | ``100`` | ``>= 1`` | Rotation threshold for ``engram.log``. ``0`` not permitted; set very large to effectively disable. |
| ``log_retention_days`` | ``7`` | ``>= 1`` | Days of rotated logs to retain. |
| ``log_level`` | ``"INFO"`` | str | Daemon log level. |
| ``log_redact_thought_content`` | ``true`` | bool | When true, per-request log lines emit fingerprint + byte count only - not raw content. When false, full content is logged and ``engram daemon logs`` prints a PII warning banner. |

---

## Doctor checks

``engram doctor`` carries these daemon-mode and config rows:

- ``daemon_running`` (INFO) - is the daemon up?
- ``daemon_socket_permissions`` (WARN on non-0o600 or foreign owner)
- ``daemon_socket_stale`` (WARN on orphaned socket file)
- ``daemon_log_rotation_healthy`` (WARN when log exceeds threshold
  AND has not rotated in over 24h)
- ``daemon_uptime_excessive`` (INFO after 7 days of uptime -
  suggesting a restart to pick up engram updates)
- ``daemon_socket_path_too_long`` (WARN when the resolved UDS path
  exceeds macOS's 104-byte ``sun_path`` limit)
- ``daemon_version_matches_cli`` (WARN when the running daemon was
  built from a different engram than the installed CLI). An upgrade
  replaces the wheel; the daemon keeps serving from the code it loaded
  at spawn, so every CLI command reports the new version while MCP
  traffic still runs the old one. A daemon whose state file records no
  version warns until it is restarted.
- ``daemon_config_drifted`` (WARN when the ``daemon:`` block in the
  vault config no longer matches the snapshot the running daemon
  recorded at startup). Editing the config file does not reconfigure a
  live daemon; ``engram daemon stop && engram daemon start`` does.
- ``user_config_vault_name_mismatch`` (WARN) - the ``name:`` field in
  ``~/.config/engram/config.yaml`` does not match the ``vault_name:``
  in the vault's own ``engram.config.yaml``. This mismatch causes
  ``VaultError: primary vault already mounted`` at daemon startup.
  Correct the ``name:`` in the user config to match the vault's own
  ``vault_name:``, then restart.

Every ``daemon_*`` row except ``daemon_socket_path_too_long`` needs a
resolved socket path to inspect anything, so when the path is over the
104-byte limit those rows render as ``[SKIP]`` with that error as their
detail, rather than disappearing from the report.

``daemon_version_matches_cli`` and ``daemon_config_drifted`` compare against
what the daemon recorded in ``engram.state.json``, and consult the socket only
when that file cannot answer. A missing or unreadable state file with a daemon
listening is a WARN: a process is serving and what it is serving from is
unknown, which is the question these rows exist to ask. A missing or unreadable
state file with nothing listening is a ``[SKIP]`` - no running daemon, nothing
to compare against. A *readable* state file is taken at its word, so a daemon
killed without cleanup leaves both rows describing the daemon that file
records until the file is removed; ``daemon_running`` is the row that answers
whether anything is actually up.

---

## What changes if you run ``engram serve --no-daemon``

``--no-daemon`` serves the vault from the one ``engram serve`` process,
with no daemon and no socket. Use cases:

- One-shot CLI scripts that invoke engram in-process.
- Embedded contexts where the daemon dance is unwanted overhead.
- Debugging the storage layer without proxy indirection.
- Integration tests that prefer the single-process model.

Mutual exclusion: ``--no-daemon`` acquires ``VaultLock`` directly. If
a daemon is running for that vault, ``--no-daemon`` exits with a
``LockError``; stop the daemon first.

---

## See also

- **Design rationale**: ``docs/adr/008-daemon-mode.md`` (per-vault
  topology, auto-spawn, UDS, FastMCP dispatch trade-offs).
- **Where the daemon sits**: ``docs/ARCHITECTURE.md``.
