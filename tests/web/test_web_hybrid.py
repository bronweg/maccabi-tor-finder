"""Web layer of hybrid mode: forms, pages and routes, in every language."""

import re
from datetime import datetime

import pytest
from web_helpers import make_offer, shows, tr

from tor_finder.core.models import Profile, Watch
from tor_finder.i18n import LANGUAGES

LANGS = sorted(LANGUAGES)


def profile_with_secret(env, name="Dana", secret="member_dana"):
    env.secret(secret)
    return env.service.create_profile(name, secret)


def block(env, profile_id=1, error="ProviderAuthError: login rejected"):
    with env.sf() as s:
        profile = s.get(Profile, profile_id)
        profile.member_login_blocked, profile.member_last_error = True, error
        s.commit()


def watch_form(env, profile, **extra):
    data = {
        "profile_id": str(profile.id),
        "specialty_code": "S1",
        "city": "1",
        "interval_minutes": "10",
        "enabled": "on",
        **extra,
    }
    return env.client.post("/watches", data=data)


@pytest.mark.parametrize("lang", LANGS)
def test_watch_form_offers_both_modes_with_explanations(env, lang):
    _, _, watch = env.seed_hybrid()
    env.client.cookies.set("lang", lang)
    page = env.client.get(f"/watches/{watch.id}/edit").text
    assert 'name="provider" value="public"' in page and 'name="provider" value="hybrid"' in page
    for key in ("form.mode_legend", "form.mode_public_help", "form.mode_hybrid_help"):
        assert shows(page, key, lang), key
    hybrid = re.search(r'<input type="radio" name="provider" value="hybrid"[^>]*>', page).group(0)
    assert "disabled" not in hybrid
    assert 'id="hybrid-unavailable" hidden' in page and 'id="hybrid-no-secret" hidden' in page


@pytest.mark.parametrize("lang", LANGS)
def test_hybrid_is_disabled_without_a_provider(env_plain, lang):
    profile_with_secret(env_plain, "Dana", "member_dana")
    env_plain.client.cookies.set("lang", lang)
    page = env_plain.client.get("/watches/new").text
    hybrid = re.search(r'<input type="radio" name="provider" value="hybrid"[^>]*>', page).group(0)
    assert "disabled" in hybrid
    assert shows(page, "form.hybrid_unavailable", lang)
    assert not re.search(r'id="hybrid-unavailable" hidden', page)


@pytest.mark.parametrize("lang", LANGS)
def test_hybrid_is_disabled_for_a_profile_without_a_secret(env, lang):
    profile = env.service.create_profile("Dana")
    env.client.cookies.set("lang", lang)
    # Pre-selected through a failed submit, which re-renders the form with the profile chosen.
    r = watch_form(env, profile, provider="hybrid")
    assert r.status_code == 400 and shows(r.text, "svc.hybrid_no_secret", lang)
    hybrid = re.search(r'<input type="radio" name="provider" value="hybrid"[^>]*>', r.text).group(0)
    assert "disabled" in hybrid
    assert shows(r.text, "form.hybrid_no_secret", lang)
    assert not re.search(r'id="hybrid-no-secret" hidden', r.text)
    assert 'data-secret="0"' in r.text and env.service.list_watches() == []


def test_new_watch_form_waits_for_a_profile_before_enabling_hybrid(env):
    profile_with_secret(env, "Dana", "member_dana")
    page = env.client.get("/watches/new").text
    hybrid = re.search(r'<input type="radio" name="provider" value="hybrid"[^>]*>', page).group(0)
    assert "disabled" in hybrid and shows(page, "form.hybrid_no_secret")
    assert re.search(r'name="provider" value="public"[^>]*checked', page)


def test_profile_options_tell_the_script_which_profiles_have_a_secret(env):
    profile_with_secret(env, "With", "member_a")
    env.service.create_profile("Without")
    page = env.client.get("/watches/new").text
    assert 'data-secret="1"' in page and 'data-secret="0"' in page and "syncMode" in page


