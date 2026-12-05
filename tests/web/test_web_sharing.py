"""Ownership and sharing through the pages, and the profile filter with its cookie."""

import re

import pytest
from access_world import DOCTORS, build_world, open_as
from fastapi.testclient import TestClient
from web_helpers import PROXY, WebEnv, forward_env, shows

LANGS = ["en", "he", "ru"]


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    return build_world(tmp_path_factory.mktemp("world"))


def section(page: str, profile_id: int) -> str:
    parts = re.split(r'(?=<details class="profile")', page)[1:]
    return next(p for p in parts if f'data-profile="{profile_id}"' in p[:200])


def option_values(markup: str) -> list[str]:
    return re.findall(r'<option value="([^"]+)">', markup)


# ----------------------------------------------------------------- the owner


def test_a_new_profile_belongs_to_the_user_who_created_it(tmp_path):
    env = forward_env(tmp_path)
    env.as_user("Carol")
    r = env.client.post("/profiles", data={"name": "Carol"})
    assert r.headers["location"] == "/profiles?notice=profile_created&profile=1"
    assert env.service.get_profile(1).owner == "carol"
    env.as_user("dave")
    assert "data-profile" not in env.client.get("/profiles").text  # not his


def test_a_first_visit_shows_a_friendly_empty_state_with_the_new_profile_form(tmp_path):
    env = forward_env(tmp_path)
    env.as_user("newcomer")
    for lang in LANGS:
        env.client.cookies.set("lang", lang)
        page = env.client.get("/profiles").text
        assert shows(page, "profiles.empty_mine", lang)
        assert 'action="/profiles" class="stack"' in page  # the new profile form
        home = env.client.get("/").text
        assert shows(home, "dash.no_profiles", lang) and "/watches/new" not in home


def test_only_an_administrator_sees_and_uses_the_owner_field(world, tmp_path):
    owner = open_as(tmp_path, world, "owner")
    assert 'name="owner"' not in owner.client.get("/profiles").text
    (tmp_path / "a").mkdir()
    admin = open_as(tmp_path / "a", world, "admin")
    page = admin.client.get("/profiles").text
    assert 'action="/profiles/4/owner"' in page and page.count('name="owner"') == 4
    r = admin.client.post("/profiles/4/owner", data={"owner": "  Dana "})
    assert r.headers["location"] == "/profiles?notice=owner_saved&profile=4"
    assert admin.service.get_profile(4).owner == "dana"
    bad = admin.client.post("/profiles/4/owner", data={"owner": "bad name"})
    assert bad.status_code == 400 and shows(bad.text, "error.user_invalid")
    assert admin.service.get_profile(4).owner == "dana"
    admin.client.post("/profiles/4/owner", data={"owner": ""})
    assert admin.service.get_profile(4).owner is None


# --------------------------------------------------------------- the sharing UI


def test_the_share_block_lists_users_candidates_and_free_text(world, tmp_path):
    env = open_as(tmp_path, world, "owner")
    block = section(env.client.get("/profiles").text, 1)
    assert shows(block, "share.heading") and '<bdi dir="ltr">vera</bdi>' in block
    assert 'action="/profiles/1/shares/delete"' in block
    assert 'list="share-users-1"' in block and 'name="username"' in block
    # suggestions: only people the viewer already shares with (never strangers such as bob)
    assert option_values(block[block.index("<datalist") :]) == []
    other = section(env.client.get("/profiles").text, 2)
    assert shows(other, "share.none")
    assert option_values(other[other.index("<datalist") :]) == ["vera"]
    assert "bob" not in env.client.get("/profiles").text.replace("Bobby", "")


def test_administrators_are_suggested_every_known_user(world, tmp_path):
    env = open_as(tmp_path, world, "admin")
    page = env.client.get("/profiles?show=all").text
    block = section(page, 4)
    assert option_values(block[block.index("<datalist") :]) == ["alice", "bob", "vera"]


def test_adding_and_removing_a_share(world, tmp_path):
    env = open_as(tmp_path, world, "owner")
    r = env.client.post("/profiles/2/shares", data={"username": " Newbie@Example.test "})
    assert r.headers["location"] == "/profiles?notice=share_added&profile=2"
    assert env.service.list_shares(2) == ["newbie@example.test"]
    page = env.client.get(r.headers["location"]).text
    assert shows(page, "notice.share_added") and "newbie@example.test" in section(page, 2)
    for data, key in (
        ({"username": "newbie@example.test"}, "error.share_duplicate"),
        ({"username": "alice"}, "error.share_owner"),
        ({"username": "bad name"}, "error.user_invalid"),
        ({"username": ""}, "error.user_invalid"),
    ):
        bad = env.client.post("/profiles/2/shares", data=data)
        assert bad.status_code == 400 and shows(bad.text, key), data
        assert 'data-force-open="1"' in section(bad.text, 2)  # the error is not hidden
    r = env.client.post("/profiles/2/shares/delete", data={"username": "NEWBIE@example.test"})
    assert r.headers["location"] == "/profiles?notice=share_removed&profile=2"
    assert env.service.list_shares(2) == []
    assert (
        env.client.post("/profiles/2/shares/delete", data={"username": "nobody"}).status_code == 404
    )


