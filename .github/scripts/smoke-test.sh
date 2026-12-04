#!/usr/bin/env bash
# Start the image, wait for /healthz, and check that the bundled Chromium
# launches as the image's non-root user. Makes no external network calls.
set -euo pipefail

image="${1:?usage: smoke-test.sh IMAGE}"
name="tor-finder-smoke-$$"

cleanup() {
  docker rm -f "${name}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker run -d --name "${name}" -p 127.0.0.1:18080:8080 "${image}" >/dev/null

for _ in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:18080/healthz >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS http://127.0.0.1:18080/healthz
echo

uid="$(docker exec "${name}" id -u)"
if [ "${uid}" = "0" ]; then
  echo "container runs as root" >&2
  exit 1
fi

docker exec "${name}" python -c '
import asyncio
from playwright.async_api import async_playwright

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        page = await browser.new_page()
        await page.goto("data:text/html,<h1>ok</h1>")
        assert await page.inner_text("h1") == "ok"
        await browser.close()

asyncio.run(main())
print("chromium ok")
'
