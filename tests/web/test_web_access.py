"""Authorisation: every route, as an unrelated user, a shared viewer, an owner and an administrator.

The table below is the decision record. ``test_every_route_has_a_decision`` fails when a route is
added (or removed) without an entry, so a new route cannot go live without somebody deciding who
may call it.
"""

import pytest
from access_world import DOCTORS, ROLES, build_world, open_as
from fastapi.routing import APIRoute
from starlette.routing import Mount
from web_helpers import forward_env, shows

WATCH_FORM = {
    "profile_id": "1",
    "specialty_code": "S1",
    "city": "1",
    "visit_type": "any",
    "interval_minutes": "10",
    "enabled": "on",
}
NEW_CHANNEL = {"kind": "email", "target": "x@y.test", "language": "en"}
# order of the statuses: unrelated, viewer, owner, admin
ANY = (200, 200, 200, 200)
REDIRECT = (303, 303, 303, 303)
HIDDEN_FROM_VIEWERS = (404, 404, 303, 303)  # the owner and administrators may; others see nothing
FORM_HIDDEN = (
    400,
    400,
    303,
    303,
)  # a form post that names a profile: same error as if it were absent

# (method, route path) -> (request path, form data, expected statuses)
DECISIONS = {
    ("GET", "/healthz"): ("/healthz", None, ANY),
    ("GET", "/"): ("/", None, ANY),
    ("GET", "/findings"): ("/findings", None, ANY),
    ("GET", "/watches"): ("/watches", None, ANY),
    ("GET", "/watches/new"): ("/watches/new", None, ANY),
    # only proxies the public directory (no profile data): any identified user may call it
    ("GET", "/watches/doctors"): ("/watches/doctors?specialty=S1&city=1", None, ANY),
    ("GET", "/watches/{watch_id}/edit"): ("/watches/1/edit", None, (404, 404, 200, 200)),
    ("POST", "/watches"): ("/watches", WATCH_FORM, FORM_HIDDEN),
    ("POST", "/watches/{watch_id}"): ("/watches/1", WATCH_FORM, HIDDEN_FROM_VIEWERS),
    ("POST", "/watches/{watch_id}/delete"): ("/watches/1/delete", {}, HIDDEN_FROM_VIEWERS),
    ("POST", "/watches/{watch_id}/toggle"): (
        "/watches/1/toggle",
        {"enabled": "0"},
        HIDDEN_FROM_VIEWERS,
    ),
    ("POST", "/watches/{watch_id}/run"): ("/watches/1/run", {}, HIDDEN_FROM_VIEWERS),
    ("POST", "/watches/{watch_id}/reset"): ("/watches/1/reset", {}, HIDDEN_FROM_VIEWERS),
    ("GET", "/profiles"): ("/profiles", None, ANY),
    ("POST", "/profiles"): ("/profiles", {"name": "New one"}, REDIRECT),
    ("POST", "/profiles/{profile_id}"): ("/profiles/1", {"name": "Renamed"}, HIDDEN_FROM_VIEWERS),
    ("POST", "/profiles/{profile_id}/owner"): (
        "/profiles/1/owner",
        {"owner": "carol"},
        (404, 404, 403, 303),
    ),
    ("POST", "/profiles/{profile_id}/shares"): (
        "/profiles/1/shares",
        {"username": "zed"},
        HIDDEN_FROM_VIEWERS,
    ),
    ("POST", "/profiles/{profile_id}/shares/delete"): (
        "/profiles/1/shares/delete",
        {"username": "vera"},
        HIDDEN_FROM_VIEWERS,
    ),
    ("POST", "/profiles/{profile_id}/credentials"): (
        "/profiles/1/credentials",
        {"id_number": "123456789", "password": "x"},
        (404, 404, 403, 403),
    ),
    ("POST", "/profiles/{profile_id}/credentials/remove"): (
        "/profiles/1/credentials/remove",
        {},
        HIDDEN_FROM_VIEWERS,
    ),
    ("POST", "/profiles/{profile_id}/member/test"): (
        "/profiles/1/member/test",
        {},
        (404, 404, 400, 400),
    ),
    ("POST", "/profiles/{profile_id}/member/reset"): (
        "/profiles/1/member/reset",
        {},
        HIDDEN_FROM_VIEWERS,
    ),
    ("POST", "/profiles/{profile_id}/delete"): ("/profiles/1/delete", {}, HIDDEN_FROM_VIEWERS),
    ("POST", "/profiles/{profile_id}/channels"): (
        "/profiles/1/channels",
        NEW_CHANNEL,
        HIDDEN_FROM_VIEWERS,
    ),
    ("POST", "/profiles/{profile_id}/channels/{channel_id}/delete"): (
        "/profiles/1/channels/1/delete",
        {},
        HIDDEN_FROM_VIEWERS,
    ),
    ("POST", "/profiles/{profile_id}/channels/{channel_id}/toggle"): (
        "/profiles/1/channels/1/toggle",
        {"enabled": "0"},
        HIDDEN_FROM_VIEWERS,
    ),
    ("POST", "/profiles/{profile_id}/channels/{channel_id}/test"): (
        "/profiles/1/channels/1/test",
        {},
        HIDDEN_FROM_VIEWERS,
    ),
    ("POST", "/profiles/{profile_id}/telegram/connect"): (
        "/profiles/1/telegram/connect",
        {},
        HIDDEN_FROM_VIEWERS,
    ),
    ("GET", "/profiles/{profile_id}/telegram/status"): (
        "/profiles/1/telegram/status",
        None,
        (404, 404, 200, 200),
    ),
    ("POST", "/language"): ("/language", {"lang": "en"}, REDIRECT),
    ("GET", "/channels"): ("/channels", None, REDIRECT),
    ("GET", "/channels/{rest:path}"): ("/channels/x", None, REDIRECT),
    ("GET", "/static"): ("/static/style.css", None, ANY),  # behind the proxy like everything else
}


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    return build_world(tmp_path_factory.mktemp("world"))


