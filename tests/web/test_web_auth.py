"""Identity from the trusted proxy: header handling, modes and start-up checks."""

import logging

import pytest
from web_helpers import PROXY, WebEnv, forward_env, shows

from tor_finder import main
from tor_finder.web import security


def test_untrusted_peers_are_refused_whatever_headers_they_send(tmp_path):
    env = WebEnv(
        tmp_path,
        auth="forward",
        trusted_proxies=security.parse_trusted_proxies("10.0.0.0/8"),
        client=("192.168.1.9", 40000),  # not the proxy
    )
    env.service.create_profile("Secret name", owner="alice")
    env.as_user("alice", "admins")
    for path in ("/", "/profiles", "/findings", "/static/style.css", "/watches/new"):
        response = env.client.get(path)
        assert response.status_code == 403, path
        assert "Secret name" not in response.text and "<html" not in response.text
        assert response.headers["content-type"].startswith("text/plain")
    assert env.client.post("/profiles", data={"name": "x"}).status_code == 403
    assert len(env.service.list_profiles()) == 1


def test_a_trusted_peer_without_a_user_is_refused(tmp_path):
    env = forward_env(tmp_path)
    assert env.client.get("/").status_code == 403
    for value in ("", "   "):
        assert env.client.get("/", headers={"Remote-User": value}).status_code == 403


@pytest.mark.parametrize(
    "name",
    ["a b", "x" * 65, "a/b", "ünï", "a,b", "a;b", "../etc", "bob\r\nX: y", "a<b>", "אבג", "a:b"],
)
def test_invalid_user_names_are_refused(tmp_path, name):
    env = forward_env(tmp_path)
    try:
        response = env.client.get("/", headers={"Remote-User": name})
    except Exception:  # noqa: BLE001 - the client itself may refuse to send a bad header
        return
    assert response.status_code == 403


@pytest.mark.parametrize("name", ["a", "x" * 64, "first.last", "a_b-c", "user@example.test", "A1"])
def test_valid_user_names_are_accepted(tmp_path, name):
    env = forward_env(tmp_path)
    response = env.client.get("/", headers={"Remote-User": name})
    assert response.status_code == 200 and name.lower() in response.text


def test_the_last_value_of_a_repeated_header_wins(tmp_path):
    env = forward_env(tmp_path)
    response = env.client.get(
        "/profiles", headers=[("Remote-User", "mallory"), ("Remote-User", "alice")]
    )
    assert response.status_code == 200
    assert "alice" in response.text and "mallory" not in response.text
    env.service.create_profile("Orphan")  # no owner: administrators only
    groups = [("Remote-User", "u1"), ("Remote-Groups", "admins"), ("Remote-Groups", "users")]
    assert "Orphan" not in env.client.get("/profiles", headers=groups).text  # last value: users
    groups = [("Remote-User", "u1"), ("Remote-Groups", "users"), ("Remote-Groups", "admins")]
    assert "Orphan" in env.client.get("/profiles", headers=groups).text  # last value: admins


def test_names_are_case_insensitive_and_stored_lower_case(tmp_path):
    env = forward_env(tmp_path)
    env.as_user("Alice.Smith@Example.TEST")
    assert env.client.post("/profiles", data={"name": "Mine"}).status_code == 303
    assert env.service.list_profiles()[0].owner == "alice.smith@example.test"
    env.as_user("ALICE.SMITH@example.test")
    assert "Mine" in env.client.get("/profiles").text


def test_healthz_needs_no_identity_but_only_for_get(tmp_path):
    env = forward_env(tmp_path)
    response = env.client.get("/healthz")
    assert response.status_code == 200 and response.json()["status"] == "ok"
    assert env.client.post("/healthz").status_code == 403
    (tmp_path / "u").mkdir()
    untrusted = WebEnv(
        tmp_path / "u",
        auth="forward",
        trusted_proxies=security.parse_trusted_proxies("10.0.0.0/8"),
        client=("203.0.113.7", 1),
    )
    assert untrusted.client.get("/healthz").status_code == 200  # a probe from anywhere


def test_groups_decide_who_is_an_administrator(tmp_path):
    env = forward_env(tmp_path, admin_groups=("ops", "admins"))
    env.service.create_profile("Orphan")  # ownerless
    env.as_user("u", "users, ops")
    assert "Orphan" in env.client.get("/profiles").text
    env.as_user("u", "users,Ops")  # group names are compared exactly
    assert "Orphan" not in env.client.get("/profiles").text
    env.as_user("u", "")
    assert "Orphan" not in env.client.get("/profiles").text
    env.as_user("u", ",,admins,")
    assert "Orphan" in env.client.get("/profiles").text


def test_the_header_shows_the_user_and_no_banner_in_forward_mode(tmp_path):
    env = forward_env(tmp_path)
    env.as_user("alice")
    page = env.client.get("/").text
    assert '<bdi dir="ltr">alice</bdi>' in page
    assert shows(page, "auth.signed_in_as") and "auth-banner" not in page


