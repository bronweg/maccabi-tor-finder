"""Markup checks for the collapsible profile sections and the button rules."""

import json
import re

import pytest
from test_web_i18n import catalogue
from web_helpers import shows, tr

from tor_finder.core.models import Profile
from tor_finder.i18n import LANGUAGES
from tor_finder.web import app as web_app

LANGS = sorted(LANGUAGES)
CSS = (web_app.BASE_DIR / "static" / "style.css").read_text(encoding="utf-8")
SUMMARY_KEYS = [
    "profiles.sum_login_set",
    "profiles.sum_login_none",
    "profiles.sum_login_blocked",
    "profiles.sum_login_missing",
    "profiles.sum_notify_count",
    "profiles.sum_notify_none",
]


def sections(page: str) -> dict[int, str]:
    """Profile id -> the section's markup, from its opening tag to the next section."""
    parts = re.split(r'(?=<details class="profile")', page)[1:]
    return {int(re.search(r'data-profile="(\d+)"', p).group(1)): p for p in parts}


def is_open(section: str) -> bool:
    return " open" in re.match(r"<details[^>]*>", section).group(0)


def is_forced(section: str) -> bool:
    return "data-force-open" in re.match(r"<details[^>]*>", section).group(0)


def summary_of(section: str) -> str:
    return re.search(r"<summary class=\"p-sum\">.*?</summary>", section, re.DOTALL).group(0)


def open_states(page: str) -> dict[int, bool]:
    return {pid: is_open(s) for pid, s in sections(page).items()}


def block_login(env, profile_id: int) -> None:
    with env.sf() as s:
        profile = s.get(Profile, profile_id)
        profile.member_login_blocked, profile.member_last_error = True, "ProviderAuthError: x"
        s.commit()


def test_several_profiles_start_collapsed(env):
    for name in ("Dana", "Eli", "Noa"):
        env.service.create_profile(name)
    page = env.client.get("/profiles").text
    assert open_states(page) == {1: False, 2: False, 3: False}
    assert not any(is_forced(s) for s in sections(page).values())


def test_a_single_profile_starts_expanded(env):
    env.service.create_profile("Dana")
    page = env.client.get("/profiles").text
    assert open_states(page) == {1: True}
    assert not is_forced(sections(page)[1])  # a default, so the remembered choice may override it


def test_native_details_summary_and_no_table(env):
    env.service.create_profile("Dana")
    env.service.create_profile("Eli")
    page = env.client.get("/profiles").text
    assert "<table" not in page
    for section in sections(page).values():
        assert section.count('<summary class="p-sum">') == 1
        assert 'aria-hidden="true"' in summary_of(section)  # the marker is decoration only


def test_new_profile_form_stays_outside_the_sections(env):
    env.service.create_profile("Dana")
    env.service.create_profile("Eli")
    page = env.client.get("/profiles").text
    last_section_end = page.rindex("</details>")
    form = page.index('<form method="post" action="/profiles" class="stack">')
    assert form > last_section_end


def test_a_notice_about_a_profile_expands_only_that_profile(env):
    for name in ("Dana", "Eli", "Noa"):
        env.service.create_profile(name)
    page = env.client.get("/profiles?notice=profile_saved&profile=2").text
    assert open_states(page) == {1: False, 2: True, 3: False}
    assert is_forced(sections(page)[2])


def test_the_profile_parameter_is_ignored_without_a_notice_or_when_malformed(env):
    for name in ("Dana", "Eli"):
        env.service.create_profile(name)
    for query in (
        "profile=2",
        "notice=profile_saved&profile=abc",
        "notice=profile_saved&profile=%EF%BC%92",
        "notice=bogus&profile=2",
        "notice=profile_saved&profile=99",
    ):
        page = env.client.get(f"/profiles?{query}").text
        assert open_states(page) == {1: False, 2: False}, query


