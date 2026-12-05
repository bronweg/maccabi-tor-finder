#!/usr/bin/env bash
# Run tor-finder locally without Docker: settings from .env, secret files from secrets/
# (as compose.yaml does), data in ./data. Creates .venv with Playwright on the first run.
# Usage: [PYTHON=python3.13] ./run-local.sh   (any setting can be set in the environment or .env)
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${root}"

if [[ ! -x .venv/bin/python ]]; then
  "${PYTHON:-python3.12}" -m venv .venv
  .venv/bin/pip install -c constraints.txt -e '.[dev,tools]'
  .venv/bin/playwright install chromium
fi

# .env is read as compose reads it, not run as bash: KEY=VALUE lines, # comments, the value
# taken literally (spaces and <> included), one pair of surrounding quotes removed.
# As with compose, a variable already set in the environment wins over .env.
if [[ -f .env ]]; then
  assignment='^[[:space:]]*(export[[:space:]]+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$'
  blank_or_comment='^[[:space:]]*(#.*)?$'
  quoted="^\"(.*)\"[[:space:]]*\$|^'(.*)'[[:space:]]*\$"
  number=0
  while IFS= read -r line || [[ -n "${line}" ]]; do
    number=$((number + 1))
    line="${line%$'\r'}"
    [[ "${line}" =~ ${blank_or_comment} ]] && continue
    if [[ ! "${line}" =~ ${assignment} ]]; then
      echo "run-local.sh: .env line ${number} is not KEY=VALUE" >&2
      exit 1
    fi
    key="${BASH_REMATCH[2]}"
    value="${BASH_REMATCH[3]}"
    if [[ "${value}" =~ ${quoted} ]]; then
      value="${BASH_REMATCH[1]}${BASH_REMATCH[2]}"
    else
      value="${value%%[[:space:]]#*}"
      value="${value%"${value##*[![:space:]]}"}"
    fi
    if [[ -z "${!key+set}" ]]; then
      export "${key}=${value}"
    fi
  done < .env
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
