#!/usr/bin/env bash
# The release gate, run on the machine that publishes.
#
# This repository's GitHub Actions jobs do not run, so nothing else runs
# .github/workflows/ci.yml for us. This script runs the same checks locally,
# in the same order, and exits non-zero on the first one that fails.
#
#   scripts/release-check.sh                  # every check, then build + smoke
#   scripts/release-check.sh --smoke DIST...  # only the installed-artifact smoke
#
# PYTHONS selects the interpreters (default "3.11 3.12 3.13", the supported
# range). The first one runs the full suite with coverage, including the one
# integration test that downloads the embedding model; the rest skip it.
#
# The smoke installs the built wheel fresh. The test suite installs from
# uv.lock, so it never sees what a fresh install resolves: an uncapped range
# can let a fresh install pull a library major the daemon cannot speak while
# every locked test passes.
set -euo pipefail

cd "$(dirname "$0")/.."

PYTHONS="${PYTHONS:-3.11 3.12 3.13}"

step() {
  printf '\n==> %s\n' "$*"
}

die() {
  printf 'release-check: %s\n' "$*" >&2
  exit 1
}

run_static_checks() {
  local py
  for py in $PYTHONS; do
    step "lint + strict types (Python $py)"
    uv sync --all-extras --dev --locked --python "$py"
    uv run --python "$py" ruff format --check .
    uv run --python "$py" ruff check .
    uv run --python "$py" mypy
  done
}

run_repo_gates() {
  local out total baselined
  step "vendored-gate integrity"
  ./.githooks/verify-gates.sh

  # The ratchet reports "0 total" both for a clean tree and for a scan that
  # never ran, so a baseline with entries beside a zero count is a failure.
  step "planning-vocabulary ratchet"
  out="$(./.githooks/planning-vocab-ratchet.sh --check . 2>&1)" || {
    printf '%s\n' "$out"
    die "the planning-vocabulary ratchet found new findings"
  }
  printf '%s\n' "$out"
  total="$(printf '%s' "$out" | sed -n 's/.*(\([0-9][0-9]*\) total.*/\1/p')"
  case "$total" in
    '' | *[!0-9]*) die "could not read a finding count from the ratchet output" ;;
  esac
  baselined="$(grep -cv '^#' .planning-vocab-baseline 2>/dev/null)" || baselined=0
  if [ "$baselined" -gt 0 ] && [ "$total" -eq 0 ]; then
    die "the baseline pins $baselined entries but the scan found none, so the scan did not run"
  fi
}

run_tests() {
  local py first=1
  for py in $PYTHONS; do
    if [ "$first" -eq 1 ]; then
      step "full test suite with coverage (Python $py)"
      uv sync --all-extras --dev --locked --python "$py"
      uv run --python "$py" pytest --cov=src -q
      first=0
    else
      step "test suite (Python $py)"
      uv sync --all-extras --dev --locked --python "$py"
      uv run --python "$py" pytest -m "not integration" -q
    fi
  done
}