def route_keys(env) -> set[tuple[str, str]]:
    keys: set[tuple[str, str]] = set()
    for route in env.app.routes:
        if isinstance(route, APIRoute):
            keys |= {(m, route.path) for m in route.methods if m != "HEAD"}
        elif isinstance(route, Mount):
            keys.add(("GET", route.path))
    return keys


def test_every_route_has_a_decision(tmp_path):
    env = forward_env(tmp_path)
    assert route_keys(env) == set(DECISIONS), "decide who may call each new route in DECISIONS"


@pytest.mark.parametrize("role_index,role", list(enumerate(ROLES)))
@pytest.mark.parametrize("route", sorted(DECISIONS))
def test_route_as_each_role(world, tmp_path, route, role_index, role):
    path, data, expected = DECISIONS[route]
    env = open_as(tmp_path, world, role)
    method = route[0]
    response = env.client.get(path) if method == "GET" else env.client.post(path, data=data)
    assert response.status_code == expected[role_index], (route, role, response.text[:200])


@pytest.mark.parametrize("route", sorted(DECISIONS))
def test_route_without_identity_is_refused(world, tmp_path, route):
    if route == ("GET", "/healthz"):
        pytest.skip("the one exemption, covered in the auth tests")
    path, data, _ = DECISIONS[route]
    env = open_as(tmp_path, world, "owner")
    env.as_user(None)
    response = env.client.get(path) if route[0] == "GET" else env.client.post(path, data=data)
    assert (
        response.status_code == 403
        and "Dr One" not in response.text
        and "Alicia" not in response.text
    )


def test_a_hidden_object_looks_exactly_like_a_missing_one(world, tmp_path):
    env = open_as(tmp_path, world, "unrelated")
    hidden = env.client.get("/watches/1/edit")  # exists, belongs to alice
    missing = env.client.get("/watches/999/edit")
    assert hidden.status_code == missing.status_code == 404
    # identical apart from the path the language switcher echoes back
    assert hidden.text.replace("/watches/1/edit", "-") == missing.text.replace(
        "/watches/999/edit", "-"
    )
    hidden = env.client.get("/profiles/1/telegram/status")
    missing = env.client.get("/profiles/999/telegram/status")
    assert hidden.status_code == missing.status_code == 404
    assert hidden.text.replace("/profiles/1/", "-") == missing.text.replace("/profiles/999/", "-")