def test_a_share_takes_effect_and_ends_immediately(world, tmp_path):
    owner = open_as(tmp_path, world, "owner")
    viewer = TestClient(owner.app, follow_redirects=False, client=PROXY)  # another browser
    viewer.headers["Remote-User"] = "vera"
    assert "Dr Two" not in viewer.get("/?show=all").text
    owner.client.post("/profiles/2/shares", data={"username": "vera"})
    assert "Dr Two" in viewer.get("/?show=all").text
    owner.client.post("/profiles/2/shares/delete", data={"username": "vera"})
    assert "Dr Two" not in viewer.get("/?show=all").text


def test_the_share_block_is_translated(world, tmp_path):
    env = open_as(tmp_path, world, "owner")
    for lang in LANGS:
        env.client.cookies.set("lang", lang)
        block = section(env.client.get("/profiles").text, 1)
        for key in ("share.heading", "share.intro", "btn.share_add", "btn.share_remove"):
            assert shows(block, key, lang), (lang, key)


# ------------------------------------------------------------ viewer, read-only


def test_the_viewer_is_read_only_everywhere(world, tmp_path):
    env = open_as(tmp_path, world, "viewer")
    assert env.client.post("/profiles/1/shares", data={"username": "zed"}).status_code == 404
    assert env.client.post("/watches/1/toggle", data={"enabled": "0"}).status_code == 404
    assert env.client.get("/watches/1/edit").status_code == 404
    page = env.client.get("/?show=all").text
    assert "Dr One" in page and "https://example.test/book/1" in page
    for key in ("btn.disable", "btn.run_now", "btn.edit", "btn.delete", "btn.new_watch"):
        assert not shows(page, key), key
    assert shows(page, "dash.no_profiles")  # they can still create profiles of their own


def test_the_viewer_sees_no_destination_member_login_or_sharing_information(world, tmp_path):
    env = open_as(tmp_path, world, "viewer")
    for path in ("/?show=all", "/watches?show=all", "/findings?show=all", "/profiles"):
        text = env.client.get(path).text
        for secret in ("alice@mail.test", "/channels", "/shares", "/member/"):
            assert secret not in text, (path, secret)
        assert not shows(text, "dash.dest_none") and not shows(text, "dash.member_blocked")


# -------------------------------------------------------------------- filters


def test_the_default_filter_is_mine_when_the_viewer_owns_a_profile(world, tmp_path):
    env = open_as(tmp_path, world, "owner")
    page = env.client.get("/").text
    assert "Dr One" in page and "Dr Two" in page and "Dr Three" not in page
    assert 'aria-current="page"' in page
    page = env.client.get("/?show=1").text
    assert "Dr One" in page and "Dr Two" not in page


def test_the_default_is_all_i_can_see_when_the_viewer_owns_nothing(world, tmp_path):
    env = open_as(tmp_path, world, "viewer")
    page = env.client.get("/").text
    assert "Dr One" in page
    assert not shows(page, "filter.mine")  # nothing to choose from: one visible profile
    (tmp_path / "a").mkdir()
    admin = open_as(tmp_path / "a", world, "admin")
    page = admin.client.get("/").text
    assert all(doctor in page for doctor in DOCTORS.values())  # an administrator owns none


@pytest.mark.parametrize("lang", LANGS)
def test_the_filter_offers_mine_all_and_each_visible_profile(world, tmp_path, lang):
    env = open_as(tmp_path, world, "owner")
    env.client.cookies.set("lang", lang)
    for path in ("/", "/watches", "/findings"):
        nav = re.search(
            r'<nav class="filters profile-filter".*?</nav>', env.client.get(path).text, re.DOTALL
        )
        assert nav, path
        nav = nav.group(0)
        assert shows(nav, "filter.mine", lang) and shows(nav, "filter.all", lang)
        assert '<bdi dir="auto">Alicia</bdi>' in nav and '<bdi dir="auto">Kidos</bdi>' in nav
        assert "Bobby" not in nav and "Orphan" not in nav
        assert "show=mine" in nav and "show=all" in nav and "show=2" in nav


