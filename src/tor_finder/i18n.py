"""Shared localisation helper. Owned by the lead; modules must not change this file.

Catalogues are flat JSON objects (key -> message) stored at
``tor_finder/locales/<namespace>/<lang>.json``. Messages use ``str.format``
placeholders, e.g. ``"Found {count} appointments"``.

Adding a language: add its code to ``LANGUAGES`` (and to ``RTL_LANGUAGES`` if it
is written right to left) and drop a ``<lang>.json`` file into every namespace
directory. Missing keys fall back to the default language, then to the key.
"""

from __future__ import annotations

import json
from functools import cache
from importlib import resources

# code -> name of the language in that language (shown in the language switcher)
LANGUAGES: dict[str, str] = {
    "en": "English",
    "he": "עברית",
    "ru": "Русский",
}
DEFAULT_LANGUAGE = "en"
RTL_LANGUAGES: frozenset[str] = frozenset({"he"})


def normalize_language(code: str | None) -> str:
    """Map any input (``"he-IL"``, ``"RU"``, ``None``) to a supported code."""
    if not code:
        return DEFAULT_LANGUAGE
    base = code.strip().lower().replace("_", "-").split("-", 1)[0]
    return base if base in LANGUAGES else DEFAULT_LANGUAGE


def text_direction(lang: str) -> str:
    return "rtl" if normalize_language(lang) in RTL_LANGUAGES else "ltr"


@cache
def load_catalog(namespace: str, lang: str) -> dict[str, str]:
    """Load one catalogue; returns an empty dict if the file does not exist."""
    path = resources.files("tor_finder").joinpath("locales", namespace, f"{lang}.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise TypeError(f"catalogue {namespace}/{lang}.json must be a JSON object")
    return {str(k): str(v) for k, v in data.items()}


def translate(namespace: str, lang: str, key: str, /, **params: object) -> str:
    """Translate ``key`` and fill placeholders. Never raises for a missing key."""
    lang = normalize_language(lang)
    message = load_catalog(namespace, lang).get(key)
    if message is None:
        message = load_catalog(namespace, DEFAULT_LANGUAGE).get(key, key)
    if not params:
        return message
    try:
        return message.format(**params)
    except (KeyError, IndexError):
        return message
