---
name: verify
description: Run this repo's CI checks locally (ruff check, ruff format --check, pytest, optionally the Docker image smoke test) and report the real results. Use before calling a change done, before committing, or when asked to "verify", "run the checks" or "does CI pass".
---

Run the same checks as `.github/workflows/ci.yml`, from the repo root, in this order. Do not stop
at the first failure; run all of them and report each.

1. `.venv/bin/ruff check src tests tools`
2. `.venv/bin/ruff format --check src tests tools`
3. `.venv/bin/pytest -q`
4. `pre-commit run --all-files` (skip if `pre-commit` is not installed, and say so)

If `.venv` is missing, create it first:
`python3.12 -m venv .venv && .venv/bin/pip install -c constraints.txt -e '.[dev]'`.
Do not install Playwright for these checks; CI runs the tests without it. `./run-local.sh` sets
up only when `.venv` is missing, so it will not add Playwright to this venv; before a local
member-portal run, add it with
`.venv/bin/pip install -c constraints.txt -e '.[dev,tools]' && .venv/bin/playwright install chromium`.

Run the image smoke test only when the change touches `Dockerfile`, `compose.yaml`,
`.dockerignore`, `constraints.txt`, `pyproject.toml` dependencies, `.github/scripts/` or
startup code in `src/tor_finder/main.py`, or when `$ARGUMENTS` contains `docker`:

```bash
docker build --build-arg WITH_BROWSER=1 -t tor-finder:local . \
  && .github/scripts/smoke-test.sh tor-finder:local
```

Report a table with one row per check: command, pass/fail, and the key line (pytest's
`N passed, M skipped` summary, ruff's file count, or the first error). For a failure, quote the
exact error. Fix formatting failures with `.venv/bin/ruff format <files>`; for lint or test
failures, diagnose before changing code.
