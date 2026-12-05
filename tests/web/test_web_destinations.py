"""Destinations and Telegram linking on the profile page."""

import re

import pytest
from test_web_i18n import catalogue
from web_helpers import WebEnv, shows, tr

from tor_finder.i18n import LANGUAGES

LANGS = sorted(LANGUAGES)


def start(env, profile_id=1):
    """Press "Connect Telegram" and return the code shown on the page."""
    r = env.client.post(f"/profiles/{profile_id}/telegram/connect")
    assert r.status_code == 303 and r.headers["location"] == "/profiles?notice=tg_pending&profile=1"
    page = env.client.get("/profiles").text
    code = re.search(r"/start ([A-Za-z0-9_-]{20,})", page).group(1)
    return code, page


def test_connect_telegram_shows_link_and_code_then_links_the_chat(env, caplog):
    caplog.set_level("DEBUG")
    env.service.create_profile("Dana")
    r = env.client.post("/profiles/1/telegram/connect")
    assert r.status_code == 303 and "start=" not in r.headers["location"]  # no code in the URL
    page = env.client.get("/profiles")
    assert page.headers["cache-control"] == "no-store"
    code = re.search(r"/start ([A-Za-z0-9_-]+)", page.text).group(1)
    assert f'href="https://t.me/torbot?start={code}"' in page.text
    assert shows(page.text, "profiles.tg_steps", bot="torbot") and "<script>" in page.text
    assert env.client.get("/profiles/1/telegram/status").json() == {
        "pending": True, "linked": False, "conflict": False}  # fmt: skip

    env.telegram.updates = [
        {"update_id": 1, "message": {"text": f"/start {code}", "chat": {"id": 777}}}
    ]
    import asyncio

    assert asyncio.run(env.linker.poll_once()) == 1
    assert env.client.get("/profiles/1/telegram/status").json() == {
        "pending": False, "linked": True, "conflict": False}  # fmt: skip
    channel = env.service.list_channels(1)[0]
    assert (channel.kind, channel.target, channel.enabled) == ("telegram", "777", True)
    page = env.client.get("/profiles").text
    assert shows(page, "profiles.tg_connected") and '<bdi dir="ltr">777</bdi>' in page
    assert code not in page and code not in caplog.text and "/start" not in caplog.text
    assert "telegram linked for profile 1" in caplog.text
    assert env.telegram.sent and env.telegram.sent[0][0] == "777"


@pytest.mark.parametrize("lang", LANGS)
def test_pending_box_in_every_language_has_no_raw_keys(env, lang):
    env.service.create_profile("Dana")
    env.client.cookies.set("lang", lang)
    env.client.post("/profiles/1/telegram/connect")
    page = env.client.get("/profiles").text
    for key in ("profiles.tg_or_type", "profiles.dest_none", "btn.tg_new_link", "btn.dest_add"):
        assert shows(page, key, lang), key
    assert shows(page, "profiles.tg_valid_until", lang) and "15.11" not in page
    assert "22.11.2026 12:15" in page  # valid until now + 15 minutes
    for key in catalogue("en"):
        assert key not in page, key


def test_the_language_of_the_link_is_the_confirmation_language(env):
    env.service.create_profile("Dana")
    env.client.cookies.set("lang", "ru")
    code, _ = start(env)
    env.telegram.updates = [
        {"update_id": 1, "message": {"text": f"/start {code}", "chat": {"id": 5}}}
    ]
    import asyncio

    asyncio.run(env.linker.poll_once())
    from tor_finder.i18n import translate

    assert env.telegram.sent[0][1].subject == translate(
        "notify", "ru", "tg_linked_subject", profile="Dana"
    )
    assert env.service.list_channels(1)[0].language == "ru"


def test_telegram_not_configured_shows_a_one_line_explanation_instead(tmp_path):
    env = WebEnv(tmp_path, with_telegram=False)
    env.service.create_profile("Dana")
    page = env.client.get("/profiles").text
    assert shows(page, "profiles.tg_unconfigured") and "/telegram/connect" not in page
    r = env.client.post("/profiles/1/telegram/connect")
    assert r.status_code == 400 and shows(r.text, "error.tg_unconfigured")
    assert env.client.get("/profiles/1/telegram/status").json()["pending"] is False


