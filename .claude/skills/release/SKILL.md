---
name: release
description: Cut a tor-finder release - bump the version in pyproject.toml through a PR, then tag vX.Y.Z on main so the release workflow publishes ghcr.io/<owner>/tor-finder:X.Y.Z.
disable-model-invocation: true
---

Release version `$ARGUMENTS` (format `X.Y.Z`, no leading `v`). If it is missing, read the current
`version` in `pyproject.toml`, list the commits since the last `v*` tag
(`git log --oneline $(git describe --tags --abbrev=0)..origin/main`), propose the next version and
ask before going on.

The release workflow (`.github/workflows/release.yml`) runs on a pushed `vX.Y.Z` tag, re-runs
lint and tests, fails unless the tag equals `version` in `pyproject.toml`, and publishes only the
version tag (never `latest`).

Commits, pushes and PRs follow the dws flow from the user's git rules (`dwsg`/`dwsgh` in the `dws`
container, never host `git push`/`gh`). Push branches and tags to `origin`
(`bronweg/maccabi-tor-finder`), not to a fork.

1. **Bump.** On a branch `release/vX.Y.Z` off the latest `origin/main`, set `version = "X.Y.Z"`
   in `pyproject.toml`. Run `/verify`; all checks must pass.
2. **PR.** Commit `Release X.Y.Z`, push, open a PR into `main` listing the changes since the last
   tag. Stop and give the user the PR link. Do not merge it.
3. **Tag.** Only after the user says the PR is merged: on the host run `git switch main &&
   git pull --ff-only`, confirm `pyproject.toml` on `main` says `X.Y.Z`, then confirm with the user
   before pushing the tag, because the tag publishes an image. Create and push it from the
   container copy of `main`:
   `dwsg tag -a vX.Y.Z -m "Release X.Y.Z" && dwsg push origin vX.Y.Z`.
4. **Check.** Report the release workflow run for the tag
   (`dwsgh run list -R bronweg/maccabi-tor-finder --workflow release.yml --limit 1`) and its
   result.
