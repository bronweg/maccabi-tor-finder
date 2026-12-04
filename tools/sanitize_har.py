#!/usr/bin/env python3
"""Strip credentials and session material from a HAR file (standard library only).

Usage:  sanitize_har.py IN OUT [--no-id-prompt]

The national ID number is read with getpass (never from argv), is only used to
build a regular expression in memory and is never written anywhere.  The summary
printed at the end lists counts per category, never values.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import copy
import getpass
import json
import os
import re
import sys
from collections import Counter
from typing import Any
from urllib.parse import unquote_plus

REDACTED = "[REDACTED]"
_REDACTED_FORMS = (REDACTED, "%5BREDACTED%5D")

_EXACT_HEADERS = {"cookie", "set-cookie", "authorization", "proxy-authorization"}
_HEADER_SUBSTRINGS = ("token", "auth", "session", "csrf", "xsrf")
# HTTP/2 pseudo-header holding the host name; not a secret despite containing "auth".
_HEADER_EXEMPT = {":authority"}

# Key names matched (case-insensitive).  Long names match as substrings
# ("access_token", "PasswordHash"); short ones only as a whole word, so that
# "inside" or "passport" are not hit by "sid" / "pass".
_SUBSTRING_KEYS = (
    "password",
    "token",
    "jwt",
    "secret",
    "authentication",
    "samlresponse",
    "samlrequest",
    "signature",
    "relaystate",
    "session",
)
_WORD_KEYS = {"pass", "pwd", "otp", "sid"}
_WORD_SPLIT = re.compile(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])")

_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
# Long base64 / base64url runs (also percent-encoded + / =), e.g. SAML payloads.
_BLOB_RE = re.compile(r"(?:[A-Za-z0-9+/_-]|%2[BbFf]|%3[Dd]){200,}(?:={0,2}|(?:%3[Dd]){0,2})")
_QUERY_RE = re.compile(r"(?P<pre>[?&](?:amp;)?)(?P<k>[^=&#\s\"'<>]+)=(?P<v>[^&#\s\"'<>]*)")
_FORM_RE = re.compile(r"^[^\s<>{}=&]+=[^\s<>]*(?:&[^\s<>]*)*$")
_INPUT_TAG_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE)
_ATTR_NAME_RE = re.compile(r"""\bname\s*=\s*["']([^"']*)["']""", re.IGNORECASE)
_ATTR_VALUE_RE = re.compile(r"""(\bvalue\s*=\s*["'])([^"']*)(["'])""", re.IGNORECASE)

_BINARY_MIME_PREFIXES = ("image/", "font/", "audio/", "video/")
_BINARY_MIMES = {
    "application/octet-stream",
    "application/pdf",
    "application/zip",
    "application/wasm",
    "application/vnd.ms-fontobject",
}


def is_secret_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    low = key.lower()
    if any(s in low for s in _SUBSTRING_KEYS):
        return True
    return any(w.lower() in _WORD_KEYS for w in _WORD_SPLIT.split(key) if w)


def is_secret_header(name: str) -> bool:
    low = name.lower()
    if low in _HEADER_EXEMPT:
        return False
    return low in _EXACT_HEADERS or any(s in low for s in _HEADER_SUBSTRINGS)


def _is_binary_mime(mime: str) -> bool:
    return mime.startswith(_BINARY_MIME_PREFIXES) or mime in _BINARY_MIMES or "font" in mime


def _needs_redaction(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return False
    return value not in ("", *_REDACTED_FORMS)


class _Sanitizer:
    def __init__(self, national_id: str | None) -> None:
        self.counts: Counter[str] = Counter()
        self.id_core: str | None = None
        self.id_re: re.Pattern[str] | None = None
        digits = re.sub(r"\D", "", national_id or "")
        if digits:
            core = digits.lstrip("0")
            if len(core) < 5:
                raise ValueError("national ID looks too short to be valid")
            self.id_core = core
            self.id_re = re.compile(rf"(?<!\d)(?:0-)?0*{core}(?!\d)")

    # -- strings ----------------------------------------------------------
    def scrub_str(self, text: str, category: str = "query_params") -> str:
        def sub_query(m: re.Match[str]) -> str:
            value = m.group("v")
            if is_secret_key(unquote_plus(m.group("k"))) and _needs_redaction(value):
                self.counts[category] += 1
                return f"{m.group('pre')}{m.group('k')}={REDACTED}"
            return m.group(0)

        def count_sub(pattern: re.Pattern[str], repl: str, name: str, s: str) -> str:
            s, n = pattern.subn(repl, s)
            self.counts[name] += n
            return s

        text = _QUERY_RE.sub(sub_query, text)
        text = count_sub(_JWT_RE, "[JWT]", "jwt", text)
        text = count_sub(_BLOB_RE, "[BLOB]", "saml_blob", text)
        if self.id_re is not None:
            text = count_sub(self.id_re, "[ID]", "national_id", text)
        return text

    # -- JSON-like structures ------------------------------------------------
    def walk(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self.scrub_str(obj)
        if isinstance(obj, list):
            return [self.walk(i) for i in obj]
        if isinstance(obj, int) and not isinstance(obj, bool):
            if self.id_core is not None and str(obj).lstrip("0") == self.id_core:
                self.counts["national_id"] += 1
                return "[ID]"
            return obj
        if not isinstance(obj, dict):
            return obj
        pair_name = obj.get("name", obj.get("key"))
        pair_secret = "value" in obj and is_secret_key(pair_name)
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            new_key = self.scrub_str(k) if isinstance(k, str) else k
            if (is_secret_key(k) or (pair_secret and k == "value")) and _needs_redaction(v):
                self.counts["json_fields"] += 1
                out[new_key] = REDACTED
            else:
                out[new_key] = self.walk(v)
        return out

    # -- text bodies ------------------------------------------------------
    def _redact_html_inputs(self, text: str) -> str:
        def sub_tag(m: re.Match[str]) -> str:
            tag = m.group(0)
            name = _ATTR_NAME_RE.search(tag)
            if not name or not is_secret_key(name.group(1)):
                return tag

            def sub_value(v: re.Match[str]) -> str:
                if _needs_redaction(v.group(2)):
                    self.counts["html_inputs"] += 1
                    return f"{v.group(1)}{REDACTED}{v.group(3)}"
                return v.group(0)

            return _ATTR_VALUE_RE.sub(sub_value, tag)

        return _INPUT_TAG_RE.sub(sub_tag, text)

    def _sanitize_form(self, text: str) -> str:
        parts = []
        for pair in text.split("&"):
            key, sep, value = pair.partition("=")
            if sep and is_secret_key(unquote_plus(key)) and _needs_redaction(value):
                self.counts["form_params"] += 1
                value = REDACTED
            elif sep:
                value = self.scrub_str(value, "form_params")
            parts.append(f"{key}{sep}{value}")
        return "&".join(parts)

    def sanitize_text(self, text: str, mime: str = "") -> str:
        if text.lstrip()[:1] in ("{", "["):
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                new = self.walk(parsed)
                if new == parsed:
                    return text
                return json.dumps(new, ensure_ascii=False, separators=(",", ":"))
        if "x-www-form-urlencoded" in mime or _FORM_RE.match(text):
            return self._sanitize_form(text)
        return self.scrub_str(self._redact_html_inputs(text), "query_params")

    # -- HAR parts --------------------------------------------------------
    def headers(self, headers: Any) -> Any:
        if not isinstance(headers, list):
            return self.walk(headers)
        for h in headers:
            if not isinstance(h, dict) or not isinstance(h.get("name"), str):
                continue
            value = h.get("value")
            if is_secret_header(h["name"]):
                if _needs_redaction(value):
                    self.counts["headers"] += 1
                    h["value"] = REDACTED
            elif isinstance(value, str):
                h["value"] = self.scrub_str(value)
        return headers

    def _name_value_list(self, items: Any, category: str) -> Any:
        if not isinstance(items, list):
            return self.walk(items)
        for item in items:
            if not isinstance(item, dict):
                continue
            value = item.get("value")
            if is_secret_key(item.get("name")) and _needs_redaction(value):
                self.counts[category] += 1
                item["value"] = REDACTED
            elif isinstance(value, str):
                item["value"] = self.scrub_str(value, category)
        return items

    def post_data(self, pd: Any) -> Any:
        if not isinstance(pd, dict):
            return self.walk(pd)
        for k, v in list(pd.items()):
            if k == "text" and isinstance(v, str):
                pd[k] = self.sanitize_text(v, str(pd.get("mimeType", "")).lower())
            elif k == "params":
                pd[k] = self._name_value_list(v, "form_params")
            else:
                pd[k] = self.walk(v)
        return pd

    def content(self, c: Any) -> Any:
        if not isinstance(c, dict):
            return self.walk(c)
        mime = str(c.get("mimeType", "")).lower().split(";")[0].strip()
        text = c.get("text")
        for k, v in list(c.items()):
            if k not in ("text", "encoding"):
                c[k] = self.walk(v)
        if not isinstance(text, str):
            return c
        if _is_binary_mime(mime):
            return self._drop_body(c)
        if c.get("encoding") == "base64":
            try:
                text = base64.b64decode(text).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError, ValueError):
                return self._drop_body(c)
            c.pop("encoding", None)
        c["text"] = self.sanitize_text(text, mime)
        return c

    def _drop_body(self, c: dict[str, Any]) -> dict[str, Any]:
        c.pop("text", None)
        c.pop("encoding", None)
        self.counts["bodies_dropped"] += 1
        return c

    def message(self, msg: Any) -> Any:
        """Request or response object."""
        if not isinstance(msg, dict):
            return self.walk(msg)
        for k, v in list(msg.items()):
            if k == "headers":
                msg[k] = self.headers(v)
            elif k == "cookies":
                self.counts["cookies"] += len(v) if isinstance(v, list) else 0
                msg[k] = []
            elif k == "queryString":
                msg[k] = self._name_value_list(v, "query_params")
            elif k == "postData":
                msg[k] = self.post_data(v)
            elif k == "content":
                msg[k] = self.content(v)
            elif k in ("url", "redirectURL") and isinstance(v, str):
                msg[k] = self.scrub_str(v)
            else:
                msg[k] = self.walk(v)
        return msg

    def entry(self, e: Any) -> Any:
        if not isinstance(e, dict):
            return self.walk(e)
        for k, v in list(e.items()):
            e[k] = self.message(v) if k in ("request", "response") else self.walk(v)
        return e


def sanitize_har(
    har: dict[str, Any], national_id: str | None = None
) -> tuple[dict[str, Any], Counter[str]]:
    """Return (sanitized deep copy, per-category redaction counts).  Input is untouched."""
    s = _Sanitizer(national_id)
    out = copy.deepcopy(har)
    log = out.get("log", out)
    for k, v in list(log.items()):
        if k == "entries" and isinstance(v, list):
            log[k] = [s.entry(e) for e in v]
        else:
            log[k] = s.walk(v)
    return out, s.counts


def write_private(path: str, data: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(data)
    finally:
        if fd != -1:
            os.close(fd)


def sanitize_file(in_path: str, out_path: str, national_id: str | None = None) -> Counter[str]:
    with open(in_path, encoding="utf-8") as fh:
        har = json.load(fh)
    clean, counts = sanitize_har(har, national_id)
    write_private(out_path, json.dumps(clean, ensure_ascii=False))
    return counts


def print_summary(counts: Counter[str], file=None) -> None:
    file = file or sys.stdout
    print("Redaction summary (counts only):", file=file)
    names = [
        "headers", "cookies", "query_params", "form_params", "json_fields", "html_inputs",
        "jwt", "saml_blob", "national_id", "bodies_dropped",
    ]  # fmt: skip
    for name in names:
        print(f"  {name:15} {counts.get(name, 0)}", file=file)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Strip secrets from a HAR file.")
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument(
        "--no-id-prompt", action="store_true", help="do not ask for the national ID number"
    )
    args = ap.parse_args(argv)
    national_id = None
    if not args.no_id_prompt:
        national_id = getpass.getpass("National ID (hidden, not stored; Enter to skip): ").strip()
    try:
        counts = sanitize_file(args.input, args.output, national_id or None)
    except (OSError, ValueError) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print_summary(counts)
    print(f"Written (mode 0600): {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