def test_create_and_edit_a_hybrid_watch(env):
    profile, _, watch = env.seed_hybrid()
    assert watch.provider == "hybrid"
    edit = env.client.get(f"/watches/{watch.id}/edit").text
    assert re.search(r'name="provider" value="hybrid" id="mode-hybrid" checked', edit)
    r = env.client.post(
        f"/watches/{watch.id}",
        data={"profile_id": str(profile.id), "specialty_code": "S1", "city": "1",
              "interval_minutes": "10", "provider": "public"},
    )  # fmt: skip
    assert r.status_code == 303 and env.service.get_watch(watch.id).provider == "public"
    assert tr("mode.public") in env.client.get("/watches").text


def test_unknown_mode_is_rejected(env):
    profile = profile_with_secret(env, "Dana", "member_dana")
    r = watch_form(env, profile, provider="member")
    assert r.status_code == 400 and shows(r.text, "svc.unknown_provider")


def test_hybrid_without_provider_is_rejected_by_the_server_too(env_plain):
    profile = profile_with_secret(env_plain, "Dana", "member_dana")
    r = watch_form(env_plain, profile, provider="hybrid")
    assert r.status_code == 400 and shows(r.text, "svc.hybrid_unavailable")
    assert env_plain.service.list_watches() == []


def test_missing_mode_field_means_public(env):
    profile = env.service.create_profile("Dana")
    assert watch_form(env, profile).status_code == 303
    assert env.service.list_watches()[0].provider == "public"


def test_a_provider_error_quoting_the_secret_name_is_masked(env):
    from tor_finder.contracts import ProviderAuthError

    env.seed_hybrid(secret="typed-by-mistake")
    env.provider.results["1"] = [make_offer()]
    env.detail.error = ProviderAuthError("credentials 'typed-by-mistake' not found")

    # FakeDetailProvider of the web helpers returns slots; make it raise instead
    async def boom(ref, offer):
        raise env.detail.error

    env.detail.fetch_slots = boom
    env.client.post("/watches/1/run")
    profile = env.service.get_profile(1)
    assert profile.member_login_blocked and "typed-by-mistake" not in profile.member_last_error
    assert "***" in profile.member_last_error
    assert "typed-by-mistake" not in env.service.get_watch(1).detail_last_error
    assert "typed-by-mistake" not in env.client.get("/profiles").text.replace(
        'value="typed-by-mistake"', ""
    )
    assert "typed-by-mistake" not in env.client.get("/").text


def test_startup_cleanup_clears_bad_names_and_switches_hybrid_to_public(env, caplog):
    profile, _, watch = env.seed_hybrid(secret="good-one")
    typed = "Sup3rS3cret9"
    with env.sf() as s:  # a value typed earlier, before the check existed
        from tor_finder.core.models import Profile

        bad = Profile(name="Bad", credentials_secret=typed, member_login_blocked=True,
                      member_last_error=f"quoted {typed}")  # fmt: skip
        s.add(bad)
        s.commit()
        bad_id = bad.id
    caplog.set_level("WARNING")
    bad_watch = env.service.create_watch(
        __import__("tor_finder.core.service", fromlist=["WatchData"]).WatchData(
            profile_id=profile.id,
            specialty_code="S1",
            specialty_name="x",
            cities=[__import__("web_helpers").CITIES[0]],
            provider="public",
        )
    )
    with env.sf() as s:
        from tor_finder.core.models import Watch

        s.get(Watch, bad_watch.id).profile_id = bad_id
        s.get(Watch, bad_watch.id).provider = "hybrid"
        s.commit()
    assert env.service.clear_invalid_credentials() == [bad_id]
    after = env.service.get_profile(bad_id)
    assert after.credentials_secret is None and not after.member_login_blocked
    assert after.member_last_error is None
    assert env.service.get_watch(bad_watch.id).provider == "public"
    assert env.service.get_profile(profile.id).credentials_secret == "good-one"
    assert env.service.get_watch(watch.id).provider == "hybrid"  # valid profile untouched
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1 and str(bad_id) in warnings[0].getMessage()
    assert typed not in caplog.text
    assert env.service.clear_invalid_credentials() == []