def test_none_mode_is_an_administrator_with_a_banner_and_no_user(tmp_path):
    env = WebEnv(tmp_path)
    env.service.create_profile("Orphan")
    page = env.client.get("/").text
    assert "auth-banner" in page and shows(page, "auth.off_banner")
    assert 'class="who"' not in page
    assert "Orphan" in env.client.get("/profiles").text
    env.client.headers["Remote-User"] = "someone"  # ignored: nothing is read in this mode
    assert 'class="who"' not in env.client.get("/").text


def test_the_dev_identity_enforces_access_control_without_headers(tmp_path):
    env = WebEnv(tmp_path, dev_identity="Dana:team")
    env.service.create_profile("Mine", owner="dana")
    env.service.create_profile("Theirs", owner="eli")
    page = env.client.get("/profiles").text
    assert "Mine" in page and "Theirs" not in page
    assert '<bdi dir="ltr">dana</bdi>' in page and "auth-banner" in page
    (tmp_path / "a").mkdir()
    admin = WebEnv(tmp_path / "a", dev_identity="root:admins")
    admin.service.create_profile("Theirs", owner="eli")
    assert "Theirs" in admin.client.get("/profiles").text


def test_the_dev_identity_is_not_honoured_in_forward_mode(tmp_path):
    env = forward_env(tmp_path, dev_identity="dana:admins")
    env.as_user(None)
    assert env.client.get("/").status_code == 403


# ---------------------------------------------------------------- start-up


def app_env(tmp_path, **values):
    return {"TOR_FINDER_DB": str(tmp_path / "x.db"), **values}


def test_forward_without_trusted_proxies_stops_the_start(tmp_path):
    with pytest.raises(security.ConfigError, match="TOR_FINDER_TRUSTED_PROXIES"):
        main.build_app(app_env(tmp_path, TOR_FINDER_AUTH="forward"))
    assert not (tmp_path / "x.db").exists()  # stopped before anything was opened


def test_main_exits_with_a_clear_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TOR_FINDER_DB", str(tmp_path / "x.db"))
    monkeypatch.setenv("TOR_FINDER_AUTH", "forward")
    monkeypatch.delenv("TOR_FINDER_TRUSTED_PROXIES", raising=False)
    with pytest.raises(SystemExit) as stop:
        main.main()
    assert "TOR_FINDER_TRUSTED_PROXIES" in str(stop.value) and "configuration error" in str(
        stop.value
    )


def test_bad_settings_are_configuration_errors(tmp_path):
    for values in (
        {"TOR_FINDER_AUTH": "basic"},
        {"TOR_FINDER_DEV_IDENTITY": "no spaces allowed:x"},
        {"TOR_FINDER_DEV_IDENTITY": ":admins"},
    ):
        with pytest.raises(security.ConfigError):
            main.build_app(app_env(tmp_path, **values))


def test_forward_mode_starts_with_a_trusted_proxy(tmp_path):
    from fastapi.testclient import TestClient

    values = app_env(tmp_path, TOR_FINDER_AUTH="forward", TOR_FINDER_TRUSTED_PROXIES="10.0.0.0/8")
    with TestClient(main.build_app(values), client=PROXY) as client:
        assert client.get("/").status_code == 403
        assert client.get("/healthz").status_code == 200
        assert client.get("/", headers={"Remote-User": "alice"}).status_code == 200


def test_admin_groups_default_and_override():
    assert security.parse_admin_groups(None) == ("admins",)
    assert security.parse_admin_groups("ops, root ,") == ("ops", "root")
    assert security.parse_admin_groups("") == ()


def test_dev_identity_logs_one_warning_without_the_name(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="tor_finder")
    main.build_app(app_env(tmp_path, TOR_FINDER_DEV_IDENTITY="dana:team"))
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "DEV_IDENTITY" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert "dana" not in caplog.text and "team" not in caplog.text


def test_dev_identity_with_forward_is_ignored_with_a_warning(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="tor_finder")
    main.build_app(
        app_env(
            tmp_path,
            TOR_FINDER_AUTH="forward",
            TOR_FINDER_TRUSTED_PROXIES="10.0.0.0/8",
            TOR_FINDER_DEV_IDENTITY="dana:admins",
        )
    )
    assert "ignored" in caplog.text and "dana" not in caplog.text


def test_logs_never_contain_user_names_or_header_values(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    env = forward_env(tmp_path)
    env.as_user("alice-secret-name", "admins")
    env.client.post("/profiles", data={"name": "P"})
    env.client.post("/profiles/1/shares", data={"username": "vera-secret-name"})
    env.client.post("/profiles/1/owner", data={"owner": "carol-secret-name"})
    env.client.post("/profiles/1/shares/delete", data={"username": "vera-secret-name"})
    env.as_user(None)
    env.client.get("/", headers={"Remote-User": "mallory-secret-name"})  # refused
    env.client.get("/", headers={"Remote-User": "bad name"})
    text = caplog.text.lower()
    assert "secret-name" not in text and "bad name" not in text
    assert "profile 1" in text  # the action and the profile id are logged