run_build() {
  step "build wheel + sdist"
  rm -rf dist
  uv build
  ls dist/engram_mcp_server-*.whl dist/engram_mcp_server-*.tar.gz >/dev/null
  uv run --with twine python -m twine check dist/*
}

# One fresh environment per artifact and interpreter, resolved from the
# published dependency ranges rather than from uv.lock.
smoke_one() {
  local artifact="$1" py="$2" work rc
  # A short path: the daemon's socket path must stay under 104 bytes.
  work="$(mktemp -d /tmp/engram-smoke.XXXXXX)"
  step "smoke $(basename "$artifact") (Python $py)"
  (
    set -euo pipefail
    # Stop the daemon before deleting its vault, or a failed run leaves it
    # behind; it calls setsid(), so it outlives this shell.
    trap 'engram daemon stop --config "$work/vault/engram.config.yaml" >/dev/null 2>&1 || true; rm -rf "$work"' EXIT
    uv venv --quiet --python "$py" "$work/venv"
    uv pip install --quiet --python "$work/venv/bin/python" "$artifact"
    export PATH="$work/venv/bin:$PATH"

    engram --version
    test "$(engram --version)" = "$(python -m engram --version)"
    engram daemon --help >/dev/null
    engram init --no-user-config "$work/vault" >/dev/null

    # Real MCP sessions, one per protocol version a client may offer. The
    # embedder is lazy, so this needs no model. 2025-06-18 is a fixed older
    # revision; the second is the newest the installed MCP library speaks; the
    # third is one no library speaks yet, standing in for a client newer than
    # the server, which must get a version back that the server supports
    # rather than an error.
    python - "$work/vault/engram.config.yaml" <<'EOF'
import json, queue, subprocess, sys, threading, time
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from mcp.types import LATEST_PROTOCOL_VERSION

def session(config, offered, accepted):
    proc = subprocess.Popen(["engram", "serve", "--config", config],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    lines = queue.Queue()
    threading.Thread(target=lambda: [lines.put(line) for line in proc.stdout], daemon=True).start()
    def request(method, request_id=None, params=None, timeout=60.0):
        message = {"jsonrpc": "2.0", "method": method}
        if request_id is not None:
            message["id"] = request_id
        if params is not None:
            message["params"] = params
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while request_id is not None:
            try:
                reply = json.loads(lines.get(timeout=max(0.0, deadline - time.monotonic())))
            except queue.Empty:
                sys.exit(f"[{offered}] no answer to {method} within {timeout:.0f}s")
            if reply.get("id") == request_id:
                return reply
    try:
        init = request("initialize", 1, {"protocolVersion": offered, "capabilities": {},
                                         "clientInfo": {"name": "release-check", "version": "0"}})
        if "result" not in init:
            sys.exit(f"[{offered}] initialize failed: {init}")
        answered = init["result"].get("protocolVersion")
        if answered not in accepted:
            sys.exit(f"[{offered}] server answered protocolVersion {answered!r}, want one of {sorted(accepted)}")
        request("notifications/initialized")
        names = {tool["name"] for tool in request("tools/list", 2)["result"]["tools"]}
        if "capture_thought" not in names:
            sys.exit(f"[{offered}] tools/list lacks capture_thought: {sorted(names)}")
        print(f"MCP session OK: offered {offered}, got {answered}, {len(names)} tools")
        proc.stdin.close()
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()

config = sys.argv[1]
session(config, "2025-06-18", {"2025-06-18"})
session(config, LATEST_PROTOCOL_VERSION, {LATEST_PROTOCOL_VERSION})
session(config, "2999-01-01", set(SUPPORTED_PROTOCOL_VERSIONS))
EOF

    # A hook that exits 2 blocks the session event it hooks, so a bad command
    # line in claude-hook format must exit 0. typer 0.26+ vendors its own
    # Click, and under it this exits 2; the cap in pyproject.toml holds it.
    rc=0
    engram brief --format claude-hook --no-such-option </dev/null >/dev/null 2>&1 || rc=$?
    [ "$rc" -eq 0 ] || { echo "hook usage error exited $rc, want 0" >&2; exit 1; }
    echo "hook contract OK"
  )
}

run_smoke() {
  local artifact py
  [ "$#" -gt 0 ] || die "--smoke needs at least one wheel or sdist"
  for artifact in "$@"; do
    [ -f "$artifact" ] || die "no such artifact: $artifact"
    for py in $PYTHONS; do
      smoke_one "$artifact" "$py"
    done
  done
}

main() {
  if [ "${1:-}" = "--smoke" ]; then
    shift
    run_smoke "$@"
  else
    [ "$#" -eq 0 ] || die "unknown arguments: $*"
    run_static_checks
    run_repo_gates
    run_tests
    run_build
    run_smoke dist/engram_mcp_server-*.whl dist/engram_mcp_server-*.tar.gz
  fi
  step "release-check passed"
}

main "$@"
