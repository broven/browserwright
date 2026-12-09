# 发布手册：browserwright

> Reader: the agent that releases this repo (the release session). After every
> release, update this file as described in "回填" at the end.
> The mechanics live in [RELEASING.md](../../RELEASING.md) and
> [`.github/workflows/release.yml`](../../.github/workflows/release.yml); this
> file gives the order, the questions, the rollbacks and the traps, and points
> there instead of copying commands.

## 1. 发布是什么

合并即生效：否

Merging to `main` publishes nothing. On `main`, CI only runs the test gate
(`.github/workflows/test.yml`); no user, no global install and no store item
changes. A release happens only when the owner decides to push a `vX.Y.Z` tag.
That tag triggers `.github/workflows/release.yml`, which runs four independent
jobs:

| job | publishes to | runs on |
|---|---|---|
| `publish-pypi` | PyPI `browserwright` (CLI + daemon + skill) | every `v*` tag push |
| `publish-extension` | GitHub Release `vX.Y.Z` with `browserwright-extension-<version>.zip` | every `v*` tag push |
| `publish-npm` | npm `@browserwright/pi` | every `v*` tag push |
| `publish-cws` | Chrome Web Store item | pure `vX.Y.Z` tags only, and only when `chrome-extension/` changed since the previous tag; also `workflow_dispatch` with `cws_tag` |

The version comes from the tag alone: `pyproject.toml`, `chrome-extension/manifest.json`
and `pi-extension/package.json` stay at `0.0.0` in git and are stamped in CI
(RELEASING.md "How a release is built").

A release reaches this machine only after `mise run upgrade-global` (global
`uv tool` install, unpacked extension files, daemon restart, extension reload,
pi package). Chrome Web Store users auto-update once the store accepts the
version, which can lag one review cycle.

## 2. 发布前要问用户的问题

No answers have been recorded from a release session yet. The defaults below
come from RELEASING.md's documented practice; replace them with the user's real
answers after the first release run under this handbook.

- **Release now, and which bump?** Default: patch for fixes, minor for features
  (RELEASING.md "How a release is built"); a patch can go through `mise run chore`.
  Ask again: there is any breaking change (major), or the user did not ask for a
  release in this session — the owner decides when a tag is pushed.
- **Release body for a major?** Answered at v1.0.0 (2026-12-09): the user chose
  a final `v1.0.0` and the draft `docs/release-notes/<ver>.md` goes on top of the
  GitHub Release body (heading without "(draft)"), the generated changelog below
  it (`gh release edit vX.Y.Z --notes-file`). Default from now on: same. Ask again
  before any next major.
- **Final tag or release candidate (`vX.Y.Z-rc*`)?** Default: final. Ask again:
  the extension changed in a way the user wants to try unpacked first — rc tags
  publish to PyPI, npm and the GitHub Release but never to the store
  (RELEASING.md "Store & pre-releases").
- **Upgrade this machine's global install right after publishing?** Default: yes,
  without `--force` (waits for the global daemon to go idle). Ask again: always
  before `--force`, because it may interrupt the user's in-flight sessions.

## 3. 步骤

Order constraint for rollback: once any publish job has uploaded, that version
number is spent — PyPI never accepts the same file name again, and the store
requires every upload to be strictly greater. From that point the only rollback
is fixing forward with the next patch. Deleting and re-cutting a tag is safe only
while nothing has been published (for example a stamping failure before upload).

1. **Preflight.** On a clean checkout of the latest `origin/main`: CI green on
   `main` (`gh run list --workflow test.yml --branch main --limit 1`) and the
   fast gate passes locally (`mise run test`). `scripts/bump-version.sh` refuses
   a dirty tree or a `HEAD` that does not descend from the latest stable tag.
   Rollback: nothing to undo.
2. **Cut the tag.** `mise run version:patch|minor|major` creates a local annotated
   tag and prints the push command (RELEASING.md "TL;DR").
   Rollback: `git tag -d vX.Y.Z` (local only, nothing pushed yet).
3. **Push the tag.** `git push origin vX.Y.Z`. For a patch, `mise run chore`
   does steps 2–6 in one go: tag, push, wait for PyPI and npm, wait for the
   global daemon to go idle, `upgrade-global`; it resumes a tag already at
   `HEAD` instead of cutting another.
   Rollback: if every publish job failed before uploading, delete the remote tag
   (`git push origin :refs/tags/vX.Y.Z`), fix, and re-cut. Otherwise fix forward.
4. **Watch the release workflow** (`gh run list --workflow release.yml --limit 1`,
   then `gh run watch <id>`). The jobs are independent; one failing does not roll
   back the others. Recovery per failure, all in RELEASING.md:
   - `publish-pypi` `invalid-publisher` → "Fixing the PyPI auto-publish"; rerun
     with `gh run rerun <run-id> --repo broven/browserwright`.
   - `publish-npm` auth failures → "First npm publish" / "Things that will break it".
   - `publish-cws` `invalid_grant` → "When the store publish fails with `invalid_grant`",
     then retry the same tag with `gh workflow run release.yml -f cws_tag=vX.Y.Z`
     ("Retrying a failed store publish without cutting a tag"). Never cut a new
     tag to retry the store.
   Rollback: fix forward (see the order constraint above).
5. **Store check** — RELEASING.md "Post-release store check (agent ritual)",
   after every tag, even when the run is green.
   Rollback: none in the store; never unpublish to unlock a review.
