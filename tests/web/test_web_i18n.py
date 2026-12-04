import json
import re
from datetime import datetime
from pathlib import Path

import pytest
from web_helpers import make_offer, shows, tr

from tor_finder import i18n
from tor_finder.core.messages import render_test_notification
from tor_finder.core.models import ChannelKind, Profile, Watch, WatchVisitType
from tor_finder.core.service import NotFoundError, ValidationError
from tor_finder.web import app as web_app

WEB = Path(web_app.__file__).parent
LOCALES = Path(i18n.__file__).parent / "locales" / "web"
LANGS = sorted(i18n.LANGUAGES)
PLACEHOLDER = re.compile(r"\{(\w+)\}")


def catalogue(lang: str) -> dict[str, str]:
    return json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))


def test_every_language_has_a_catalogue():
    for lang in LANGS:
        assert (LOCALES / f"{lang}.json").exists(), lang
    assert {"en", "he", "ru"} <= set(LANGS)


@pytest.mark.parametrize("lang", [lang for lang in LANGS if lang != "en"])
def test_catalogue_keys_match_english(lang):
    en, other = catalogue("en"), catalogue(lang)
    assert set(en) - set(other) == set(), f"missing in {lang}"
    assert set(other) - set(en) == set(), f"extra in {lang}"
    for key, text in other.items():
        assert text.strip(), f"empty {lang}:{key}"
        assert set(PLACEHOLDER.findall(text)) == set(PLACEHOLDER.findall(en[key])), (lang, key)


def referenced_keys() -> set[str]:
    keys: set[str] = set()
    for template in (WEB / "templates").glob("*.html"):
        keys |= set(re.findall(r"\bt\('([a-z_.]+)'", template.read_text(encoding="utf-8")))
    source = (WEB / "app.py").read_text(encoding="utf-8")
    keys |= set(re.findall(r'"((?:error|svc)\.[a-z_]+)"', source))
    keys.discard("error.html")  # a template name, not a key
    keys |= {k for _, k in re.findall(r'\(re\.compile\((.*?)\), "([a-z_.]+)"\)', source)}
    keys |= {f"notice.{k}" for k in web_app.NOTICE_KEYS}
    return keys


def test_templates_reference_only_known_keys():
    en = catalogue("en")
    keys = referenced_keys()
    assert len(keys) > 50  # the scan really found something
    dynamic = {k for k in keys if k.endswith(".")}  # 'kind.' ~ value, 'visit.' ~ value
    assert dynamic == {"kind.", "visit."}
    missing = sorted(k for k in keys - dynamic if k not in en)
    assert missing == []
    for kind in ChannelKind:
        assert f"kind.{kind.value}" in en
    for visit in WatchVisitType:
        assert f"visit.{visit.value}" in en
    assert "visit.clinic" in en and "visit.remote" in en


def test_no_unused_catalogue_keys_typos():
    # Keys used only through dynamic prefixes are fine; everything else must be referenced.
    used = referenced_keys()
    prefixes = ("kind.", "visit.")
    unused = [k for k in catalogue("en") if k not in used and not k.startswith(prefixes)]
    assert unused == []


def seeded(env):
    env.seed()
    env.provider.results["1"] = [make_offer()]
    env.client.post("/watches/1/run")
    env.service.create_channel(1, "email", "a@b.test", language="he")
    # A hybrid watch with member slots, a detail error and a blocked member login.
    env.seed_hybrid()
    env.detail.slots = (datetime(2026, 12, 1, 9, 5), datetime(2026, 12, 2, 11, 0))
    env.provider.results["1"] = [make_offer(doctor_id="d7")]
    env.client.post("/watches/2/run")
    with env.sf() as s:
        profile = s.get(Profile, 2)
        profile.member_login_blocked, profile.member_last_error = True, "ProviderAuthError: x"
        watch = s.get(Watch, 2)
        watch.detail_last_error, watch.detail_fail_count = "ProviderError: down", 2
        s.commit()


PAGES = ["/", "/watches", "/watches/new", "/watches/1/edit", "/profiles", "/findings"]


@pytest.mark.parametrize("lang", LANGS)
def test_pages_render_in_every_language(env, lang):
    seeded(env)
    env.client.cookies.set("lang", lang)
    keys = list(catalogue("en"))
    for path in PAGES:
        r = env.client.get(path)
        assert r.status_code == 200, path
        assert f'<html lang="{lang}" dir="{i18n.text_direction(lang)}">' in r.text, path
        assert not PLACEHOLDER.search(
            re.sub(r"<script.*?</script>", "", r.text, flags=re.DOTALL)
        ), path
        for key in keys:
            assert key not in r.text, (path, key)  # a raw key would mean a missing translation
    page = env.client.get("/")
    assert shows(page.text, "dash.heading", lang)
    assert shows(page.text, "nav.profiles", lang)


def test_hebrew_is_rtl_and_others_ltr(env):
    for lang, direction in (("he", "rtl"), ("en", "ltr"), ("ru", "ltr")):
        env.client.cookies.set("lang", lang)
        assert f'dir="{direction}"' in env.client.get("/").text


def test_amounts_dates_and_urls_are_isolated(env):
    seeded(env)
    env.client.cookies.set("lang", "he")
    page = env.client.get("/findings").text
    assert '<bdi dir="ltr">01.12.2026 09:05</bdi>' in page
    assert 'dir="auto"' in page
    assert '<bdi dir="ltr">a@b.test</bdi>' in env.client.get("/profiles").text


