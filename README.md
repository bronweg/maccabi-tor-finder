# Maccabi Tor Finder

A small service for a family. It watches the public doctor directory of the Israeli
HMO Maccabi (`serguide.maccabi4u.co.il`) and tells you when a doctor gets an earlier
free appointment, for example after somebody cancels. Notifications go to Telegram
and email and include a link to book. **It never books, moves or cancels anything**,
and in the default `public` mode it does not need your Maccabi credentials.

## How it works

You create a profile (a family member) and a watch: specialty, cities in priority
order, visit type (clinic / remote / any), an optional "not later than" date, a check
interval (1 minute or more, 10 by default). Where notifications go belongs to the
profile (see [Notifications](#notifications)). The service polls the
directory on a schedule with a random jitter of plus or minus 20%. A notification is
sent when a doctor has a slot earlier than the threshold and earlier than any slot
already reported. When the source fails, checks slow down, one "monitoring is not
working" message is sent, and one more when it recovers. The home page shows the
state of every watch, with buttons "Check now" and "Reset".

The interface is available in English, Hebrew (right to left) and Russian. Each
notification destination has its own notification language.

### Doctor filter (optional)

A watch can be limited to specific doctors: in the watch form, "Doctors (optional)" lists the
chosen doctors, and "Load doctors" fetches the doctors of the selected specialty in the chosen
cities from the public directory. An empty list (the default) means all doctors of the
specialty. Up to 20 doctors per watch.

* A doctor is identified as a **person**, by the directory's employee number (`EmployeeNumber`),
  not by doctor and clinic: a chosen doctor who works in several clinics is watched in all of
  them. The same filter applies in `public` and `hybrid` mode (the detail fetches and the
  notifications only see the chosen doctors).
* The list comes from the directory search itself, so it **includes doctors with no free slot
  right now**, which are exactly the ones worth waiting for. The doctor list route
  (`GET /watches/doctors?specialty=<code>&city=<code>...`, at most 10 cities, JSON) only proxies
  the public directory, so any user with an identity may call it.
* Directory results are cached in memory for 10 minutes per (specialty, city); a failure is not
  cached. Restarting the service clears the cache.

## Important limitation

The public directory shows **only the earliest free slot of each doctor**, not all
slots. The service can tell that a doctor has an earlier slot than before, but it
cannot list the other options (the optional [hybrid mode](#hybrid-mode) can, using a
member login). Appointment times are Israel local time.

## Security warning

**The application has no login of its own.** Who the user is comes from an
authenticating reverse proxy (see [Users, ownership and sharing](#users-ownership-and-sharing)),
and without one (`TOR_FINDER_AUTH=none`, the default) everybody who can reach the page is an
administrator and can see and change everything. In that mode every page shows a banner
saying so. **Never expose the application to the internet in `none` mode**; on a home LAN
for testing it can run plain. For anything reachable from outside, or when the credentials
form is used, put it behind HTTPS and forward authentication and set
`TOR_FINDER_AUTH=forward`. The same-origin check on POST requests (it stops foreign web
pages in your browser from submitting forms) is not a replacement for a login.

## Users, ownership and sharing

### Two modes (`TOR_FINDER_AUTH`)

* **`none`** (default): there is no identity. The viewer is treated as an administrator,
  nothing is enforced, and every page carries a banner: authentication is off and the app
  must not be exposed. The profile filter lists all profiles ("Mine" is hidden).
* **`forward`**: the identity is read from headers set by the authenticating proxy, in the
  intended deployment Authelia behind Traefik forward auth. The proxy must send
  `Remote-User` (required), `Remote-Groups` (comma separated) and may send `Remote-Email`
  (it is not used or stored).
  * Every request except `GET /healthz` must come **from a trusted proxy address**
    (`TOR_FINDER_TRUSTED_PROXIES`, the same list as for `X-Forwarded-Proto`) and carry a
    non-empty `Remote-User`. Otherwise the application answers `403` with a short plain
    page and no data. **A direct connection that bypasses the proxy is therefore refused by
    the application itself**, whatever headers it carries: identity headers from any other
    peer are never read.
  * If a header is repeated, the last value is used. User names are compared
    case-insensitively and stored lower-cased; a name must be 1 to 64 characters from
    letters, digits and `. _ - @`, anything else is a `403`.
  * Starting with `forward` and without `TOR_FINDER_TRUSTED_PROXIES` is a configuration
    error: the application stops at start with a message.
  * A user is an **administrator** if any group in `Remote-Groups` is listed in
    `TOR_FINDER_ADMIN_GROUPS` (comma separated, default `admins`, compared exactly; an empty
    value means nobody is an administrator).

For local testing, `TOR_FINDER_DEV_IDENTITY="user:group1,group2"` (only with
`TOR_FINDER_AUTH=none`) makes the application behave as if that user were logged in, with
full access control. It logs one warning at start and is ignored (with a warning) in
`forward` mode. It is **not** authentication: do not use it on a reachable instance.

### Ownership

Every profile has an optional owner (a user name). A user may own several profiles (their
own and a child's). Creating a profile makes the current user its owner. The owner has full
control: rename, delete, member login, destinations, Telegram, sharing and the profile's
watches (create, edit, delete, enable, run now, reset). A profile **without an owner is
visible to administrators only**; an administrator can set or change the owner of any
profile in the profile's section (a user name field). Existing profiles have no owner after
the upgrade: an administrator assigns them. A user who owns nothing sees an empty page with
the "new profile" form.

### Sharing (read-only, off by default)

The owner (or an administrator) can let other users see a profile's **watches and
findings**: in the profile's section, "Who else can see this profile's watches" lists the
users with "Stop sharing" buttons and offers an add field (the known users are suggested, any
valid user name can be typed, also one who has not used the application yet). A shared
viewer sees the profile's watches and findings (extra slots and booking links included) on
the dashboard, the watch list and the journal, marked "Shared by <owner>". They see no
action buttons and nothing of the profile's settings, destinations, member-login state or
sharing list, and they cannot open the edit page.

For everybody else the profile does not exist: its pages and ids answer `404`, and it is
absent from lists and counts. This is enforced below the routes (`core/access.py`), not by
hiding things in templates; `tests/web/test_web_access.py` walks the whole route table as an
unrelated user, a shared viewer, an owner and an administrator, and fails when a route has
no entry.

### Filtering

The dashboard, the watch list and the findings journal have a filter: "Mine" (the viewer's
own profiles), "All I can see" and each visible profile. The default is "Mine" when the
viewer owns a profile, "All I can see" otherwise. The choice is passed as `?profile=` and
remembered per device in a cookie (`pf`, `SameSite=Lax`, holding only `mine`, `all` or a
profile id). Counts in the findings filter follow the choice.

The monitoring engine and the notifications do not depend on who is logged in.

## Run with Docker Compose

1. Create the secret files, see `secrets/README.md` (both files must exist, they may
   be empty).
2. For email, set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME` and `SMTP_FROM` in a
   `.env` file next to `compose.yaml` (`cp .env.example .env` lists every setting).
3. `docker compose up -d --build`
4. Open `http://<host-address>:8080`.

The SQLite database lives in the named volume `tor_finder_data`
(`/data/tor_finder.db`). Container health: `docker compose ps` (the health check
calls `/healthz`).

## Run locally

```sh
./run-local.sh
```

The script creates `.venv` on the first run (dev and tools extras, pinned by
`constraints.txt`, plus Chromium), loads `.env` if there is one, uses the files in
`secrets/` like `compose.yaml` does, and starts the service on `127.0.0.1:8080` with the
database in `data/tor_finder.db` and member logins in `data/secrets/`. Any setting can be
overridden in `.env` or the environment; as with compose, the environment wins, and `.env`
is read as `KEY=VALUE` lines, not run as a shell script. The venv is made with
`python3.12`; to use another interpreter (3.12 or newer), run
`PYTHON=python3.13 ./run-local.sh` the first time. To set it up by hand instead:

```sh
python3.12 -m venv .venv
.venv/bin/pip install -c constraints.txt -e '.[dev]'
export TOR_FINDER_DB=./tor_finder.db TOR_FINDER_HOST=127.0.0.1 TOR_FINDER_PORT=8080
export TOR_FINDER_SECRETS_DIR=./data/secrets
.venv/bin/python -m tor_finder.main
```

`.venv/bin/tor-finder` does the same as the last line.

`constraints.txt` pins every dependency; the Dockerfile and CI install with it too. After
changing dependencies in `pyproject.toml`, regenerate it with the command at its top.

To try hybrid mode locally, also install the browser and allow the credentials form over
plain HTTP (only on your own machine, see [Credentials](#credentials)):

```sh
.venv/bin/pip install -c constraints.txt -e '.[dev,tools]'
.venv/bin/playwright install chromium
export TOR_FINDER_CREDENTIALS_FORM=insecure
```

Without Playwright the service logs `hybrid mode is not available (playwright is not
installed)` and offers public mode only.

| Variable | Default | Purpose |
|---|---|---|
| `TOR_FINDER_DB` | `/data/tor_finder.db` | path of the SQLite database |
| `TOR_FINDER_HOST` | `0.0.0.0` | address to listen on |
| `TOR_FINDER_PORT` | `8080` | port |
| `TOR_FINDER_SECRETS_DIR` | `/run/secrets` | directory of member credentials files (read-write for the web form) |
| `TOR_FINDER_CREDENTIALS_FORM` | `https` | `off`, `https` or `insecure`, see [Credentials](#credentials) |
| `TOR_FINDER_TRUSTED_PROXIES` | empty | IPs/CIDRs whose `X-Forwarded-Proto`/`-Host` and `Remote-*` headers are believed (required with `forward`) |
| `TOR_FINDER_AUTH` | `none` | `none` or `forward`, see [Users, ownership and sharing](#users-ownership-and-sharing) |
| `TOR_FINDER_ADMIN_GROUPS` | `admins` | comma-separated groups whose members are administrators |
| `TOR_FINDER_DEV_IDENTITY` | empty | `user:group1,group2`, local testing only, with `none` |
| `TELEGRAM_BOT_TOKEN` or `..._FILE` | empty | bot token |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM` (each also as `_FILE`) | empty | email |

Production behind Traefik and Authelia (forward auth) needs at least:

```sh
TOR_FINDER_AUTH=forward
TOR_FINDER_TRUSTED_PROXIES=172.18.0.0/16      # Traefik's address on the Docker network
TOR_FINDER_ADMIN_GROUPS=admins                # the Authelia group of the administrators
```

with the Traefik `forwardAuth` middleware passing `Remote-User` and `Remote-Groups`
(`authResponseHeaders`) and the port published to the proxy only. A local run as a
logged-in user: `TOR_FINDER_DEV_IDENTITY="dana:family"` (or `"root:admins"` for an
administrator) with `TOR_FINDER_AUTH` unset.

Tests, linter and formatter: `.venv/bin/pytest -q`, `.venv/bin/ruff check src tests tools`,
`.venv/bin/ruff format src tests tools` (CI runs `ruff format --check`).

Git hooks: install [pre-commit](https://pre-commit.com) and run `pre-commit install` once.
The hooks (`.pre-commit-config.yaml`) run ruff check and format, yamlfmt, yamllint, shellcheck,
gitleaks and the standard file checks on every commit; `pre-commit run --all-files` runs them on
the whole tree, except gitleaks, which only scans staged changes (use `gitleaks dir .` for the
tree or `gitleaks git` for the history). CI runs the same hooks.
Keep the ruff hook's `rev` at the `ruff` version pinned in `constraints.txt`.

Existing local database files are upgraded at startup: `core/db.py` adds the columns
that were introduced later (`ALTER TABLE ... ADD COLUMN`, listed in `ADDED_COLUMNS`; existing
watches get an empty doctor list, that is, all doctors) and
the indexes in `ADDED_INDEXES`; new tables (`profile_shares`) are created in full. Upgraded
profiles have no owner.

## Notifications

Destinations belong to a **profile**, not to a watch: every watch of a profile notifies all
the *enabled* destinations of that profile ("to me at one address, to my wife at another" =
two profiles). A profile can have several (for example one Telegram chat and one email
address). On the Profiles page, the "Notifications" cell of each profile lists them with
kind, target, language, enabled toggle, last delivery error, "Send test message" and
delete, and has an "Add destination" form (kind, target, language; the language defaults to
the interface language). Targets are checked: an email address needs one `@`, no spaces or
control characters, a dot in the domain and at most 254 characters; a Telegram target is
an integer chat id (negative for groups). The same target cannot be added twice to a
profile. The dashboard and the watch form show how many enabled destinations the profile
has and warn when there are none: found appointments are then only logged (and reported as
soon as a destination is added). Old `/channels` URLs redirect to the Profiles page.

### Set up Telegram

1. In Telegram open @BotFather, send `/newbot` and copy the token.
2. Put the token in `secrets/telegram_bot_token` (locally: `TELEGRAM_BOT_TOKEN`) and
   restart the service.
3. On the Profiles page press **Connect Telegram** for the profile. The page shows a link
   `https://t.me/<bot>?start=<code>` and the code itself. Open the link in Telegram and
   press Start (or send the bot `/start <code>` by hand, in a private chat or a group the
   bot is in). The page updates by itself, the chat appears as a destination, and the bot
   answers with a short confirmation in the language of the page you used.

No chat id has to be looked up. The code is one-time, valid for 15 minutes, made with
`secrets.token_urlsafe` (192 bits) and stored only as a SHA-256 hash with its creation
time; unknown, expired or reused codes are ignored without a reply. While a code is
pending the server long-polls the bot's `getUpdates` (about 25 seconds per call,
acknowledging what it has read) and stops polling when nothing is pending. If a webhook
is set on the bot, or another program reads its updates, Telegram answers with a
conflict: the page then explains it instead of retrying forever, and "New Telegram link"
tries again. Codes, the bot token and message texts are never logged, only
"telegram linked for profile N". If no bot token is configured, the profile page says
so instead of offering the button.

### Set up email (SMTP)

You need an SMTP server with TLS (port 587 with STARTTLS, or 465 with implicit TLS).
Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME` and `SMTP_FROM`, and put the password in
`secrets/smtp_password`. For Gmail use an app password. Then add an email destination to
the profile and press "Send test message". A destination of a kind that is not
configured on the server is marked on the Profiles page.

## Languages

All interface text lives in flat JSON catalogues, one file per language:
`src/tor_finder/locales/web/<lang>.json` (web interface) and
`src/tor_finder/locales/notify/<lang>.json` (notification texts). The interface
language is chosen with the switcher in the page header and remembered in a cookie;
without a cookie the `Accept-Language` header is used, then English.

To add a language (for example French, `fr`):

1. Copy `locales/web/en.json` and `locales/notify/en.json` to `fr.json` in the same
   directories and translate the values (keep the keys and the `{placeholders}`).
2. Add `"fr": "Français"` to `LANGUAGES` in `src/tor_finder/i18n.py`; for a right to
   left language also add its code to `RTL_LANGUAGES`.

No template or Python change is needed. The test suite checks that every language has
exactly the same keys and placeholders as English.

## Hybrid mode

In `public` mode a notification shows only the earliest slot of each doctor. A watch in
`hybrid` mode detects exactly the same way (public directory, same de-duplication, same
"not later than" rule), and when the directory shows a **new** appointment it asks a
logged-in member session for **all free slots** of that doctor, so the notification
lists them. The service only reads; it never books, moves or cancels anything.

Setting it up:

1. Build the image with Chromium: `docker compose build --build-arg WITH_BROWSER=1`
   (or set `build.args.WITH_BROWSER: "1"` in `compose.yaml`). Without it the service
   starts normally and logs `hybrid mode is not available (playwright is not installed)`.
2. On the Profiles page press "Set login" for the profile and enter the ID number and the
   password (see [Credentials](#credentials); the form is offered only over HTTPS behind
   a trusted proxy, unless you chose otherwise). The profile name is only a display label.
3. Create or edit a watch and choose the mode "Hybrid". The choice is disabled when the
   server has no member support or the selected profile has no member login; the server
   checks this as well.

What a notification contains in hybrid mode:

- For an in-clinic finding with member slots: up to **10 slots per doctor**, grouped by
  day (`DD.MM.YYYY: HH:MM, HH:MM, ...`), then a line "and N more" if there are more,
  and the note that the list comes from the member portal. Only slots on or before the
  watch's "not later than" date are listed. All slots are also stored on the finding
  and shown collapsed on the findings page.
- Otherwise the single earliest slot from the public directory, with a note saying so.
  This applies to remote (phone) findings, which never trigger a portal lookup, to
  findings beyond the traffic cap, and when the portal returns nothing usable (empty
  list, or nothing on or before the threshold).
- The decisive slot of a finding stays the earliest public slot, so the "already
  reported" logic is the same as in `public` mode.

Traffic cap: at most **3 portal lookups per run** of a watch, earliest findings first;
the remaining findings are reported with their single public slot. The portal is asked
only when the public directory shows something new, never on every check.

Failure handling. A portal problem never loses or delays an alert and never changes
the watch status (it stays `ok`):

| Failure | What happens |
|---|---|
| Transient error or bot challenge (`ProviderError`, `ProviderBlockedError`) | The alert is sent with the public slot and a line saying details were unavailable. The first failure ends the lookups of that run. The watch counts consecutive detail failures and the home page shows the last detail error. A successful lookup clears them. |
| Login failed (`ProviderAuthError`) | Same fallback for this run. Then the profile's member login is marked **blocked** (the Profiles page shows it with the error), exactly one "member login failed" message is sent to the profile's destinations, and no watch of that profile calls the portal again until you press "Reset member login". Public monitoring keeps running throughout. |

Resetting clears the block and the detail errors of the profile's watches and calls the
provider's `reset()` (if it has one) so it can forget cached state. Changing the secret
name does not unblock by itself. If a hybrid watch's profile loses its secret name, or
the member support disappears from the image, the watch keeps working like a public
one and reports "details unavailable".

Credentials stay in their file: the database holds only the file name, and neither the
name, the ID number, the password nor any notification target is written to the logs
(error texts that quote the name are masked before they are stored). At startup every
stored name whose file does not exist is cleared, the profile's hybrid watches become
public ones, and one warning with the profile id is logged.

## Credentials

Each profile can have a member login (ID number and password) for hybrid mode. The
Profiles page shows only its state: "not set", "set (saved <date>)" for a login entered in
the web form, or "set (external file)" for a file you made by hand (such files keep
working). Actions: set or replace, remove, and "Test login" when the member provider
supports it. The password is never shown again; there is no "show current".

**How it is stored.** The application writes `profile-<id>` into the secrets directory
(`TOR_FINDER_SECRETS_DIR`, default `/run/secrets`): two lines, ID number then password,
written atomically (temporary file, `fsync`, rename), mode 0600, directory 0700 if it had
to be created. The ID number must be 5 to 9 digits (no checksum); the password 1 to 128
characters on one line. Removing a login deletes only a file the application created;
an external file is never deleted. Deleting a profile deletes its `profile-<id>` file.
If the directory is not writable (for example a read-only Docker secret mount) the form is
not offered and the page says so: provide external files instead, in the format of
`secrets/README.md`. Nothing about the values reaches logs, messages, URLs or the form
after an error.

**When the form is available** (`TOR_FINDER_CREDENTIALS_FORM`):

| Value | Behaviour |
|---|---|
| `https` (default) | Offered and accepted only when the request reached the app over HTTPS as reported by the reverse proxy: `X-Forwarded-Proto: https`, believed only from a peer listed in `TOR_FINDER_TRUSTED_PROXIES`. With the default (empty list) the form is unavailable. |
| `insecure` | Offered over plain HTTP, for local testing. The page shows a prominent warning (the password travels unencrypted, anyone on the network can use the interface) and the startup log has one WARNING. |
| `off` | Never offered; external files only. |

`TOR_FINDER_TRUSTED_PROXIES` is a comma-separated list of IP addresses or CIDRs, for
example `172.18.0.0/16,10.0.0.5`. Forwarded headers (`X-Forwarded-Proto`, and
`X-Forwarded-Host` for the same-origin check of POST requests) are used only from those
peers; the last value of a header is the one used. The server refuses the POST itself
when the rule is not met; hiding the form is not the control. The app runs `uvicorn`
without its own proxy-header handling for this reason. When the form is unavailable the
page says why (not HTTPS, proxy not trusted, disabled, directory not writable).

**Behind a reverse proxy with forward authentication.** The proxy terminates HTTPS,
asks an authentication service before every request, and forwards to the app with
`X-Forwarded-Proto` and `X-Forwarded-Host` set (overwriting what the client sent).
Examples of such setups: Traefik or nginx with Authelia as the forward-auth endpoint.
In outline: route the host name to `tor-finder:8080`, attach the forward-auth middleware
(Traefik `forwardAuth`, nginx `auth_request`), make sure the app's port is **not**
published to the network but only reachable from the proxy, and set
`TOR_FINDER_TRUSTED_PROXIES` to the proxy's address on the shared Docker network. Run
the app with `TOR_FINDER_CREDENTIALS_FORM=https`.

**The application has no authentication of its own.** Without such a proxy anybody who
can reach the port can read the dashboard and, in `insecure` mode, replace the stored
logins. Do not expose it to the internet or to an untrusted network.

## CI and releases

GitHub Actions workflows live in `.github/workflows/`:

- `ci.yml` runs on every push to `main` and on pull requests: `ruff`, `pytest` (without
  Playwright, like the slim image), then builds the image with the browser and runs
  `.github/scripts/smoke-test.sh` against it.
- The `publish` job of `ci.yml` runs only on pushes to `main`, after the checks and the smoke
  test: it publishes `ghcr.io/<repository owner>/tor-finder:main` and `:sha-<short commit>`.
- `release.yml` runs on a tag such as `v0.1.0`. It checks that the tag matches `version` in
  `pyproject.toml` and points to a commit on `main`, waits for that commit's build
  (`:sha-<short commit>`) and tags it `ghcr.io/<repository owner>/tor-finder:0.1.0`. Nothing is
  rebuilt: a release is the same image, with the same digest, as the build of `main` that passed
  the checks and the smoke test. An existing version tag is never moved.

`latest` is intentionally not published, so a deployment always names what it runs: either a
release (`tor-finder:0.1.0`) or a build of `main` pinned by digest
(`tor-finder:main@sha256:...`), moved to a newer one by changing that pin.

To release: bump `version` in `pyproject.toml`, commit, then

    git tag v0.1.0 && git push origin main v0.1.0

The smoke test can be run locally against any image:

    docker build --build-arg WITH_BROWSER=1 -t tor-finder:local .
    .github/scripts/smoke-test.sh tor-finder:local

## Layout

`providers/` data source, `notifiers/` Telegram (also `getMe`/`getUpdates` for linking) and
email, `core/` models, database (with the startup migration), scheduler and decision logic,
the Telegram linker (`core/telegram_link.py`), credentials files (`core/credentials.py`), `web/` FastAPI and server-rendered templates (no
frontend build step, no CDN), `locales/` translations.

## Design notes

Things that are not obvious from the code.

### The public directory (`public` provider)

- Source: `https://serguide.maccabi4u.co.il`, anonymous JSON POSTs, no cookies. A POST without a body returns 411.
- `POST /webapi/api/Settings/hebrew/doctors/001` with `{}` returns the city (`Cities`) and specialty (`Fields`) lists as `{K, V}` pairs.
- `POST /webapi/api/SearchPage/GetSearchPageSearch/` with `Field`, `City`, `ChapterId: "001"`, `InitiatorCode: "001"`, `IsKosher`, `IsMobileApplication`, `PageNumber`, `RequestId` returns ten doctors per page.
- `CLOSEST_APPOINMENT_DATE` is the earliest in-clinic slot and `VIRTUAL_CLOSEST_APPOINMENT_DATE` the earliest phone slot. This follows the site's own front-end code, which labels them "clinic" and "call". The misspelling `APPOINMENT` is Maccabi's.
- Only the earliest slot per doctor is exposed. The full list of free times needs the member portal.
- The site sits behind Radware Bot Manager. It did not challenge plain HTTP clients in November 2026. An HTML answer where JSON is expected is treated as a block, and the watch backs off.

### Notification rules

- A slot is reported when it is on or before the watch's "not later than" date and earlier than the slot already reported for that doctor.
- A slot counts as reported only after at least one channel accepted the message. Otherwise it is retried on the next cycle, without duplicate rows in the log.
- Findings follow availability. Every successful run of a watch compares its open findings with what the directory shows now: if the doctor's earliest slot of that visit type is still the finding's slot, `last_seen_at` is refreshed ("last confirmed" on the pages); otherwise `gone_at` is set and the row is shown as "taken". This ignores the notification threshold and delivery, and never happens on a failed run (a failing city fails the whole run). A gone finding is never reopened: if the slot returns, a new finding is created and notified as usual, and a finding that vanished before any channel accepted it is never notified late. The dashboard lists only open findings (as of each watch's last check); the findings page filters open, gone and all. Extra slots of a hybrid finding are a snapshot from `found_at` and are not re-read. Gone findings older than 30 days (`GONE_RETENTION` in `core/engine.py`) are deleted during a successful run.
- When the source fails, the watch backs off exponentially (capped at six hours) and sends one "not working" and one "recovered" message.

### Member portal: what was observed

Findings from one recorded session of the account owner and a series of live read-only probes, November 2026.

- Login with ID number and password completed without an SMS code and without a reCAPTCHA token: `mac.maccabi4u.co.il/infosec/auth`, then `/infosec/response`, then a SAML POST to `online.maccabi4u.co.il/saml/sp/profile/post/acs`.
- The portal embeds the same directory under `/serguide`, with the same identifiers: `PositionId` is `object_id`, `EmployeeNumber` is `employee_id`.
- Free slots: `POST /sonline/MainAppAPI/v1/.../providers` resolves a directory doctor to `provider_id`, `facility_id` and `provider_role`; `POST /sonline/AppointmentOrderAPI/v1/.../odoro/session` returns the first month with free days and times plus the range of months that have availability; later months come from `odoro/dialog` with a six-digit `YYYYMM` response.
- **Danger:** the same `odoro/dialog` call with a twelve-digit `YYYYMMDDHHMM` response books the slot. A read-only client must only ever send six-digit month strings.
- The `online` host runs Radware Bot Manager with a per-request `uzlc` header produced by JavaScript, so a real browser is the safe way to hold the session.
- The intended `hybrid` mode polls the public directory and logs in to the portal only when it shows a candidate, to keep the number of logins low.

### Member portal provider

The `member` provider logs in to the account owner's own Maccabi account with a real
(Playwright/Chromium) browser and reads every free slot of one doctor, not only the earliest.
Without Playwright the rest of the app works unchanged and hybrid mode is reported as unavailable.

**Credentials.** The provider reads `<secrets dir>/<credentials ref>` (a plain file name, no `/`
or `..`). Line 1 is the ID number, line 2 the password. The web interface writes
`profile-<id>` for you (see [Credentials](#credentials)); a file made by hand works the same
way:

    mkdir -p secrets && printf '%s\n%s\n' 'ID_NUMBER' 'PASSWORD' > secrets/maccabi-owner
    chmod 600 secrets/maccabi-owner

Set `TOR_FINDER_SECRETS_DIR` to the directory (default `/run/secrets`).
Credentials are read only when a login is needed, kept in local variables, and never logged
or included in error messages.

**Probe (run again after the portal changes).** The probe performs exactly one login and one
slot fetch, logs out, and writes a structure-only report (no names, IDs, tokens or cookies).
Pick a doctor type with `--summons-type` (3 uses the visit-type flow, 8 the Odoro dialog):

    .venv/bin/python tools/member_probe.py --credentials-file secrets/maccabi-owner \
        --specialty 053 --city 5000 --summons-type 3 --headless

It refuses a credentials file readable by others. The report is
`har-capture/probe-report.json` (mode 0600, git-ignored directory). It records the flow that
was used (`picktype`, `odoro-calendar`, `odoro-options`), the shape of each response, every
options step and whether it was answered, and whether the in-page requests were accepted.

**Flows.** The portal opens one of two flows depending on the provider type.

- Type "8" providers use the Odoro dialog: `odoro/session` returns the first month, and each
  further month is one `odoro/dialog` call. Before the calendar the dialog may ask questions, and
  only these are answered automatically (at most three answers per session): a notice with a
  single option labelled "continue" (`להמשך`, `המשך`, `אישור`), for example a reminder to bring
  the membership card; and a "choose the visit type" question whose options are all in a small
  table (`תור במרפאה` clinic, `תור טלפוני` phone), where the option matching the offer's visit
  type is chosen. A single option labelled "finish" (`סיום`) is a terminal notice: the portal says
  the booking cannot be completed online for this doctor, nothing is answered and the provider
  returns no slots, so the engine falls back to the public slot. Any other question or dialog
  step is never answered; the call fails with `OptionsStepError` or a descriptive `ProviderError`.
- All other providers show a "pick visit type" screen. The provider reads the page's own
  `appointments/visit_types` response, chooses the in-clinic type (for remote offers the phone
  type) from the eligible list and reads slots with `appointments/provider_appointments`, month by
  month, without clicking anything. Result code `F4` means "no free appointments in this period"
  and is treated as an empty result.
- Other appointment-order routes (for example gynecology or nurses) fail fast with
  `UnsupportedFlowError`.

**Read-only guarantee.** `odoro/dialog` books a slot when its `response` is a twelve-digit
`YYYYMMDDHHMM` string, and the portal also has `summon_appointment`, `update_appointment` and
`replace_for_different_provider` endpoints. Requests are therefore built by exactly three guarded
functions in `providers/member.py`, and the request object validates itself again on construction:

- the month builder produces an `odoro/dialog` call only for a six-digit `YYYYMM` month;
- the options builder produces an `odoro/dialog` call only for the two answers described above:
  the single acknowledgement option, or the option of the wanted visit type in a question made
  only of known labels. The code must be that option's one- or two-digit code and the preceding
  response must be an options question of the same session. Nothing longer than six characters
  can ever be sent as a dialog response, which excludes the twelve-digit booking value and
  eight-digit dates;
- the appointments builder accepts only an `online.maccabi4u.co.il` URL ending in
  `/appointments/provider_appointments`, the page's fixed body keys, a visit type from the
  captured eligible list, a null or six-digit `query_month` and a null `query_date`.

Every in-page request additionally passes a module-level check: POST only, to those two endpoints
only, and never to a path containing `summon_appointment`, `update_appointment`,
`replace_for_different_provider`, `waiting` or `confirm`. The code never confirms, moves or
cancels an appointment and clicks nothing beyond what login needs. Tests cover each refusal.

**Risks.** Automated logins can trigger the portal's bot protection (Radware) or a temporary
login lock. The provider keeps one logged-in session per secret, enforces a minimum interval
between logins (default 10 minutes), never retries after a failed login and refuses further
logins for that secret until it is reset from the Profiles page. An OTP screen, CAPTCHA or error
is treated as a login failure.
