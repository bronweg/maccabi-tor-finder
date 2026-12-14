# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

`README.md` is the detailed reference (configuration, auth modes, member portal, deployment). Read
the relevant section before changing behaviour in that area.

Paths under `core/`, `providers/`, `web/`, `locales/` and `main.py` are relative to
`src/tor_finder/`; all other paths are relative to the repo root.

## Commands

- Setup and local run: `./run-local.sh` (creates `.venv` with python3.12, installs `.[dev,tools]`
  and Chromium, parses `.env` like compose). Override the interpreter with `PYTHON=python3.13`.
- Always install with the pins: `.venv/bin/pip install -c constraints.txt -e '.[dev]'`. A `.venv`
  made this way has no Playwright, and `./run-local.sh` will not add it (it sets up only when
  `.venv` is missing); for a member-portal run, also install `.[dev,tools]` and
  `.venv/bin/playwright install chromium`.
- After changing dependencies in `pyproject.toml`, regenerate the pins:
  `uv pip compile pyproject.toml --all-extras --universal --python-version 3.12 --no-header -o constraints.txt`
- CI checks (run all three before calling work done):
  `.venv/bin/ruff check src tests tools`, `.venv/bin/ruff format --check src tests tools`,
  `.venv/bin/pytest -q`.
- Git hooks: `pre-commit install` once; `pre-commit run --all-files` runs every hook. When
  bumping `ruff` in `constraints.txt`, set the `ruff-pre-commit` `rev` to the same version.
  gitleaks false positives go into `.gitleaks.toml` or get an inline `# gitleaks:allow`.
- Single test: `.venv/bin/pytest tests/core/test_core_engine.py::test_name -q`.
- Image smoke test (what CI runs after the tests):
  `docker build --build-arg WITH_BROWSER=1 -t tor-finder:local . && .github/scripts/smoke-test.sh tor-finder:local`

## Tests

- Tests must pass without Playwright and without network access, as in CI. Use `respx` for httpx
  and the existing fakes (`FakePage`, `FakeProvider`, fake notifiers); never launch a browser.
- `asyncio_mode = "auto"`: no `@pytest.mark.asyncio`.
- No `__init__.py` in `tests/`; shared helpers (`core_helpers.py`, `web_helpers.py`,
  `access_world.py`) are imported as top-level modules.
- Every new web route needs an entry in the access matrix in `tests/web/test_web_access.py`
  (`test_every_route_has_a_decision` fails otherwise). Enforce access in `core/access.py`, not in
  templates.
- New UI/notification strings go into every catalogue in `locales/{web,notify}/{en,he,ru}.json`
  with identical keys and placeholders (a test enforces this).

## Rules that are easy to break

- Member portal is read-only. `odoro/dialog` with a twelve-digit `YYYYMMDDHHMM` response **books
  an appointment**. Build every request through the three guarded builders in
  `providers/member.py`; never call `summon_appointment`, `update_appointment`,
  `replace_for_different_provider`, `waiting` or `confirm` paths.
- All datetimes are naive and mean Asia/Jerusalem. Do not introduce timezone-aware datetimes or UTC.
- `APPOINMENT` in Maccabi field names is Maccabi's spelling; keep it.
- Never log credentials, secret file names, notification targets or message text. httpx logging
  stays at WARNING because it logs URLs.
- Keep `proxy_headers=False` in uvicorn; forwarded headers are trusted only from
  `TOR_FINDER_TRUSTED_PROXIES`.
- No Alembic: schema changes to existing tables go into `ADDED_COLUMNS` / `ADDED_INDEXES` in
  `core/db.py`; a new table is created whole.
- Playwright is optional at runtime: without it the app runs public-only (`main.py` checks
  `importlib.util.find_spec("playwright")`). In `src`, import it only lazily, like
  `_import_playwright()` in `providers/member.py`.
- SMTP is all-or-nothing: host, username, password and from must all be set, or none.
- `.dockerignore` excludes `tests/` and `tools/`; the image contains only `src`.

## Publishing

Every push to `main` publishes `ghcr.io/<owner>/tor-finder:main` and `:sha-<short commit>`
(the `publish` job in `.github/workflows/ci.yml`). A `vX.Y.Z` tag on a commit of `main`
gives that commit's build the tag `ghcr.io/<owner>/tor-finder:X.Y.Z` (same digest, no rebuild,
`.github/workflows/release.yml`) and must equal `version` in `pyproject.toml`. Use `/release`. `latest` is never published.