def test_ids_are_checked_against_the_viewer_on_every_request(world, tmp_path):
    env = open_as(tmp_path, world, "unrelated")  # bob owns profile 3 only
    # his own profile with somebody else's channel, and somebody else's watch moved to his profile
    assert env.client.post("/profiles/3/channels/1/delete").status_code == 404
    assert (
        env.client.post("/profiles/3/channels/1/toggle", data={"enabled": "0"}).status_code == 404
    )
    assert env.client.post("/profiles/3/channels/1/test").status_code == 404
    assert len(env.service.list_channels(1)) == 1
    assert env.client.post("/watches/1", data={**WATCH_FORM, "profile_id": "3"}).status_code == 404
    assert env.service.get_watch(1).profile_id == 1


def test_a_watch_cannot_be_moved_to_a_profile_the_user_does_not_manage(world, tmp_path):
    env = open_as(tmp_path, world, "owner")  # alice: manages 1 and 2, only views nothing else
    response = env.client.post("/watches/1", data={**WATCH_FORM, "profile_id": "3"})
    assert response.status_code == 400
    assert env.service.get_watch(1).profile_id == 1
    response = env.client.post("/watches", data={**WATCH_FORM, "profile_id": "3"})
    assert response.status_code == 400
    assert len(env.service.list_watches(3)) == 1


@pytest.mark.parametrize("role", list(ROLES))
def test_what_each_role_sees_in_the_lists(world, tmp_path, role):
    visible = {
        "unrelated": {3},
        "viewer": {1},
        "owner": {1, 2},
        "admin": {1, 2, 3, 4},
    }[role]
    names = {1: "Alicia", 2: "Kidos", 3: "Bobby", 4: "Orphan"}
    env = open_as(tmp_path, world, role)
    for path in ("/?show=all", "/watches?show=all", "/findings?state=all&show=all"):
        text = env.client.get(path).text
        for pid, name in names.items():
            assert (DOCTORS[pid] in text or name in text) == (pid in visible), (role, path, pid)
    profiles_page = env.client.get("/profiles").text
    managed = {"unrelated": {3}, "viewer": set(), "owner": {1, 2}, "admin": {1, 2, 3, 4}}[role]
    for pid, name in names.items():
        assert (f'data-profile="{pid}"' in profiles_page) == (pid in managed), (role, pid)
        if pid not in managed:
            assert name not in profiles_page  # not even in a summary or a select


def test_counts_only_include_what_the_viewer_can_see(world, tmp_path):
    for role, expected in (("viewer", 1), ("owner", 2), ("unrelated", 1), ("admin", 4)):
        sub = tmp_path / role
        sub.mkdir()
        page = open_as(sub, world, role).client.get("/findings?show=all").text
        assert shows(page, "findings.filter_all", count=expected), (role, expected)


def test_viewer_sees_booking_links_and_extra_slots_but_no_buttons(world, tmp_path):
    env = open_as(tmp_path, world, "viewer")
    for path in ("/", "/findings", "/watches"):
        text = env.client.get(path).text
        assert "Dr One" in text or path == "/watches"
        for forbidden in ("/edit", "/toggle", "/run", "/delete", "/reset", "/watches/new"):
            assert forbidden not in text, (path, forbidden)
    assert "https://example.test/book/1" in env.client.get("/").text
    findings = env.client.get("/findings").text
    assert shows(findings, "findings.more_slots", count=2) and "03.12" in findings  # extra slots
    # no settings, destinations, member-login state or sharing list anywhere
    for path in ("/", "/watches", "/findings", "/profiles"):
        text = env.client.get(path).text
        assert "alice@mail.test" not in text
        assert "/shares" not in text and "/channels" not in text


def test_the_viewer_sees_that_the_profile_is_shared_by_its_owner(world, tmp_path):
    env = open_as(tmp_path, world, "viewer")
    text = env.client.get("/").text
    assert "owner-mark" in text and "alice" in text
    assert "Shared by" in text


def test_the_owner_sees_no_marker_on_own_rows_and_the_admin_sees_the_owner(world, tmp_path):
    owner = open_as(tmp_path, world, "owner")
    assert "owner-mark" not in owner.client.get("/").text
    (tmp_path / "a").mkdir()
    admin = open_as(tmp_path / "a", world, "admin")
    text = admin.client.get("/?show=all").text
    assert "Owner:" in text and "No owner" in text
