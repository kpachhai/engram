# shellcheck shell=bash
# Shared by the plugin's scripts. The plugin is a thin wrapper: every script finds the
# engram command and hands it the work, and says so plainly when it cannot be found.
#
# Settings, read from the environment (set them under "env" in Claude Code's settings):
#   ENGRAM_BIN     the engram command to run; default: the first engram on PATH
#   ENGRAM_VAULT   a vault from the per-user vaults: list, passed as --vault
#   ENGRAM_CONFIG  a vault's engram.config.yaml, passed as --config
# They are read here only; the engram command itself does not read them.
#
# Written for bash 3.2, which macOS ships: an empty array is expanded with ${a[@]+...}.

ENGRAM_PLUGIN_INSTALL_HINT="install it with: uv tool install engram-mcp-server (or pipx), or set ENGRAM_BIN to its path"

# Print the engram command to run, or one line on stderr and return 1.
engram_find() {
  local bin="${ENGRAM_BIN:-}"
  if [[ -n "$bin" ]]; then
    if [[ -f "$bin" && -x "$bin" ]]; then
      printf '%s\n' "$bin"
      return 0
    fi
    printf 'engram plugin: ENGRAM_BIN=%s is not an executable file\n' "$bin" >&2
    return 1
  fi
  if bin="$(command -v engram)"; then
    printf '%s\n' "$bin"
    return 0
  fi
  printf 'engram plugin: the engram command is not on PATH; %s\n' "$ENGRAM_PLUGIN_INSTALL_HINT" >&2
  return 1
}

# Fill the array ENGRAM_TARGET with the --vault and --config options the settings ask for.
engram_target() {
  ENGRAM_TARGET=()
  if [[ -n "${ENGRAM_VAULT:-}" ]]; then
    ENGRAM_TARGET+=(--vault "$ENGRAM_VAULT")
  fi
  if [[ -n "${ENGRAM_CONFIG:-}" ]]; then
    ENGRAM_TARGET+=(--config "$ENGRAM_CONFIG")
  fi
}

# $1 as the inside of a JSON string: control characters dropped, \ and " escaped.
engram_json_text() {
  printf '%s' "$1" | tr -d '\000-\037' | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}