@pytest.mark.parametrize("lang", LANGS)
def test_blocked_member_login_is_shown_with_error_and_reset_button(env, lang):
    profile_with_secret(env, "Dana", "member_dana")
    env.client.cookies.set("lang", lang)
    page = env.client.get("/profiles").text
    assert "/member/reset" not in page and not shows(page, "profiles.member_blocked", lang)
    block(env)
    page = env.client.get("/profiles").text
    assert (
        shows(page, "profiles.member_blocked", lang) and "ProviderAuthError: login rejected" in page
    )
    assert 'action="/profiles/1/member/reset"' in page and shows(page, "btn.reset_member", lang)


def test_member_reset_route_unblocks_and_calls_the_provider(env):
    profile_with_secret(env, "Dana", "member_dana")
    block(env)
    r = env.client.post("/profiles/1/member/reset")
    assert r.status_code == 303 and "member_reset" in r.headers["location"]
    profile = env.service.get_profile(1)
    assert profile.member_login_blocked is False and profile.member_last_error is None
    assert env.detail.resets == ["member_dana"]
    assert shows(env.client.get(r.headers["location"]).text, "notice.member_reset")
    assert env.client.post("/profiles/99/member/reset").status_code == 404


@pytest.mark.parametrize("lang", LANGS)
def test_dashboard_shows_mode_and_detail_error(env, lang):
    _, _, watch = env.seed_hybrid()
    env.client.cookies.set("lang", lang)
    page = env.client.get("/").text
    assert tr("mode.hybrid", lang) in page
    assert not shows(page, "dash.detail_error", lang)  # nothing to report yet
    with env.sf() as s:
        w = s.get(Watch, watch.id)
        w.detail_last_error, w.detail_fail_count = "ProviderBlockedError: challenge", 3
        s.commit()
    block(env)
    page = env.client.get("/").text
    assert shows(page, "dash.detail_error", lang) and "ProviderBlockedError: challenge" in page
    assert shows(page, "dash.detail_failures", lang, count=3)
    assert shows(page, "dash.member_blocked", lang)
    assert shows(page, "status.ok", lang) and not shows(page, "status.failing", lang)


def test_public_watches_show_the_public_mode_and_no_detail_lines(env):
    env.seed()
    page = env.client.get("/").text
    assert tr("mode.public") in page and not shows(page, "dash.detail_error")


@pytest.mark.parametrize("lang", LANGS)
def test_findings_page_collapses_the_extra_slots(env, lang):
    env.seed_hybrid()
    env.detail.slots = (
        datetime(2026, 12, 1, 9, 5),
        datetime(2026, 12, 1, 14, 0),
        datetime(2026, 12, 3, 8, 30),
    )
    env.provider.results["1"] = [make_offer()]
    assert env.client.post("/watches/1/run").status_code == 303
    env.client.cookies.set("lang", lang)
    page = env.client.get("/findings").text
    assert "<details" in page and "<details open" not in page  # collapsed by default
    assert shows(page, "findings.more_slots", lang, count=2)
    assert '<bdi dir="ltr">01.12.2026: 14:00</bdi>' in page
    assert '<bdi dir="ltr">03.12.2026: 08:30</bdi>' in page
    assert '<bdi dir="ltr">01.12.2026 09:05</bdi>' in page  # the decisive slot as before
    assert env.detail.calls == [("member_dana", "d1")]


def test_public_findings_have_no_details_element(env):
    env.seed()
    env.provider.results["1"] = [make_offer()]
    env.client.post("/watches/1/run")
    assert "<details" not in env.client.get("/findings").text


def test_stylesheet_uses_logical_properties_only_for_the_new_rules():
    from tor_finder.web import app as web_app

    css = (web_app.BASE_DIR / "static" / "style.css").read_text(encoding="utf-8")
    assert not re.search(
        r"(margin|padding)-(left|right)|\b(left|right)\s*:|text-align:\s*(left|right)", css
    )
