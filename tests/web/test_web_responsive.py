"""Markup checks for the phone layout (the rendering itself is checked in a browser)."""

import re

import pytest
from test_web_i18n import seeded
from web_helpers import tr

from tor_finder.i18n import LANGUAGES
from tor_finder.web import app as web_app

LANGS = sorted(LANGUAGES)
CSS = (web_app.BASE_DIR / "static" / "style.css").read_text(encoding="utf-8")
TABLE_PAGES = ["/", "/watches", "/findings"]  # /profiles is a list of collapsible sections


def test_viewport_meta_is_present(env):
    page = env.client.get("/").text
    assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in page


@pytest.mark.parametrize("lang", LANGS)
def test_every_data_cell_carries_its_translated_column_label(env, lang):
    seeded(env)
    env.client.cookies.set("lang", lang)
    for path in TABLE_PAGES:
        page = env.client.get(path).text
        cells = re.findall(r"<td\b([^>]*)>", page)
        assert cells, path
        for attrs in cells:
            if "colspan" in attrs or 'class="actions"' in attrs:
                continue
            match = re.search(r'data-label="([^"]+)"', attrs)
            assert match, (path, attrs)
            label = match.group(1)
            assert re.fullmatch(r"[a-z]+\.[a-z_.]+", label) is None, (path, label)  # no raw key
        # each column header text is repeated as a cell label
        for header in re.findall(r"<th>([^<]+)</th>", page):
            if header == tr("col.actions", lang):
                continue  # the buttons cell is self-explanatory and has no label on a card
            assert f'data-label="{header}"' in page, (path, header)


@pytest.mark.parametrize("lang", LANGS)
def test_findings_card_has_the_important_cells_marked(env, lang):
    seeded(env)
    env.client.cookies.set("lang", lang)
    page = env.client.get("/findings").text
    for cls in ("c-slot", "c-doctor", "c-city", "c-address", "c-type", "c-link"):
        assert f'class="{cls}"' in page or f" {cls}\"" in page, cls
    assert f'data-label="{tr("col.slot", lang)}"' in page


def test_stylesheet_has_a_phone_breakpoint_and_touch_rules():
    assert "@media (max-width: 700px)" in CSS
    phone = CSS[CSS.index("@media (max-width: 700px)") :]
    assert "font-size: 16px" in phone and "min-block-size: 44px" in phone
    assert "attr(data-label)" in phone and "flex-wrap: wrap" in phone
    assert "td.c-link a" in phone
    assert "max-block-size: 12rem" in phone  # bounded city and specialty lists


def test_stylesheet_uses_logical_properties_only():
    forbidden = (
        r"(margin|padding|border)-(left|right)\b",
        r"(?<![-\w])(left|right)\s*:",
        r"text-align:\s*(left|right)",
        r"\b(float|clear)\s*:\s*(left|right)",
        r"(?<![-\w(])(width|height|min-width|max-width|min-height|max-height)\s*:",
    )
    for pattern in forbidden:
        assert not re.search(pattern, CSS), pattern


def test_no_transitions_without_reduced_motion_handling():
    if "transition" in CSS or "animation" in CSS:
        assert "prefers-reduced-motion" in CSS
