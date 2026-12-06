# Publishing engram-mcp-server to PyPI

**Audience:** the maintainer publishing a new release of `engram-mcp-server`. Skip this if you're a user - `pip install engram-mcp-server` is all you need.

> **Never run `uv publish` without an instruction that names the version.** That includes
> `uv publish --index testpypi`, which is also a real upload. An upload consumes its version
> number for good: PyPI never accepts a file name it has seen before, and a yank does not free
> the number. Everything up to step 6 is safe to rehearse; steps 6 and 7 are not.

## Versioning policy

`engram-mcp-server` follows [Semantic Versioning](https://semver.org/):

- **MAJOR** (v2.0.0): breaking changes to the MCP wire format or storage schema. Per the API stability commitment in [ADR 002](adr/002-mcp-tool-surface.md), the v1.x line is stable for the lifetime of v1; only non-breaking additions ship as MINOR / PATCH.
- **MINOR** (X.Y.0 -> X.(Y+1).0): new MCP tools, new CLI subcommands, new doctor codes, new optional fields, new opt-in features. Backwards compatible.
- **PATCH** (X.Y.Z -> X.Y.(Z+1)): bug fixes, documentation improvements, security fixes that don't change behaviour, dependency bumps.

While the major version is 0, a MINOR release may still carry a breaking change; call it out at the top of its CHANGELOG section. The cut to 1.0 comes once sustained real use (one user, several machines, a team vault) shows no breaking change is needed.

## Prerequisites

You need:

- A PyPI account with publish access to the `engram-mcp-server` project ([pypi.org/project/engram-mcp-server/](https://pypi.org/project/engram-mcp-server/)).
- A TestPyPI account with publish access to the same project name on [test.pypi.org](https://test.pypi.org/) (for dry-run publishes).
- API tokens for both. **`uv publish` does not read `~/.pypirc`** - that is
  twine's config format. Pass the token to uv per-invocation instead:

  ```bash
  # TestPyPI (step 6) - token from test.pypi.org:
  UV_PUBLISH_TOKEN=pypi-<your-testpypi-token> uv publish --index testpypi

  # Real PyPI (step 7) - token from pypi.org:
  UV_PUBLISH_TOKEN=pypi-<your-token> uv publish
  ```

  The two indexes take *different* tokens; a PyPI token is rejected by
  TestPyPI and vice versa. The `testpypi` upload target is declared as
  `[[tool.uv.index]]` in `pyproject.toml` so `--index testpypi` resolves;
  real PyPI needs no declaration because it is uv's default publish URL.

  Only keep a `~/.pypirc` if you also publish with twine (the commented-out
  fallbacks in steps 6-7). It has no effect on the `uv publish` path.

- `uv` installed locally (`uv build` is the canonical build command).
- A clean working tree on `main` with all desired changes committed + signed.
- `scripts/release-check.sh` passing on the commit you're about to release.
  It runs every check `.github/workflows/ci.yml` runs, locally, and it is the
  release gate whether or not CI ran on that commit.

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

### 4. Build the wheel

```bash
uv build
ls -la dist/                            # expect engram_mcp_server-${NEW}-py3-none-any.whl + .tar.gz
```

The build artifacts go in `dist/`. Inspect the wheel to make sure nothing surprising shipped:

```bash
unzip -l "dist/engram_mcp_server-${NEW}-py3-none-any.whl" | head -30
```

Expected: `src/engram/**/*.py` only. No tests, no docs, no `.indexes/`, no random caches. If anything unexpected is in the wheel, audit `pyproject.toml` `[tool.hatch.build.targets.wheel]` (or whatever build backend is configured) and re-build.

### 5. Smoke-test the wheel in a clean venv

This catches packaging bugs that don't surface in the dev workflow.
`scripts/release-check.sh` already ran this smoke on the artifacts it built;
to repeat it on a rebuilt `dist/` alone:

```bash
scripts/release-check.sh --smoke dist/engram_mcp_server-"${NEW}"*
```

That smoke installs each artifact into a fresh environment, so dependencies
resolve from the published ranges, not from `uv.lock`, then opens one real MCP
session (`initialize` and `tools/list`) and checks that a claude-hook usage
error exits 0. The locked test suite cannot catch a dependency range that lets
in a new major version of a library engram relies on; this smoke can. The
manual steps below
cover what it does not, `engram doctor` on a new vault:

```bash
python -m venv /tmp/engram-publish-smoke
/tmp/engram-publish-smoke/bin/pip install "dist/engram_mcp_server-${NEW}-py3-none-any.whl"
/tmp/engram-publish-smoke/bin/engram --version       # confirms install
/tmp/engram-publish-smoke/bin/python -m engram --version  # confirms `python -m engram` works (daemon spawn dance relies on this)
/tmp/engram-publish-smoke/bin/engram doctor --help   # confirms CLI wires up
/tmp/engram-publish-smoke/bin/engram daemon --help   # confirms daemon subcommand group wires up
mkdir -p /tmp/engram-test-vault
/tmp/engram-publish-smoke/bin/engram init /tmp/engram-test-vault
/tmp/engram-publish-smoke/bin/engram doctor --config /tmp/engram-test-vault/engram.config.yaml
rm -rf /tmp/engram-publish-smoke /tmp/engram-test-vault
```

If any step fails, do NOT publish. Fix the issue, re-build, re-test.

### 6. Publish to TestPyPI first

Rehearse the upload first. `--dry-run` walks the whole publish path -
resolving the index, finding `dist/*`, contacting the endpoint - without
uploading anything:

```bash
uv publish --index testpypi --dry-run
```

Then publish for real:

```bash
UV_PUBLISH_TOKEN=pypi-<your-testpypi-token> uv publish --index testpypi
# Or with twine if you prefer (twine reads ~/.pypirc; uv does not):
# python -m twine upload --repository testpypi "dist/engram_mcp_server-${NEW}"*
```

Wait ~30 seconds for TestPyPI to index the release. Then test it:

```bash
python -m venv /tmp/engram-testpypi-smoke
/tmp/engram-testpypi-smoke/bin/pip install \
  --index-url https://test.pypi.org/simple/ \
  --extra-index-url https://pypi.org/simple/ \
  "engram-mcp-server==${NEW}"
/tmp/engram-testpypi-smoke/bin/engram --version
/tmp/engram-testpypi-smoke/bin/engram doctor --help
rm -rf /tmp/engram-testpypi-smoke
```

The `--extra-index-url https://pypi.org/simple/` is required because TestPyPI doesn't host all transitive dependencies; pip needs to fall through to real PyPI for `fastembed`, `fastmcp`, etc.

If the TestPyPI install succeeds and the binary works, proceed to step 7.

### 7. Publish to real PyPI

```bash
UV_PUBLISH_TOKEN=pypi-<your-token> uv publish
# Or:
# python -m twine upload "dist/engram_mcp_server-${NEW}"*
```

Wait ~30 seconds. Verify the release page lands:

```bash
curl -s https://pypi.org/pypi/engram-mcp-server/json | python -c "import json, sys; d=json.load(sys.stdin); print(d['info']['version'])"
# Expected: the value of ${NEW}
```

### 8. Tag the release in git

```bash
cd "$(git rev-parse --show-toplevel)"
git tag -s "v${NEW}" -m "Release v${NEW}"
git push origin "v${NEW}"
```

The `-s` flag GPG-signs the tag (per the maintainer's git commit policy). Push the tag separately from `git push` so it lands as a distinct event in CI / GitHub.

### 9. Create a GitHub release

```bash
gh release create "v${NEW}" \
  --title "v${NEW}" \
  --notes-from-tag \
  "dist/engram_mcp_server-${NEW}-py3-none-any.whl" \
  "dist/engram_mcp_server-${NEW}.tar.gz"
```

Or use the GitHub web UI: Releases → Draft new release → pick the tag → paste the relevant CHANGELOG section as the release notes → attach the wheel + sdist as binary attachments.

### 10. Post-publish smoke

Wait 5 minutes (PyPI CDN propagation). Then run the canonical install flow on a clean machine (or fresh container):

```bash
docker run --rm -it python:3.11-slim bash
# Inside the container:
pip install engram-mcp-server
engram --version
engram doctor --help
```

If the canonical flow works, the release is live and the announcement can go out.

## Yanking a bad release

Neither `uv publish` nor twine can yank. A yank is done on the PyPI website:

1. Sign in at [pypi.org](https://pypi.org/) with an account that owns
   `engram-mcp-server`.
2. Open **Your projects -> engram-mcp-server -> Manage -> Releases**, and on
   the bad release choose **Options -> Yank**.
3. Type the version to confirm, and give a reason that names the fix, for
   example `Broken on a fresh install (the daemon drops every MCP session); use
   <fixed version> or later`. pip prints this reason to anyone who still installs it.

Publish the fixed release first and smoke it (steps 1-10), then yank, so
there is never a moment when the only installable release is the yanked
one.

What a yank does: pip and uv skip the yanked version when choosing one, but
still install it when it is the only match, as with an exact `engram-mcp-server==<version>` pin.
Existing installs keep working. PyPI can undo a yank from the same page.

Prefer a yank over deleting a release. Deleting does not free the version
number - PyPI never accepts a file name it has seen before - and it breaks
every pinned install for good.

## Hash manifest refresh

If the release bumps the FastEmbed model (e.g. `BAAI/bge-small-en-v1.5` → a successor), refresh the SHA-256 manifest BEFORE publishing:

```bash
engram doctor --download-model --print-hashes > /tmp/new-hashes.txt
# Inspect /tmp/new-hashes.txt; paste into src/engram/embedding/model_hashes.py.
# Commit + push the manifest update before tagging the release.
```

Shipping with stale hashes either fails on legitimate upgrades or (worse) silently disables verification.

## Pre-release checklist condensed

Save this for the next release:

- [ ] `scripts/release-check.sh` passes on the commit being released
- [ ] `pyproject.toml` and `src/engram/__init__.py` both bumped to the same version
- [ ] `CHANGELOG.md` `[Unreleased]` → `[<version>] - <date>` rename
- [ ] `uv build` produces a `dist/engram_mcp_server-<version>-py3-none-any.whl` that contains only `src/engram/**/*.py`
- [ ] Clean-venv `engram doctor` smoke passes
- [ ] TestPyPI publish + smoke passes
- [ ] Real PyPI publish + smoke passes
- [ ] `git tag -s v<version>` + `git push origin v<version>`
- [ ] GitHub release created with wheel + sdist attached
- [ ] 5-minute post-publish canonical install smoke passes
- [ ] Release announcement (if you do those) sent

## See also

- `docs/QUICKSTART.md` - what users see when they install your release.
- `CHANGELOG.md` - release-note source of truth.
- `pyproject.toml` - version + entry-points + dependencies.
- `scripts/release-check.sh` - the release gate, run locally.
- `.github/workflows/ci.yml` - the same checks as a CI matrix, where Actions runs.
