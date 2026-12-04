#!/usr/bin/env python3
"""Record a HAR of a manual login + appointment search on Maccabi, then sanitize it.

The script never asks for, reads or stores the password: you type it in the browser.
The raw HAR (mode 0600) is deleted once the sanitized copy has been written.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sanitize_har import print_summary, sanitize_file

START_URL = "https://online.maccabi4u.co.il/"

INSTRUCTIONS = """\
A Chromium window will open. Enter your password ONLY in the browser; this script never sees it.

  1. Log in to your Maccabi account (manually).
  2. Open the "זימון תור" (book an appointment) section.
  3. Find a doctor by specialty and city, including one you have never visited before.
  4. Open the screen with the free times.
  5. Do NOT confirm the booking.
  6. Press Enter in this terminal (most reliable) or close all browser windows.

Traffic is recorded while the window is open. The raw file is sanitized and deleted automatically.
"""


def _import_playwright():
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed. Install it with:")
        print("  pip install playwright")
        print("  playwright install chromium")
        return None
    return sync_playwright, PlaywrightError


def _wait_for_finish(context, browser, enter: threading.Event, PlaywrightError) -> None:
    """Pump Playwright events until Enter is pressed or all pages/the browser are closed."""
    while not enter.is_set() and browser.is_connected():
        pages = context.pages
        if not pages:
            return
        try:
            pages[0].wait_for_timeout(300)
        except PlaywrightError:
            time.sleep(0.1)  # page was closed under us; re-evaluate


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", default="./har-capture/")
    ap.add_argument("--no-id-prompt", action="store_true", help="do not ask for the ID number")
    args = ap.parse_args(argv)

    pw = _import_playwright()
    if pw is None:
        return 0
    sync_playwright, PlaywrightError = pw

    out_dir = Path(args.out_dir)
    created = not out_dir.exists()
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if created:
        os.chmod(out_dir, 0o700)

    # Ask before the browser starts: stdin is used for the Enter prompt afterwards.
    national_id = None
    if not args.no_id_prompt:
        national_id = (
            getpass.getpass("National ID (hidden, not stored; Enter to skip): ").strip() or None
        )

    stamp = time.strftime("%Y%m%d-%H%M%S")
    raw_path = out_dir / f"raw-{stamp}.har"
    clean_path = out_dir / f"sanitized-{stamp}.har"
    os.close(os.open(raw_path, os.O_WRONLY | os.O_CREAT, 0o600))

    print(INSTRUCTIONS)
    enter = threading.Event()

    def wait_enter() -> None:
        try:
            input()
        except EOFError:
            pass
        enter.set()

    threading.Thread(target=wait_enter, daemon=True).start()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(
            record_har_path=str(raw_path),
            record_har_content="embed",
            record_har_mode="full",
        )
        page = context.new_page()
        page.goto(START_URL)
        _wait_for_finish(context, browser, enter, PlaywrightError)
        try:
            context.close()  # flushes the HAR
            browser.close()
        except PlaywrightError as exc:
            print(f"Warning while closing the browser: {exc}", file=sys.stderr)

    os.chmod(raw_path, 0o600)
    if not raw_path.exists() or raw_path.stat().st_size == 0:
        print("HAR was not written (browser quit before flush?). Run again and press Enter.")
        raw_path.unlink(missing_ok=True)
        return 1

    try:
        counts = sanitize_file(str(raw_path), str(clean_path), national_id)
    except (OSError, ValueError) as exc:
        print(f"Sanitizing FAILED ({type(exc).__name__}). Raw file kept, do NOT share it:")
        print(f"  {raw_path}")
        return 1

    raw_path.unlink()
    print_summary(counts)
    print(f"Sanitized HAR (mode 0600): {clean_path}")
    print("Raw file deleted.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
