#!/usr/bin/env bash
# Re-vendor the gate scripts from a source checkout and re-pin vendor.lock.
#
# Contributors do not need to run this. The vendored copies are committed, and
# verify-gates.sh checks them by hash on every clone. This script
# exists so that taking an upstream change is a command anyone can run against
# their own copy of the source tree, instead of a path that resolves on one
# machine only.
#
# Usage:
#   ./.githooks/revendor.sh --source <dir>
#   ./.githooks/revendor.sh --source <dir> --manifest <file>
#   ENGRAM_GATE_SOURCE_DIR=<dir> ./.githooks/revendor.sh
#
# A source file may use its chezmoi name, executable_<name>; the plain name wins.
# <dir> is a directory holding the upstream gate scripts (see
# .githooks/README.md for what upstream is and how to propose a change to it).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd -P)"
DEST="$ROOT/.githooks"

# The vendored set. verify-gates.sh reads the same list out of vendor.lock, so
# adding a file here and re-running is what puts it under the hash check.
VENDORED="pii-scan.sh pii-patterns.conf planning-vocab-scan.sh planning-vocab-patterns.conf planning-vocab-ratchet.sh project-contracts-check.sh"

die() { echo "revendor: $*" >&2; exit 2; }

SOURCE="${ENGRAM_GATE_SOURCE_DIR:-}"
MANIFEST=""
MANIFEST_GIVEN=0
while [ $# -gt 0 ]; do
  case "$1" in
    --source) shift; [ $# -gt 0 ] || die "--source needs a directory"; SOURCE="$1" ;;
    --source=*) SOURCE="${1#--source=}" ;;
    --manifest) shift; [ $# -gt 0 ] || die "--manifest needs a file"; MANIFEST="$1"; MANIFEST_GIVEN=1 ;;
    --manifest=*) MANIFEST="${1#--manifest=}"; MANIFEST_GIVEN=1 ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) die "unrecognised option: $1 (expected --source <dir> or --manifest <file>)" ;;
  esac
  shift
done

# An empty manifest value is a malformed flag, never "no manifest": treating it
# as absent would skip the check the caller asked for.
if [ "$MANIFEST_GIVEN" = 1 ] && [ -z "$MANIFEST" ]; then die "--manifest needs a file"; fi

[ -n "$SOURCE" ] || die "no source directory. Pass --source <dir> or set ENGRAM_GATE_SOURCE_DIR."
[ -d "$SOURCE" ] || die "source directory does not exist: $SOURCE"

# The source path for a vendored name: the plain name when it is a regular
# file, else its chezmoi source name (executable_<name>). Prints nothing when
# neither exists.
source_of() {
  if [ -f "$SOURCE/$1" ]; then echo "$SOURCE/$1"
  elif [ -f "$SOURCE/executable_$1" ]; then echo "$SOURCE/executable_$1"
  fi
}

# Check the whole set before copying any of it. A half-applied re-vendor leaves
# the tree in a state where the hash check fails and it is not obvious why.
missing=""
for name in $VENDORED; do
  [ -n "$(source_of "$name")" ] || missing="$missing $name"
done
if [ -n "$missing" ]; then
  die "source is missing:$missing (is $SOURCE the gate-script directory?)"
fi

sha256_of() {
  if command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | cut -d' ' -f1
  else sha256sum "$1" | cut -d' ' -f1; fi
}

# With --manifest, each vendored name the manifest lists must hash to the
# sha256 on its line. A non-comment line is "<sha256>  <name>"; the name is
# compared by its last path part with any executable_ prefix dropped, so a
# chezmoi path names the same file. A vendored name the manifest does not list
# is still copied, and said so on stderr; a manifest that lists none of them
# pins nothing and is refused. So is one with a line that does not start with a
# sha256: skipping it would leave the file it names unchecked. Checked before
# any copy.
if [ "$MANIFEST_GIVEN" = 1 ]; then
  [ -f "$MANIFEST" ] || die "manifest does not exist: $MANIFEST"
  [ -r "$MANIFEST" ] || die "manifest cannot be read: $MANIFEST"
  pins=""
  line_number=0
  while read -r want listed _rest; do
    line_number=$((line_number + 1))
    case "$want" in ''|'#'*) continue ;; esac
    bad_line="manifest line $line_number does not start with a sha256 (64 lowercase hex characters): $MANIFEST"
    [ "${#want}" -eq 64 ] || die "$bad_line"
    case "$want" in *[!0123456789abcdef]*) die "$bad_line" ;; esac
    listed="${listed##*/}"
    pins="$pins ${listed#executable_}=$want"
  done < <(cat "$MANIFEST"; echo)
  [ -n "$pins" ] || die "manifest lists no hashes: $MANIFEST"
  pinned=0
  for name in $VENDORED; do
    case " $pins " in *" $name="*) pinned=$((pinned + 1)) ;; esac
  done
  [ "$pinned" -gt 0 ] || die "manifest pins none of the vendored files: $MANIFEST"
  mismatched=0
  for name in $VENDORED; do
    case " $pins " in
      *" $name="*) ;;
      *) echo "revendor: not pinned by the manifest: $name" >&2; continue ;;
    esac
    digest="$(sha256_of "$(source_of "$name")")"
    if [ -n "$digest" ]; then
      case " $pins " in *" $name=$digest "*) continue ;; esac
    fi
    echo "revendor: not in manifest: $name (its sha256 differs from the manifest's line for it)" >&2
    mismatched=1
  done
  [ "$mismatched" = 0 ] || exit 2
fi

for name in $VENDORED; do
  cp "$(source_of "$name")" "$DEST/$name" || die "copy failed: $name"
done
chmod +x "$DEST"/*.sh

lock="$DEST/vendor.lock"
{
  echo "# sha256  path  (hash is the identity; path is metadata)"
  echo "# Each line carries pii-allow: the 40-hex GPG-fingerprint pattern also"
  echo "# matches the first 40 chars of any sha256."
  for name in $VENDORED; do
    echo "$(sha256_of "$DEST/$name")  .githooks/$name  # pii-allow: sha256"
  done
} > "$lock.tmp" || die "could not write $lock.tmp"
mv "$lock.tmp" "$lock"

echo "revendor: re-vendored from $SOURCE; vendor.lock re-pinned"
exec "$DEST/verify-gates.sh"