def test_redirects_after_profile_actions_name_the_profile(env):
    env.service.create_profile("Dana")
    env.service.create_profile("Eli")
    channel = env.service.create_channel(2, "email", "a@b.test")
    posts = [
        ("/profiles/2", {"name": "Eli B"}, "profile_saved"),
        (f"/profiles/2/channels/{channel.id}/toggle", {"enabled": "0"}, "dest_disabled"),
        (f"/profiles/2/channels/{channel.id}/test", {}, "test_unconfigured"),
        (
            "/profiles/2/channels",
            {"kind": "email", "target": "c@d.test", "language": "en"},
            "dest_added",
        ),
        ("/profiles/2/member/reset", {}, "member_reset"),
        ("/profiles/2/telegram/connect", {}, "tg_pending"),
        (f"/profiles/2/channels/{channel.id}/delete", {}, "dest_removed"),
    ]
    for url, data, notice in posts:
        r = env.client.post(url, data=data)
        assert r.status_code == 303, url
        assert r.headers["location"] == f"/profiles?notice={notice}&profile=2", url
    created = env.client.post("/profiles", data={"name": "Noa"})
    assert created.headers["location"] == "/profiles?notice=profile_created&profile=3"
    deleted = env.client.post("/profiles/3/delete")
    assert deleted.headers["location"] == "/profiles?notice=profile_deleted"


def test_a_validation_error_expands_the_profile_it_concerns(env):
    for name in ("Dana", "Eli", "Noa"):
        env.service.create_profile(name)
    r = env.client.post("/profiles/2", data={"name": "   "})
    assert r.status_code == 400 and shows(r.text, "error.profile_name")
    assert open_states(r.text) == {1: False, 2: True, 3: False}
    r = env.client.post(
        "/profiles/3/channels", data={"kind": "email", "target": "nope", "language": "en"}
    )
    assert r.status_code == 400
    assert open_states(r.text) == {1: False, 2: False, 3: True}
    r = env.client.post("/profiles/1/credentials", data={"id_number": "1", "password": "x"})
    assert r.status_code == 403  # the credentials form is refused for this connection
    assert open_states(r.text) == {1: True, 2: False, 3: False}


def test_an_error_about_creating_a_profile_expands_nothing(env):
    for name in ("Dana", "Eli"):
        env.service.create_profile(name)
    r = env.client.post("/profiles", data={"name": " "})
    assert r.status_code == 400 and shows(r.text, "error.profile_name")
    assert open_states(r.text) == {1: False, 2: False}


def test_a_blocked_login_and_a_pending_telegram_link_keep_their_section_open(env):
    for name in ("Dana", "Eli", "Noa"):
        env.service.create_profile(name)
    block_login(env, 3)
    env.client.post("/profiles/1/telegram/connect")
    page = env.client.get("/profiles").text
    assert open_states(page) == {1: True, 2: False, 3: True}
    assert is_forced(sections(page)[1]) and is_forced(sections(page)[3])
    assert 'class="tg-pending"' in sections(page)[1]


def test_the_script_remembers_per_profile_and_never_fights_a_forced_section(env):
    env.service.create_profile("Dana")
    page = env.client.get("/profiles").text
    assert "localStorage" in page and "tor-finder:profile-open:" in page
    assert (
        "!d.hasAttribute('data-force-open')" in page
    )  # a remembered choice never overrides feedback
    assert "d.dataset.profile" in page  # keyed by profile id only
    # the page reload while a Telegram link is pending keeps the section the user works in
    env.client.post("/profiles/1/telegram/connect")
    page = env.client.get("/profiles").text
    assert "location.reload()" in page
    reload_part = page[page.index("clearInterval(timer)") :]
    assert reload_part.index("write(d.dataset.profile, d.open)") < reload_part.index(
        "location.reload()"
    )


