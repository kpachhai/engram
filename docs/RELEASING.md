# Releasing engram

**Audience:** the maintainer cutting a new release. Users install a release straight from
this repository, pinned to its tag; engram is not published to a package index.

> **Never create or push a release tag without an instruction that names the version.** A
> pushed tag is what every install resolves, so it is the release. Never move or re-push a
> tag that has been pushed: an install pinned to it would silently change. A bad release is
> replaced by the next version, never rewritten.

## How users install a release

```bash
uv tool install "git+https://github.com/kpachhai/engram@v<version>"           # pii-allow:repo-url
uv tool install --force "git+https://github.com/kpachhai/engram@v<version>"   # upgrade an existing install  # pii-allow:repo-url
```

The distribution is named `engram-mcp-server`, so a requirement that pins it, and any extras,
go on that name:

```text
engram-mcp-server @ git+https://github.com/kpachhai/engram@v<version>          # pii-allow:repo-url
engram-mcp-server[ingest] @ git+https://github.com/kpachhai/engram@v<version>  # pii-allow:repo-url
```

The repository is public, so the install needs no GitHub credentials; `git+ssh://git@github.com/...`
works the same for anyone who prefers SSH.

## Versioning policy

`engram-mcp-server` follows [Semantic Versioning](https://semver.org/):

- **MAJOR** (v2.0.0): breaking changes to the MCP wire format, the default tool set or the storage schema. Per the API stability commitment in [ADR 002](adr/002-mcp-tool-surface.md), the surface is stable within a major version; only non-breaking additions ship as MINOR / PATCH.
- **MINOR** (X.Y.0 -> X.(Y+1).0): new MCP tools, new CLI subcommands, new doctor codes, new optional fields, new opt-in features. Backwards compatible.
- **PATCH** (X.Y.Z -> X.Y.(Z+1)): bug fixes, documentation improvements, security fixes that don't change behaviour, dependency bumps.

## Prerequisites

- `uv` installed locally.
- A clean working tree on `main` with all desired changes committed and signed.
- `scripts/release-check.sh` passing on the commit you are about to tag. It runs every check
  `.github/workflows/ci.yml` runs, locally, and it is the release gate whether or not CI ran
  on that commit.

## Release checklist

### 1. Decide the version bump

Look at the changes since the last release:

- Did the MCP wire format change in a backwards-incompatible way? → MAJOR.
- Did you add a new tool / CLI subcommand / doctor code / optional field? → MINOR.
- Bug fixes / docs only? → PATCH.

### 2. Update version + CHANGELOG

Set the release version once. Later steps reuse `${NEW}`, so keep this
shell open for the rest of the checklist.

```bash
cd "$(git rev-parse --show-toplevel)"

NEW=                                                         # set: the version you are releasing
OLD="$(grep '^version = ' pyproject.toml | cut -d'"' -f2)"   # the version currently on disk

# Bump pyproject.toml AND src/engram/__init__.py together. `sed -i` takes its
# argument differently on macOS (BSD) and GNU sed, so write to a temp file and
# move it back, which both accept. The guard refuses an empty NEW, which would
# otherwise write `version = ""`.
if [ -n "$NEW" ] && [ "$NEW" != "$OLD" ]; then
  sed "s/^version = \"${OLD}\"\$/version = \"${NEW}\"/" pyproject.toml > pyproject.toml.tmp \
    && mv pyproject.toml.tmp pyproject.toml
  sed "s/^__version__ = \"${OLD}\"\$/__version__ = \"${NEW}\"/" src/engram/__init__.py \
    > src/engram/__init__.py.tmp && mv src/engram/__init__.py.tmp src/engram/__init__.py
else
  echo "set NEW to the release version, different from ${OLD}" >&2
fi

# Relock so uv.lock matches the new project version:
uv sync

# In CHANGELOG.md, rename the [Unreleased] section header to:
#   ## [<NEW>] - <YYYY-MM-DD>
# And add a fresh [Unreleased] section above it.
# At the bottom of CHANGELOG.md, point the [Unreleased] link at
#   compare/v<NEW>...main
# and add a [<NEW>] link comparing the previous tag with v<NEW>.
```

Verify both version files agree:

```bash
grep '^version' pyproject.toml             # confirms new version
grep '^__version__' src/engram/__init__.py # confirms the same version
head -20 CHANGELOG.md                      # confirms new section header
uv sync --all-extras --dev                 # reinstall so dist metadata carries the new version
uv run pytest tests/test_smoke.py -q       # confirms pyproject and __init__ agree
```

`test_package_metadata_matches_dunder_version` is the check that the two
version files agree; it compares the installed distribution metadata against
`engram.__version__`, so a bump that lands in one file and not the other goes
red there. The smoke in `scripts/release-check.sh` separately confirms that
`engram --version` and `python -m engram --version` report the same string,
but both of those read `engram.__version__`, so that smoke cannot see a skew
against `pyproject.toml`.

The Claude Code plugin carries the same version: set `"version"` in
`integrations/claude-code/.claude-plugin/plugin.json` to `${NEW}` as well, or
`test_the_plugin_version_is_the_package_version` fails.

Update the tag in the install commands too: `README.md`, `docs/QUICKSTART.md` and
`docs/INGEST.md` pin the current release, so `git grep -n "@v${OLD}"` must come back empty
before you tag.

### 3. Run the full validation gate

Releases ship green or they don't ship.

```bash
scripts/release-check.sh
```

It runs, in order and stopping at the first failure: ruff format and lint plus
strict mypy on Python 3.11, 3.12 and 3.13; the vendored-gate integrity check
and the planning-vocabulary ratchet; the full suite with coverage on the first
interpreter (including the model-download test) and the rest of the suite on
the other two; `uv build` with `twine check`; and a smoke of the wheel and the
sdist on each interpreter in a fresh environment. Set `PYTHONS` to narrow the
interpreters while iterating, never for the release run. Expect it to take tens
of minutes, most of it the three test runs.

If any step fails, fix it before continuing. The coverage floor is
`fail_under` in `pyproject.toml` under `[tool.coverage.report]`; do not repeat it as
`--cov-fail-under` on the command line, because the flag wins and the config value
then stops meaning anything.

The wheel and sdist smoke in that script installs each artifact into a fresh environment, so
dependencies resolve from the declared ranges, not from `uv.lock`, exactly as a
`uv tool install` from the tag does. It then opens one real MCP session (`initialize` and
`tools/list`). To repeat it on a rebuilt `dist/` alone:

```bash
scripts/release-check.sh --smoke dist/engram_mcp_server-"${NEW}"*
```

### 4. Commit, then tag the release

Commit the version bump and CHANGELOG, push `main`, then tag that commit:

```bash
cd "$(git rev-parse --show-toplevel)"
git tag -s "v${NEW}" -m "Release v${NEW}"
git push origin "v${NEW}"
```

The `-s` flag GPG-signs the tag (per the maintainer's git commit policy). Push the tag on its
own so it lands as a distinct event.

### 5. Smoke the tag

```bash
uv tool install --force "git+https://github.com/kpachhai/engram@v${NEW}"  # pii-allow:repo-url
engram --version          # expect ${NEW}
engram doctor --help
engram daemon stop        # a running daemon keeps the old code until restarted
```

### 6. Create a GitHub release (optional)

On GitHub: Releases → Draft new release → pick the tag → paste the CHANGELOG section as the
notes. Attaching the wheel and sdist from `dist/` is optional; installs do not use them.

## Replacing a bad release

Do not delete or move its tag. Fix forward: release the next PATCH version, then say in the
bad version's CHANGELOG section which version replaces it, so an install pinned to the old tag
has somewhere to go.

## Hash manifest refresh

If the release bumps the FastEmbed model (e.g. `BAAI/bge-small-en-v1.5` → a successor), refresh the SHA-256 manifest BEFORE tagging:

```bash
engram doctor --download-model --print-hashes > /tmp/new-hashes.txt
# Inspect /tmp/new-hashes.txt; paste into src/engram/embedding/model_hashes.py.
# Commit + push the manifest update before tagging the release.
```

Shipping with stale hashes either fails on legitimate upgrades or (worse) silently disables verification.

## Pre-release checklist condensed

- [ ] `scripts/release-check.sh` passes on the commit being released
- [ ] `pyproject.toml`, `src/engram/__init__.py` and the plugin's `plugin.json` all bumped to the same version
- [ ] `CHANGELOG.md` `[Unreleased]` → `[<version>] - <date>` rename
- [ ] `CHANGELOG.md` link references at the bottom: `[Unreleased]` compares from the new tag, and the new version has its own link
- [ ] install commands in the docs name the new tag
- [ ] `git tag -s v<version>` + `git push origin v<version>`, on an instruction naming the version
- [ ] `uv tool install --force` from the tag reports the new version

## See also

- `docs/QUICKSTART.md` - what users see when they install your release.
- `CHANGELOG.md` - release-note source of truth.
- `pyproject.toml` - version + entry-points + dependencies.
- `scripts/release-check.sh` - the release gate, run locally.
- `.github/workflows/ci.yml` - the same checks as a CI matrix, run on every push to `main`.