def test_the_choice_is_remembered_in_a_lax_cookie_holding_nothing_personal(world, tmp_path):
    env = open_as(tmp_path, world, "owner")
    r = env.client.get("/watches?show=2")
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("pf=2;") and "SameSite=lax" in cookie and "HttpOnly" in cookie
    assert "alice" not in cookie
    page = env.client.get(
        "/findings?state=all"
    ).text  # no parameter: the cookie decides, on any page
    assert "Dr Two" in page and "Dr One" not in page
    assert "set-cookie" not in env.client.get("/").headers  # only an explicit choice sets it
    env.client.get("/?show=all")
    assert "Dr One" in env.client.get("/").text and "Dr Three" not in env.client.get("/").text
    env.client.get("/?show=mine")
    assert env.client.cookies.get("pf") == "mine"


def test_an_invalid_or_hidden_choice_is_ignored_and_never_stored(world, tmp_path):
    env = open_as(tmp_path, world, "owner")
    for value in ("3", "999", "abc", "-1", "", "%EF%BC%91", "1;2", "ALL"):
        r = env.client.get(f"/?show={value}")
        assert r.status_code == 200 and "set-cookie" not in r.headers, value
        assert "Dr Three" not in r.text and "Dr One" in r.text, value  # the default: mine
    env.client.cookies.set("pf", "3")  # a stale or forged cookie
    assert "Dr Three" not in env.client.get("/").text
    env.client.cookies.set("pf", "mine")
    (tmp_path / "v").mkdir()
    viewer = open_as(tmp_path / "v", world, "viewer")
    viewer.client.cookies.set("pf", "mine")  # the viewer owns nothing: falls back to all
    assert "Dr One" in viewer.client.get("/").text


def test_findings_counts_and_state_links_respect_the_filter(world, tmp_path):
    env = open_as(tmp_path, world, "owner")
    default = env.client.get("/findings").text  # mine = both of alice's profiles
    assert shows(default, "findings.filter_open", count=2)
    assert 'href="/findings?state=open"' in default  # the default needs no parameter
    page = env.client.get("/findings?show=1&state=all").text
    assert shows(page, "findings.filter_all", count=1) and "Dr Two" not in page
    assert "/findings?state=open&amp;show=1" in page  # the state links keep the choice
    page = env.client.get("/findings?show=all&state=all").text
    assert shows(page, "findings.filter_all", count=2)


def test_rows_of_other_peoples_profiles_carry_a_marker(world, tmp_path):
    env = open_as(tmp_path, world, "viewer")
    for path in ("/", "/watches", "/findings"):
        text = env.client.get(path).text
        assert shows(text, "marker.shared_by") and '<bdi dir="ltr">alice</bdi>' in text, path
    (tmp_path / "o").mkdir()
    owner = open_as(tmp_path / "o", world, "owner")
    assert "owner-mark" not in owner.client.get("/").text


def test_the_filter_is_hidden_when_there_is_nothing_to_choose(tmp_path):
    env = forward_env(tmp_path)
    env.as_user("solo")
    env.client.post("/profiles", data={"name": "Only"})
    assert "profile-filter" not in env.client.get("/").text


# ------------------------------------------------------------------- none mode


def test_none_mode_lists_every_profile_without_mine(tmp_path):
    env = WebEnv(tmp_path)
    env.service.create_profile("Dana", owner="dana")
    env.service.create_profile("Eli")
    page = env.client.get("/").text
    nav = re.search(r'<nav class="filters profile-filter".*?</nav>', page, re.DOTALL).group(0)
    assert not shows(nav, "filter.mine") and shows(nav, "filter.all")
    assert "Dana" in nav and "Eli" in nav
    assert "show=mine" not in nav
    assert env.client.get("/?show=mine").status_code == 200  # an unknown choice: ignored
    assert "owner-mark" not in page  # nothing is hidden or attributed in this mode
    env.client.post("/profiles", data={"name": "Third"})
    assert env.service.get_profile(3).owner is None  # nobody to own it


# -------------------------------------------------- the Profiles page is filtered too


def profile_ids(page: str) -> list[int]:
    return [int(i) for i in re.findall(r'<details class="profile" id="profile-(\d+)"', page)]


def test_the_profiles_page_lists_only_what_the_viewer_controls(world, tmp_path):
    expected = {"unrelated": [3], "viewer": [], "owner": [1, 2], "admin": [1, 2, 3, 4]}
    for role, ids in expected.items():
        sub = tmp_path / role
        sub.mkdir()
        env = open_as(sub, world, role)
        assert profile_ids(env.client.get("/profiles").text) == ids, role
        # an explicit choice cannot reach what is hidden, and is not remembered
        r = env.client.get("/profiles?show=1")
        assert ("Alicia" in r.text) == (1 in ids), role
        if 1 not in ids:
            assert "set-cookie" not in r.headers and profile_ids(r.text) == ids


