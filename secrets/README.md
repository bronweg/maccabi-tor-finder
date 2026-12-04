# Secrets

This directory is git-ignored; real secrets never reach git. `compose.yaml` mounts two
files as Docker secrets (inside the container: `/run/secrets/...`). Create both files
before `docker compose up`. A file may be empty, in which case the corresponding
channel is simply not configured.

| File | Contents |
|---|---|
| `secrets/telegram_bot_token` | bot token from @BotFather, a single line (`123456:ABC...`) |
| `secrets/smtp_password` | SMTP password (for Gmail: an app password), a single line |

```sh
printf '%s' '<bot token>' > secrets/telegram_bot_token
printf '%s' '<SMTP password>' > secrets/smtp_password
chmod 600 secrets/*
```

The other SMTP settings are not secret and are passed as environment variables
(`SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_FROM`), for example in a `.env` file
next to `compose.yaml`. SMTP is enabled only when all four are set together with the
password; a partial configuration makes the service fail at startup.

## Member login (optional, hybrid mode only)

Public mode needs no Maccabi login. For hybrid mode the normal way is the web interface:
Profiles, "Set login" (ID number and password); the application then writes
`profile-<id>` into the credentials directory, mode 0600 (README, "Credentials"). That
form is available only over HTTPS behind a trusted reverse proxy, unless
`TOR_FINDER_CREDENTIALS_FORM` says otherwise.

External files remain supported, for deployments where the directory is read-only or the
form is off. Create one file per person with the ID number on the first line and the
password on the second:

```sh
printf '%s\n%s\n' '<ID number>' '<password>' > secrets/maccabi-owner
chmod 600 secrets/*
```

Put it in the directory named by `TOR_FINDER_SECRETS_DIR` (default `/run/secrets`; the
Docker secret mounts of the Telegram token and the SMTP password stay as they are). A
profile that already points at such a file shows "set (external file)"; replacing the
login in the web interface writes `profile-<id>` and switches the profile to it without
deleting your file, and removing never deletes an external file. The credentials are never
stored in the database or written to the logs. If the login is rejected, the service stops
using it, tells you once, and waits for a manual reset on the Profiles page, so a wrong
password is not retried automatically.

Without hybrid mode the service does not need a Maccabi login or password and never asks
for one.

## Who may use a member login

A member login belongs to a profile, and a profile belongs to a user (README, "Users,
ownership and sharing"). Behind the authenticating proxy (`TOR_FINDER_AUTH=forward`) only
the profile's owner and administrators can set, test, reset or remove it, and nobody else
(including users the profile's watches are shared with) can see its state. The credentials
files themselves are never shown or readable through the web interface.
