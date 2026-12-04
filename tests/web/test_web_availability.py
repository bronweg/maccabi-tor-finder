"""Findings pages show current availability."""

import re
from datetime import datetime, timedelta

import pytest
from web_helpers import NOW, make_offer, shows, tr

from tor_finder.core.models import Finding
from tor_finder.i18n import LANGUAGES

LANGS = sorted(LANGUAGES)
BOOK = 'href="https://example.test/book"'


def two_findings(env):
    """d1 stays available, d2 is found and then taken."""
    env.seed()
    env.provider.results["1"] = [make_offer(doctor_id="d1"), make_offer(doctor_id="d2")]
    env.client.post("/watches/1/run")
    env.provider.results["1"] = [make_offer(doctor_id="d1")]
    env.client.post("/watches/1/run")
    with env.sf() as s:  # d2 disappeared a while ago
        gone = s.query(Finding).filter_by(doctor_id="d2").one()
        gone.gone_at = datetime(2026, 11, 22, 11, 30)
        s.commit()


def test_dashboard_lists_only_open_findings_with_the_last_confirmed_time(env):
    two_findings(env)
    page = env.client.get("/").text
    assert shows(page, "dash.findings_open") and shows(page, "dash.findings_note")
    assert page.count(BOOK) == 1 and "12:00" in page
    assert shows(page, "findings.last_confirmed")
    assert 'class="badge gone"' not in page


def test_last_confirmed_shows_the_date_when_it_is_not_today(env):
    env.seed()
    env.provider.results["1"] = [make_offer()]
    env.client.post("/watches/1/run")
    with env.sf() as s:
        s.query(Finding).one().last_seen_at = NOW - timedelta(days=2, hours=1)
        s.commit()
    assert "20.11 11:00" in env.client.get("/findings").text


@pytest.mark.parametrize("lang", LANGS)
def test_findings_page_filters_with_counts(env, lang):
    two_findings(env)
    env.client.cookies.set("lang", lang)
    default = env.client.get("/findings").text
    for key, count in (("findings.filter_open", 1), ("findings.filter_gone", 1),
                       ("findings.filter_all", 2)):  # fmt: skip
        assert shows(default, key, lang, count=count), key
    for state in ("open", "gone", "all"):
        assert f'href="/findings?state={state}"' in default
    assert 'href="/findings?state=open" aria-current="page"' in default
    assert default.count(BOOK) == 1 and 'class="badge gone"' not in default

    gone = env.client.get("/findings?state=gone").text
    assert 'class="badge gone"' in gone and shows(gone, "findings.gone_at", lang)
    assert BOOK not in gone and '<tr class="gone">' in gone
    assert '<bdi dir="ltr">22.11.2026 11:30</bdi>' in gone
    assert 'href="/findings?state=gone" aria-current="page"' in gone

    everything = env.client.get("/findings?state=all").text
    assert everything.count(BOOK) == 1 and everything.count('<tr class="gone">') == 1
    assert everything.index('<tr class="">') < everything.index('<tr class="gone">')


def test_unknown_filter_falls_back_to_available(env):
    two_findings(env)
    page = env.client.get("/findings?state=%3Cscript%3E").text
    assert "<script>" not in page and 'href="/findings?state=open" aria-current="page"' in page


def test_gone_rows_have_no_extra_slots_but_open_rows_label_their_snapshot(env):
    env.seed_hybrid()
    env.detail.slots = (datetime(2026, 12, 1, 9, 5), datetime(2026, 12, 2, 11, 0))
    env.provider.results["1"] = [make_offer()]
    env.client.post("/watches/1/run")
    page = env.client.get("/findings").text
    assert "<details" in page and shows(page, "findings.slots_read_at")
    assert '<bdi dir="ltr">22.11.2026 12:00</bdi>' in page  # when the portal was read
    env.provider.results["1"] = []
    env.client.post("/watches/1/run")
    assert "<details" not in env.client.get("/findings?state=all").text
    assert BOOK not in env.client.get("/findings?state=all").text


@pytest.mark.parametrize("lang", LANGS)
def test_gone_rows_in_card_layout_keep_labels_and_hide_the_booking_cell(env, lang):
    two_findings(env)
    env.client.cookies.set("lang", lang)
    page = env.client.get("/findings?state=gone").text
    assert f'data-label="{tr("col.link", lang)}"' in page
    row = re.search(r'<tr class="gone">.*?</tr>', page, re.DOTALL).group(0)
    assert "<a " not in row and f'data-label="{tr("col.slot", lang)}"' in row


def test_new_keys_are_used_by_the_templates_and_exist_in_all_languages():
    from test_web_i18n import catalogue

    keys = ("dash.findings_open", "dash.findings_note", "findings.taken", "findings.gone_at",
            "findings.last_confirmed", "findings.slots_read_at", "findings.filter_open",
            "findings.filter_gone", "findings.filter_all", "findings.filter_aria")  # fmt: skip
    for lang in LANGS:
        assert all(k in catalogue(lang) for k in keys)
    assert "dash.recent_findings" not in catalogue("en")