def test_get_me_failure_is_a_localized_error_and_leaves_nothing_pending(env):
    from tor_finder.contracts import NotifierError

    env.service.create_profile("Dana")
    env.telegram.me_error = NotifierError("Telegram request failed: ConnectError")
    r = env.client.post("/profiles/1/telegram/connect")
    assert r.status_code == 400 and shows(r.text, "error.tg_unavailable")
    assert env.linker.pending_count() == 0


@pytest.mark.parametrize("lang", LANGS)
def test_a_webhook_conflict_is_explained(env, lang):
    env.service.create_profile("Dana")
    env.client.cookies.set("lang", lang)
    env.client.post("/profiles/1/telegram/connect")
    env.telegram.get_updates_error = None
    env.linker.conflict = True
    page = env.client.get("/profiles").text
    assert shows(page, "profiles.tg_conflict", lang) and 'role="alert"' in page
    assert env.client.get("/profiles/1/telegram/status").json()["conflict"] is True


def test_status_endpoint_for_an_unknown_profile_is_404(env):
    assert env.client.get("/profiles/9/telegram/status").status_code == 404
    assert env.client.post("/profiles/9/telegram/connect").status_code == 404


def test_dashboard_and_watch_form_count_enabled_destinations_and_warn_about_none(env):
    profile, _, watch = env.seed()  # one enabled telegram destination
    env.service.create_channel(profile.id, "email", "a@b.test")
    off = env.service.create_channel(profile.id, "email", "off@b.test")
    env.service.set_channel_enabled(off.id, False)
    assert shows(env.client.get("/").text, "dash.dest_count", count=2)
    assert shows(env.client.get(f"/watches/{watch.id}/edit").text, "form.dest_count", count=2)
    assert shows(env.client.get("/watches").text, "col.destinations")

    bare = env.service.create_profile("Bare")
    env.client.post(
        "/watches",
        data={
            "profile_id": str(bare.id),
            "specialty_code": "S1",
            "city": "1",
            "interval_minutes": "10",
        },
    )
    page = env.client.get("/").text
    assert shows(page, "dash.dest_none") and shows(page, "dash.dest_count", count=2)
    form = env.client.get("/watches/new").text
    hint = re.search(
        rf'<p class="small dest-hint bad" data-profile="{bare.id}"[^>]*>(.*?)</p>', form
    )
    assert hint and tr("form.dest_none") in hint.group(1).replace("&#39;", "'")
    assert "channel_id" not in form and 'name="channel' not in form  # no per-watch selection


@pytest.mark.parametrize("lang", LANGS)
def test_warning_texts_in_every_language(env, lang):
    env.service.create_profile("Bare")
    env.client.post(
        "/watches",
        data={"profile_id": "1", "specialty_code": "S1", "city": "1", "interval_minutes": "10"},
    )
    env.client.cookies.set("lang", lang)
    assert shows(env.client.get("/").text, "dash.dest_none", lang)
    assert shows(env.client.get("/watches").text, "dash.dest_none", lang)
    assert shows(env.client.get("/watches/1/edit").text, "form.dest_none", lang)


def test_profile_page_destination_markup_for_the_phone_layout(env):
    _, _, _ = env.seed()
    page = env.client.get("/profiles").text
    assert re.search(r'<section class="p-sec p-notify">.*<ul class="dests">', page, re.DOTALL)
    assert page.count("<details") >= 1  # add destination (+ set login when allowed)
    assert 'name="target"' in page and 'autocapitalize="none"' in page


def test_a_profile_deleted_through_the_web_takes_its_destinations_along(env):
    profile, _, _ = env.seed()
    env.client.post(f"/profiles/{profile.id}/delete")
    assert env.service.list_channels() == []


def test_no_unused_or_missing_destination_keys():
    for lang in LANGS:
        keys = catalogue(lang)
        for gone in (
            "nav.channels",
            "page.channels",
            "channels.heading",
            "form.channels_legend",
            "error.channel_invalid",
        ):
            assert gone not in keys
        for kept in (
            "channel.unconfigured",
            "channels.last_error",
            "channels.language_label",
            "btn.test_message",
        ):
            assert kept in keys