6. **Update this machine.** `mise run upgrade-global` (RELEASING.md "Updating the
   local global install"). Exit 4 means the global daemon is busy: wait and
   rerun, do not reach for `--force` without asking. If PyPI lacks the version,
   use "Fallback when PyPI doesn't have the version yet".
   Rollback (not yet exercised here): reinstall the previous version with
   `uv tool install --force 'browserwright==<prev>'` and `browserwright-daemon restart`;
   that pin lands in uv's receipt, and the next `upgrade-global` clears it
   because it reinstalls with `uv tool install browserwright --force --refresh`.
   Restore the previous extension files from that version's GitHub Release zip
   as in the PyPI fallback.
7. **Other hosts.** The user also runs global installs on `infra` (user `orca`)
   and `omarchy` (user `metajs`), both systemd-owned. On each: `browserwright-daemon
   activity` must say `idle`, then `uv tool install browserwright --force --refresh`
   and `browserwright-daemon restart` (verify `owner: systemd`, the new
   `daemon_version`). Run it in a login shell (`bash -lc`): on omarchy `uv` is a
   mise shim not on the non-login PATH.
8. **Backfill** this file (see "回填").

## 4. 怎么验证

- Release run: `gh run view <id>` — all four jobs `success`. For `publish-cws`,
  the log says either `skipping CWS publish` (extension unchanged, expected) or
  `Chrome Web Store updated to ... (publish accepted)`.
- PyPI has it: `curl -s https://pypi.org/pypi/browserwright/json | python3 -c "import json,sys; print('X.Y.Z' in json.load(sys.stdin)['releases'])"` → `True`.
- npm has it: `npm view @browserwright/pi@X.Y.Z version` → `X.Y.Z`.
- GitHub Release carries the zip: `gh release view vX.Y.Z --repo broven/browserwright --json assets --jq '.assets[].name'` → `browserwright-extension-X.Y.Z.zip`.
- This machine: `browserwright version` → `X.Y.Z`;
  `browserwright-daemon version check --strict-daemon` passes; the connected
  extension reports `X.Y.Z` (the `/__status__` one-liner in RELEASING.md
  "Extension auto-reload").
- Store users: nothing to check locally; the store can lag one review cycle and
  `doctor` shows a cosmetic version-mismatch note until it lands.

## 5. 意外与回填

Each: symptom → cause → handling → next time.

- `upgrade-global` exits 0 but installs the previous version → PyPI's JSON API
  shows the release minutes before the `/simple/` index does, so uv resolves the
  old one even with `--refresh` (seen on v0.23.0) → rerun `mise run upgrade-global`
  → wait until `https://pypi.org/simple/browserwright/` lists the version before
  upgrading.
- The pi step of `upgrade-global` fails while CLI, daemon and extension are
  already upgraded → npm published after PyPI (v0.19.1; `chore` now waits for
  both), `pi update` skipped resolution ("Lockfile is up to date"; `mise.toml`
  now falls back to `pnpm add`), or pnpm wrote `<pkg>: set this to true or false`
  placeholders under `allowBuilds:` in `~/.pi/agent/npm/pnpm-workspace.yaml`
  (`ERR_PNPM_IGNORED_BUILDS`) → rerun the task; for the placeholders set them
  to `false` → check the version line of each piece before calling it a failure.
- The daemon restart in `upgrade-global` fails → a test daemon leaked from
  another worktree holds port 19989 → `mise run teardown` in that worktree, never
  kill by port → read the restart message, it names the cause (RELEASING.md).
- `chore` waits forever on "Global daemon is busy" → the release session's own
  browserwright session is still open → `browserwright session end <id>` it first.
- Store pinned to an old version while every later release run is green →
  one failed `publish-cws` makes later tags look "unchanged" → `workflow_dispatch`
  with `cws_tag` (step 4).
- `publish-cws` fails with `ITEM_NOT_UPDATABLE` → a previous version is under
  review → report "store blocked, publishes when review clears", rerun after
  that, never unpublish.
- `publish-cws` fails with `invalid_grant` → the OAuth app was left in `Testing`,
  so the refresh token expired after 7 days (v0.17.2) → RELEASING.md fix.
- The connected extension stays on the old version after `upgrade-global` →
  extensions ≤0.6.12 don't understand `reloadExtension` → reload once by hand at
  `chrome://extensions`.

- `npm view @browserwright/pi@X.Y.Z` 404s right after a green `publish-npm` →
  registry CDN lag → trust the job log line `+ @browserwright/pi@X.Y.Z` and recheck
  a minute later.
- A host's receipt says `git = ...?rev=main` (infra, omarchy before v1.0.0) →
  it was installed from git, so it never followed releases and `version` says
  `0.0.0` → reinstall from PyPI as in step 7.
- The fast gate fails 5 tests on macOS (`test_vault_unit` ×4,
  `test_systemd_unit::test_daemon_fix_reports_the_systemd_owner`) on a clean
  `main` while Linux CI is green → host-specific, not a release blocker; confirm
  they also fail on the previous `main` before tagging.

## 回填

Before the release session ends, turn this release's questions and surprises
into a PR against this file and hand it to the user:

- questions the user answered → section 2, the answer becomes the new default;
- steps you took that aren't here → section 3;
- traps you hit → section 5 (symptom → cause → handling → next time).