def test_language_from_cookie_accept_language_and_default(env):
    c = env.client
    assert 'lang="en"' in c.get("/").text  # no cookie, no header
    assert 'lang="he"' in c.get("/", headers={"Accept-Language": "he-IL,he;q=0.9,en;q=0.5"}).text
    assert (
        'lang="ru"' in c.get("/", headers={"Accept-Language": "fr;q=1.0, ru;q=0.4, en;q=0.2"}).text
    )
    assert 'lang="ru"' in c.get("/", headers={"Accept-Language": "en;q=0.2, ru;q=0.8"}).text
    assert 'lang="en"' in c.get("/", headers={"Accept-Language": "fr-FR, de;q=0.5"}).text
    assert 'lang="en"' in c.get("/", headers={"Accept-Language": "garbage;;q=x,,*"}).text
    c.cookies.set("lang", "ru")  # cookie wins over the header
    assert 'lang="ru"' in c.get("/", headers={"Accept-Language": "he"}).text
    c.cookies.set("lang", "xx")  # unknown cookie value falls back to the header / default
    assert 'lang="he"' in c.get("/", headers={"Accept-Language": "he"}).text
    assert 'lang="en"' in c.get("/").text


def test_language_switch_sets_cookie_and_redirects_back(env):
    r = env.client.post("/language", data={"lang": "he", "next": "/profiles"})
    assert r.status_code == 303 and r.headers["location"] == "/profiles"
    cookie = r.headers["set-cookie"].lower()
    assert "lang=he" in cookie and "samesite=lax" in cookie and "max-age=" in cookie
    assert int(re.search(r"max-age=(\d+)", cookie).group(1)) >= 30 * 24 * 3600
    page = env.client.get("/profiles")  # the TestClient keeps the cookie
    assert 'dir="rtl"' in page.text


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.test/",
        "//evil.test",
        "/\\evil.test",
        "javascript:alert(1)",
        "evil",
        "",
        "/a\nb",
    ],
)
def test_language_switch_rejects_external_redirect(env, target):
    r = env.client.post("/language", data={"lang": "ru", "next": target})
    assert r.status_code == 303 and r.headers["location"] == "/"


def test_language_switch_ignores_unknown_language(env):
    r = env.client.post("/language", data={"lang": "klingon", "next": "/"})
    assert r.status_code == 303 and "set-cookie" not in r.headers


def test_switcher_lists_every_language_by_native_name(env):
    page = env.client.get("/").text
    for code, native in i18n.LANGUAGES.items():
        assert f'value="{code}"' in page and native in page


def test_switcher_return_target_is_a_get_page_after_a_post_error(env):
    r = env.client.post("/profiles", data={"name": " "})
    assert r.status_code == 400 and 'name="next" value="/profiles"' in r.text


def test_is_local_path():
    assert web_app.is_local_path("/watches") and web_app.is_local_path("/")
    assert not any(web_app.is_local_path(x) for x in ("//h", "http://h", "/\\h", None, ""))


def test_validation_messages_follow_language(env):
    env.service.create_profile("Dana")
    for lang in LANGS:
        env.client.cookies.set("lang", lang)
        r = env.client.post(
            "/watches",
            data={"profile_id": "1", "specialty_code": "S1", "city": "1", "interval_minutes": "0"},
        )
        assert r.status_code == 400 and shows(r.text, "error.interval_min", lang, min=1)


def test_service_errors_are_mapped_with_raw_text_as_last_resort():
    for lang in LANGS:

        def t(key, /, _lang=lang, **params):
            return tr(key, _lang, **params)

        mapped = web_app.service_error_text(ValidationError("at least one city is required"), t)
        assert mapped == tr("svc.city_required", lang)
        gone = web_app.service_error_text(NotFoundError("Profile 9 not found"), t)
        assert gone == tr("svc.not_found", lang)
        bad_language = web_app.service_error_text(ValidationError("unknown language 'xx'"), t)
        assert bad_language == tr("error.language_invalid", lang)
        odd = web_app.service_error_text(ValidationError("something odd"), t)
        assert odd == tr("error.generic", lang, detail="something odd") and "something odd" in odd


def test_destination_language_saved_listed_and_used_by_test_button(env):
    env.service.create_profile("Dana")
    r = env.client.post(
        "/profiles/1/channels", data={"kind": "telegram", "target": "555", "language": "he"}
    )
    assert r.status_code == 303
    channel = env.service.list_channels()[0]
    assert channel.language == "he" and channel.profile_id == 1
    assert i18n.LANGUAGES["he"] in env.client.get("/profiles").text
    env.client.post(f"/profiles/1/channels/{channel.id}/test")
    assert len(env.telegram.sent) == 1
    target, note = env.telegram.sent[0]
    assert target == "555" and note == render_test_notification("he")
    assert note != render_test_notification("en")


def test_destination_form_defaults_to_interface_language_and_validates(env):
    env.service.create_profile("Dana")
    page = env.client.get("/profiles", headers={"Accept-Language": "he"}).text
    assert re.search(r'<option value="he" lang="he"\s+selected', page)
    r = env.client.post(
        "/profiles/1/channels", data={"kind": "telegram", "target": "1", "language": "xx"}
    )
    assert r.status_code == 400 and shows(r.text, "error.language_invalid")
    assert env.service.list_channels() == []


def test_toggle_keeps_destination_language(env):
    profile = env.service.create_profile("Dana")
    ch = env.service.create_channel(profile.id, "telegram", "1", language="ru")
    env.client.post(f"/profiles/{profile.id}/channels/{ch.id}/toggle", data={"enabled": "0"})
    got = env.service.get_channel(ch.id)
    assert got.language == "ru" and got.enabled is False