@pytest.mark.parametrize("lang", LANGS)
def test_summary_shows_the_indicators_in_every_language(env, lang):
    env.secret("member_a")
    env.service.create_profile("Dana", "member_a")  # login set, one destination
    env.service.create_channel(1, "email", "a@b.test")
    env.service.create_profile("Eli")  # nothing: no login, no destination
    env.secret("member_c")
    env.service.create_profile("Noa", "member_c")
    (env.secrets_dir / "member_c").unlink()  # a secret name whose file is gone: file missing
    env.service.create_profile("Gil")
    block_login(env, 4)
    env.client.cookies.set("lang", lang)
    page = env.client.get("/profiles").text
    found = {pid: summary_of(s) for pid, s in sections(page).items()}
    assert shows(found[1], "profiles.sum_login_set", lang)
    assert (
        shows(found[1], "profiles.sum_notify_count", lang) and '<bdi dir="ltr">1</bdi>' in found[1]
    )
    assert shows(found[2], "profiles.sum_login_none", lang)
    assert shows(found[2], "profiles.sum_notify_none", lang) and "badge warn" in found[2]
    assert shows(found[3], "profiles.sum_login_missing", lang)
    assert shows(found[4], "profiles.sum_login_blocked", lang)
    for pid, name in {1: "Dana", 2: "Eli", 3: "Noa", 4: "Gil"}.items():
        assert f'<bdi dir="auto">{name}</bdi>' in found[pid]


def test_hebrew_name_is_isolated_in_the_summary(env):
    env.service.create_profile("דנה כהן")
    env.service.create_profile("Eli")
    env.client.cookies.set("lang", "he")
    page = env.client.get("/profiles").text
    assert '<bdi dir="auto">דנה כהן</bdi>' in summary_of(sections(page)[1])
    assert 'dir="rtl"' in page


@pytest.mark.parametrize("lang", LANGS)
def test_summary_catalogue_texts_exist_and_use_the_right_script(lang):
    texts = catalogue(lang)
    for key in SUMMARY_KEYS:
        assert texts[key].strip(), (lang, key)
        assert key in catalogue("en") and key in catalogue("he") and key in catalogue("ru")
        if lang == "he":
            assert re.search(r"[֐-׿]", texts[key]) and not re.search(r"[a-zA-Z]", texts[key])
        if lang == "ru":
            assert re.search(r"[Ѐ-ӿ]", texts[key])
        if lang == "en":
            assert not re.search(r"[֐-׿Ѐ-ӿ]", texts[key])
    assert tr("profiles.sum_notify_none", lang)


def test_russian_text_lives_only_in_the_russian_catalogue():
    cyrillic = re.compile(r"[Ѐ-ӿ]")
    for lang in ("en", "he"):
        assert not [k for k, v in catalogue(lang).items() if cyrillic.search(v)], lang
    assert json.loads(json.dumps(catalogue("ru")))


def phone_css() -> str:
    return CSS[CSS.index("@media (max-width: 700px)") :]


def test_buttons_never_break_a_label_and_never_shrink():
    rule = re.search(r"\nbutton, \.btn \{([^}]*)\}", CSS).group(1)
    assert "white-space:nowrap" in rule and "flex:none" in rule


def test_a_text_input_row_keeps_a_minimum_and_wraps_whole_controls():
    row = re.search(r"\nform\.inline \{([^}]*)\}", CSS).group(1)
    assert "flex-wrap:wrap" in row
    field = re.search(r"\nform\.inline input \{([^}]*)\}", CSS).group(1)
    assert "flex:1 1 10rem" in field and "min-inline-size:min(8rem, 100%)" in field


def test_profile_summary_is_a_44px_target_with_a_direction_neutral_marker():
    summary = re.search(r"details\.profile > summary\.p-sum \{([^}]*)\}", CSS).group(1)
    assert "min-block-size:44px" in summary and "cursor:pointer" in summary
    assert "list-style:none" in summary
    assert "::-webkit-details-marker" in CSS
    marker = re.search(r"\.p-sum \.chev \{([^}]*)\}", CSS).group(1)
    assert "clip-path:polygon(0 25%, 100% 25%, 50% 80%)" in marker  # symmetric: needs no RTL flip
    assert "details.profile[open] > summary .chev { transform:rotate(180deg); }" in CSS


def test_action_rows_fill_the_width_on_a_phone():
    phone = phone_css()
    assert ".actions button, .actions .btn { inline-size: 100%; }" in phone
