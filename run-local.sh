#!/usr/bin/env bash
# Run tor-finder locally without Docker: settings from .env, secret files from secrets/
# (as compose.yaml does), data in ./data. Creates .venv with Playwright on the first run.
# Usage: ./run-local.sh   (override any setting through the environment or .env)
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${root}"

if [[ ! -x .venv/bin/python ]]; then
  python3.12 -m venv .venv
  .venv/bin/pip install -c constraints.txt -e '.[dev,tools]'
  .venv/bin/playwright install chromium
fi

if [[ -f .env ]]; then
  set -a
  # shellcheck source=/dev/null
  source .env
  set +a
fi

export TOR_FINDER_DB="${TOR_FINDER_DB:-${root}/data/tor_finder.db}"
export TOR_FINDER_HOST="${TOR_FINDER_HOST:-127.0.0.1}"
export TOR_FINDER_PORT="${TOR_FINDER_PORT:-8080}"
export TOR_FINDER_SECRETS_DIR="${TOR_FINDER_SECRETS_DIR:-${root}/data/secrets}"

# Same secret files as compose.yaml; a missing or empty file leaves the channel off.
if [[ -f secrets/telegram_bot_token ]]; then
  export TELEGRAM_BOT_TOKEN_FILE="${root}/secrets/telegram_bot_token"
fi
if [[ -f secrets/smtp_password ]]; then
  export SMTP_PASSWORD_FILE="${root}/secrets/smtp_password"
fi

mkdir -p "$(dirname "${TOR_FINDER_DB}")"
if [[ ! -d "${TOR_FINDER_SECRETS_DIR}" ]]; then
  mkdir -p "${TOR_FINDER_SECRETS_DIR}"
  chmod 700 "${TOR_FINDER_SECRETS_DIR}"
fi

exec .venv/bin/python -m tor_finder.main