def test_the_viewer_sees_no_profile_entry_and_no_filter_on_the_profiles_page(world, tmp_path):
    env = open_as(tmp_path, world, "viewer")
    page = env.client.get("/profiles").text
    assert "profile-filter" not in page and "Alicia" not in page and "alice" not in page
    assert "Dr One" not in page and "owner-mark" not in page
    assert shows(page, "profiles.empty_mine")


def test_the_profile_filter_on_the_profiles_page(world, tmp_path):
    env = open_as(tmp_path, world, "admin")
    assert profile_ids(env.client.get("/profiles").text) == [
        1,
        2,
        3,
        4,
    ]  # an administrator owns none
    env.client.post("/profiles", data={"name": "Rooty"})  # now root owns a profile
    page = env.client.get("/profiles").text
    assert profile_ids(page) == [5]  # the default is "mine"
    nav = re.search(r'<nav class="filters profile-filter".*?</nav>', page, re.DOTALL).group(0)
    assert shows(nav, "filter.mine") and shows(nav, "filter.all")
    assert 'href="/profiles?show=2"' in nav and 'href="/profiles?show=5"' in nav
    r = env.client.get("/profiles?show=all")
    assert profile_ids(r.text) == [1, 2, 3, 4, 5] and "pf=all" in r.headers["set-cookie"]
    assert profile_ids(env.client.get("/profiles").text) == [1, 2, 3, 4, 5]  # remembered
    assert profile_ids(env.client.get("/profiles?show=2").text) == [2]
    # the choice is shared with the other pages
    assert "Dr Two" in env.client.get("/").text and "Dr One" not in env.client.get("/").text


def test_feedback_about_a_profile_is_never_hidden_by_the_filter(world, tmp_path):
    env = open_as(tmp_path, world, "admin")
    env.client.post("/profiles", data={"name": "Rooty"})
    assert profile_ids(env.client.get("/profiles").text) == [5]  # filter: mine
    r = env.client.post("/profiles/2", data={"name": "  "})  # an error about profile 2
    assert r.status_code == 400 and 2 in profile_ids(r.text)
    r = env.client.get("/profiles?notice=profile_saved&profile=3")
    assert 3 in profile_ids(r.text)


def test_the_filter_links_on_the_profiles_page_keep_pointing_at_the_page(world, tmp_path):
    env = open_as(tmp_path, world, "owner")
    r = env.client.post("/profiles/2", data={"name": ""})  # an error page served from a POST url
    nav = re.search(r'<nav class="filters profile-filter".*?</nav>', r.text, re.DOTALL).group(0)
    assert 'href="/profiles?show=1"' in nav and "/profiles/2?" not in nav


def test_a_shared_profile_is_named_only_by_its_display_name_and_owner(world, tmp_path):
    env = open_as(tmp_path, world, "viewer")
    for path in ("/", "/watches", "/findings"):
        page = env.client.get(path).text
        assert "Bobby" not in page and "Kidos" not in page and "Orphan" not in page, path
        assert "bob" not in page.replace("Dr ", "") and "root" not in page, path
        assert "alice@mail.test" not in page


def test_the_telegram_status_endpoint_is_scoped_and_leaks_nothing(world, tmp_path):
    for role in ("unrelated", "viewer"):
        sub = tmp_path / role
        sub.mkdir()
        env = open_as(sub, world, role)
        hidden = env.client.get("/profiles/1/telegram/status")
        missing = env.client.get("/profiles/999/telegram/status")
        assert hidden.status_code == missing.status_code == 404
        assert (
            "pending" not in hidden.text
            and "application/json" not in hidden.headers["content-type"]
        )
    sub = tmp_path / "owner"
    sub.mkdir()
    owner = open_as(sub, world, "owner")
    body = owner.client.get("/profiles/1/telegram/status").json()
    assert set(body) <= {"pending", "linked", "conflict", "expires_at"}
    assert "alice" not in str(body)


def test_the_profile_select_and_hints_of_the_watch_form_are_scoped(world, tmp_path):
    expected = {"unrelated": ["Bobby"], "viewer": [], "owner": ["Alicia", "Kidos"]}
    others = ("Alicia", "Kidos", "Bobby", "Orphan")
    for role, names in expected.items():
        sub = tmp_path / role
        sub.mkdir()
        page = open_as(sub, world, role).client.get("/watches/new").text
        select = page[page.index('name="profile_id"') :] if 'name="profile_id"' in page else page
        for name in others:
            assert (name in select) == (name in names), (role, name)
