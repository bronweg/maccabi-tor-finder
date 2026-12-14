---
name: release
description: Cut a tor-finder release - bump the version in pyproject.toml through a PR, then tag vX.Y.Z on main so the release workflow gives that commit's main build the tag ghcr.io/<owner>/tor-finder:X.Y.Z. Use when asked to "release", "cut a release", "bump the version" or "publish a new image".
---

Release version `$ARGUMENTS` (format `X.Y.Z`, no leading `v`). If it is missing, read the current
`version` in `pyproject.toml`, list the commits since the last `v*` tag
(`git log --oneline $(git describe --tags --abbrev=0)..origin/main`), propose the next version and
ask before going on.

The release workflow (`.github/workflows/release.yml`) runs on a pushed `vX.Y.Z` tag. It fails
unless the tag equals `version` in `pyproject.toml` and points to a commit on `main`, waits for
the image `ci.yml` publishes for that commit (`:sha-<short commit>`, only after lint, tests and the
smoke test passed), and adds the tag `X.Y.Z` to that same image: nothing is rebuilt, and `:X.Y.Z`
has the digest of the main build. An existing `X.Y.Z` is never moved; `latest` is never
published.

Commit, push and open PRs with the git/gh workflow the user's own rules require. Push branches
and tags to `origin` (`bronweg/maccabi-tor-finder`), not to a fork.

1. **Bump.** On a branch `release/vX.Y.Z` off the latest `origin/main`, set `version = "X.Y.Z"`
   in `pyproject.toml`. Run `/verify`; all checks must pass.
2. **PR.** Commit `Release X.Y.Z`, push, open a PR into `main` listing the changes since the last
   tag. Stop and give the user the PR link. Do not merge it.
3. **Tag.** Only after the user says the PR is merged: on the host run `git switch main &&
   git pull --ff-only`, confirm `pyproject.toml` on `main` says `X.Y.Z`, then confirm with the user
   before pushing the tag, because the tag publishes an image. Create the tag `vX.Y.Z` on the
   merge commit (it must be on `main`; its CI run publishes the build the tag is added to) and push it with the user's git workflow (for example
   `git tag -a vX.Y.Z -m "Release X.Y.Z" && git push origin vX.Y.Z`); an annotated or a
   lightweight tag both trigger the release workflow.
4. **Check.** Report the release workflow run for the tag
   (`gh run list -R bronweg/maccabi-tor-finder --workflow release.yml --limit 1`) and its
   result.
