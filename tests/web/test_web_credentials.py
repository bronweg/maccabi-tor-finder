"""Credentials form: modes, trusted proxies, hygiene and no-echo guarantees."""

import os
import re
import stat

import pytest
from test_web_i18n import catalogue
from web_helpers import WebEnv, shows, tr

from tor_finder.contracts import ProviderAuthError, ProviderError
from tor_finder.i18n import LANGUAGES
from tor_finder.web import security

LANGS = sorted(LANGUAGES)
ID = "987654321"
PW = "Zq9!pw-XYZ"
PROXIES = security.parse_trusted_proxies("10.0.0.0/8, fd00::/8")
HTTPS = {"X-Forwarded-Proto": "https"}


def make(tmp_path, **kw):
    kw.setdefault("credentials_form", "insecure")
    env = WebEnv(tmp_path, **kw)
    env.service.create_profile("Dana")
    return env


def everything(response, caplog) -> str:
    """Every place a value could leak to: body, headers, redirect target, logs."""
    headers = " ".join(f"{k}: {v}" for k, v in response.headers.items())
    return response.text + headers + caplog.text


def post_creds(env, id_number=ID, password=PW, headers=None, pid=1):
    return env.client.post(
        f"/profiles/{pid}/credentials",
        data={"id_number": id_number, "password": password},
        headers=headers,
    )


def test_set_replace_and_remove_with_post_redirect_get(tmp_path, caplog):
    caplog.set_level("DEBUG")
    env = make(tmp_path)
    r = post_creds(env)
    assert r.status_code == 303 and r.headers["location"] == "/profiles?notice=cred_saved&profile=1"
    assert ID not in everything(r, caplog) and PW not in everything(r, caplog)
    path = env.secrets_dir / "profile-1"
    assert path.read_text() == f"{ID}\n{PW}\n" and stat.S_IMODE(os.stat(path).st_mode) == 0o600
    page = env.client.get(r.headers["location"])
    assert shows(page.text, "notice.cred_saved")
    assert shows(page.text, "profiles.state_app", date="22.11.2026 12:00")
    assert ID not in everything(page, caplog) and PW not in everything(page, caplog)
    assert env.service.get_profile(1).credentials_secret == "profile-1"

    r = post_creds(env, password="second-pw")
    assert r.status_code == 303 and path.read_text() == f"{ID}\nsecond-pw\n"
    assert "second-pw" not in everything(env.client.get("/profiles"), caplog)

    r = env.client.post("/profiles/1/credentials/remove")
    assert r.headers["location"] == "/profiles?notice=cred_removed&profile=1" and not path.exists()
    assert env.service.get_profile(1).credentials_secret is None
    assert ID not in caplog.text and PW not in caplog.text and "second-pw" not in caplog.text
    assert "profile 1: member credentials" in caplog.text


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize(
    ("id_number", "password", "key"),
    [("12", PW, "error.cred_id"), ("12ab56", PW, "error.cred_id"), (ID, "", "error.cred_password"),
     (ID, "x" * 129, "error.cred_password"), (ID, "a\nb", "error.cred_password")],
)  # fmt: skip
def test_validation_errors_echo_nothing(tmp_path, caplog, lang, id_number, password, key):
    caplog.set_level("DEBUG")
    env = make(tmp_path)
    env.client.cookies.set("lang", lang)
    r = post_creds(env, id_number, password)
    assert r.status_code == 400 and shows(r.text, key, lang)
    text = everything(r, caplog)
    for value in (id_number, password):
        if len(value.strip()) >= 6:
            assert value not in text, value
    assert not (env.secrets_dir / "profile-1").exists()
    assert '<details class="cred" open>' in r.text  # the form stays open, empty
    assert not re.search(r'name="(id_number|password)"[^>]*\svalue=', r.text)


def test_form_markup_hygiene(tmp_path):
    env = make(tmp_path)
    page = env.client.get("/profiles")
    form = re.search(
        r'<form[^>]*class="stack cred-form"[^>]*>.*?</form>', page.text, re.DOTALL
    ).group(0)
    assert 'autocomplete="off"' in form.split(">")[0]
    password = re.search(r'<input name="password"[^>]*>', form).group(0)
    assert 'type="password"' in password and 'autocomplete="new-password"' in password
    ident = re.search(r'<input name="id_number"[^>]*>', form).group(0)
    assert 'inputmode="numeric"' in ident
    assert " value=" not in password and " value=" not in ident
    assert page.headers["cache-control"] == "no-store"
    # the phone layout: the form lives inside the labelled "member login" section
    assert re.search(
        r'<section class="p-sec p-member">.*<details class="cred"', page.text, re.DOTALL
    )


def test_security_headers_everywhere_and_no_store_on_profile_pages(tmp_path):
    env = make(tmp_path)
    for path in ("/", "/profiles", "/findings", "/static/style.css", "/healthz"):
        r = env.client.get(path)
        assert r.headers["referrer-policy"] == "same-origin", path
        assert r.headers["x-content-type-options"] == "nosniff", path
    assert "no-store" not in env.client.get("/").headers.get("cache-control", "")
    r = env.client.post("/profiles/1/credentials", data={"id_number": "1", "password": ""})
    assert r.headers["cache-control"] == "no-store"


def test_insecure_mode_warns_on_plain_http_and_logs_once_at_startup(tmp_path, caplog):
    env = make(tmp_path)
    page = env.client.get("/profiles").text
    assert shows(page, "profiles.insecure_warning") and 'role="alert"' in page
    https_page = make(tmp_path / "b", trusted_proxies=PROXIES, client=("10.1.1.1", 1))
    assert not shows(
        https_page.client.get("/profiles", headers=HTTPS).text, "profiles.insecure_warning"
    )

    from tor_finder import main

    caplog.set_level("WARNING", logger="tor_finder")
    main.build_app(
        {"TOR_FINDER_DB": str(tmp_path / "m.db"), "TOR_FINDER_CREDENTIALS_FORM": "insecure"}
    )
    assert [r.getMessage() for r in caplog.records if "plain HTTP" in r.getMessage()]
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1
    caplog.clear()
    main.build_app({"TOR_FINDER_DB": str(tmp_path / "m2.db")})
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    with pytest.raises(ValueError):
        main.build_app(
            {"TOR_FINDER_DB": str(tmp_path / "m3.db"), "TOR_FINDER_CREDENTIALS_FORM": "x"}
        )
    with pytest.raises(ValueError):
        main.build_app(
            {"TOR_FINDER_DB": str(tmp_path / "m4.db"), "TOR_FINDER_TRUSTED_PROXIES": "nope"}
        )


@pytest.mark.parametrize("lang", LANGS)
def test_off_mode_never_offers_or_accepts_the_form(tmp_path, caplog, lang):
    env = make(tmp_path, credentials_form="off")
    env.client.cookies.set("lang", lang)
    page = env.client.get("/profiles").text
    assert '/credentials"' not in page and shows(page, "error.cred_off", lang)
    r = post_creds(env)
    assert r.status_code == 403 and shows(r.text, "error.cred_off", lang)
    assert not (env.secrets_dir / "profile-1").exists()
    assert ID not in everything(r, caplog) and PW not in everything(r, caplog)


def test_https_mode_without_trusted_proxies_is_unavailable_even_with_the_header(tmp_path):
    env = make(tmp_path, credentials_form="https")  # the default deployment: nothing trusted
    page = env.client.get("/profiles", headers=HTTPS).text
    assert shows(page, "error.cred_proxy") and 'action="/profiles/1/credentials"' not in page
    r = post_creds(env, headers=HTTPS)
    assert r.status_code == 403 and shows(r.text, "error.cred_proxy")
    assert not (env.secrets_dir / "profile-1").exists()


def test_https_mode_untrusted_peer_sending_the_header_is_refused(tmp_path):
    env = make(tmp_path, credentials_form="https", trusted_proxies=PROXIES, client=("192.0.2.7", 1))
    assert post_creds(env, headers=HTTPS).status_code == 403


@pytest.mark.parametrize("peer", ["10.20.30.40", "fd00::5"])  # CIDR match, IPv6 peer
def test_https_mode_trusted_peer_with_https_is_accepted(tmp_path, peer):
    env = make(tmp_path, credentials_form="https", trusted_proxies=PROXIES, client=(peer, 1))
    page = env.client.get("/profiles", headers=HTTPS).text
    assert 'action="/profiles/1/credentials"' in page and "cred-unavailable" not in page
    assert post_creds(env, headers=HTTPS).status_code == 303
    assert (env.secrets_dir / "profile-1").exists()


@pytest.mark.parametrize("headers", [{"X-Forwarded-Proto": "http"}, {}])
def test_https_mode_trusted_peer_reporting_http_is_refused(tmp_path, headers):
    env = make(tmp_path, credentials_form="https", trusted_proxies=PROXIES, client=("10.0.0.5", 1))
    assert shows(env.client.get("/profiles", headers=headers).text, "error.cred_http")
    r = post_creds(env, headers=headers)
    assert r.status_code == 403 and shows(r.text, "error.cred_http")
    assert not (env.secrets_dir / "profile-1").exists()


@pytest.mark.parametrize("lang", LANGS)
def test_unwritable_directory_hides_the_form_and_refuses_the_post(tmp_path, caplog, lang):
    env = make(tmp_path)
    env.client.cookies.set("lang", lang)
    env.secrets_dir.chmod(0o500)
    try:
        page = env.client.get("/profiles").text
        assert shows(page, "error.cred_unwritable", lang) and '/credentials"' not in page
        r = post_creds(env)
        assert r.status_code == 403 and shows(r.text, "error.cred_unwritable", lang)
        assert ID not in everything(r, caplog)
    finally:
        env.secrets_dir.chmod(0o700)
    assert not (env.secrets_dir / "profile-1").exists()


def test_same_origin_check_trusts_x_forwarded_host_only_from_a_trusted_peer(tmp_path):
    origin = {"Origin": "https://tor.example.org", "Host": "app:8080"}
    forwarded = {**origin, "X-Forwarded-Host": "tor.example.org"}
    trusted = make(tmp_path / "a", trusted_proxies=PROXIES, client=("10.0.0.5", 1))
    assert (
        trusted.client.post("/profiles", data={"name": "Eli"}, headers=forwarded).status_code == 303
    )
    assert trusted.client.post("/profiles", data={"name": "Eli"}, headers=origin).status_code == 403
    untrusted = make(tmp_path / "b", trusted_proxies=PROXIES, client=("192.0.2.7", 1))
    assert (
        untrusted.client.post("/profiles", data={"name": "Eli"}, headers=forwarded).status_code
        == 403
    )
    plain = make(tmp_path / "c")
    same = {"Origin": "http://testserver", "Host": "testserver"}
    assert plain.client.post("/profiles", data={"name": "Eli"}, headers=same).status_code == 303


def test_login_test_button_is_hidden_when_the_provider_lacks_the_method(tmp_path):
    env = make(tmp_path)
    post_creds(env)
    page = env.client.get("/profiles").text
    assert "/member/test" not in page
    r = env.client.post("/profiles/1/member/test")
    assert r.status_code == 400 and shows(r.text, "error.cred_test_unavailable")


@pytest.mark.parametrize("lang", LANGS)
def test_login_test_button_with_a_provider_that_can_verify(tmp_path, lang):
    env = make(tmp_path, verifying=True)
    env.client.cookies.set("lang", lang)
    assert "/member/test" not in env.client.get("/profiles").text  # no login yet
    post_creds(env)
    assert 'action="/profiles/1/member/test"' in env.client.get("/profiles").text

    r = env.client.post("/profiles/1/member/test")
    assert r.headers[
        "location"
    ] == "/profiles?notice=login_ok&profile=1" and env.detail.verified == ["profile-1"]
    assert shows(env.client.get(r.headers["location"]).text, "notice.login_ok", lang)

    env.detail.outcome = ProviderError("login for 'profile-1' rate-limited; retry in 30s")
    r = env.client.post("/profiles/1/member/test")
    assert r.headers["location"].split("&")[0].endswith("login_busy")
    assert shows(env.client.get(r.headers["location"]).text, "notice.login_busy", lang)
    assert env.service.get_profile(1).member_login_blocked is False

    env.detail.outcome = ProviderError("portal down")
    assert (
        env.client.post("/profiles/1/member/test")
        .headers["location"]
        .split("&")[0]
        .endswith("login_error")
    )

    env.detail.outcome = ProviderAuthError("rejected")
    r = env.client.post("/profiles/1/member/test")
    assert r.headers["location"].split("&")[0].endswith("login_failed")
    assert env.service.get_profile(1).member_login_blocked is True
    page = env.client.get("/profiles").text
    assert "/member/test" not in page and "/member/reset" in page  # blocked: reset first


@pytest.mark.parametrize("lang", LANGS)
def test_profiles_page_states_in_every_language_without_raw_keys(tmp_path, lang):
    env = make(tmp_path, verifying=True)
    env.secret("maccabi-owner")
    env.service.create_profile("Owner", credentials_secret="maccabi-owner")
    env.service.create_profile("Ghost")
    env.service.create_profile("Plain")  # no login at all
    post_creds(env)  # profile 1: app file
    with env.sf() as s:  # profile 3 points at a file that is gone
        from tor_finder.core.models import Profile

        s.get(Profile, 3).credentials_secret = "gone-file"
        s.commit()
    env.client.cookies.set("lang", lang)
    page = env.client.get("/profiles").text
    for key, params in (("profiles.state_app", {"date": "22.11.2026 12:00"}),
                        ("profiles.state_external", {}), ("profiles.member_missing", {}),
                        ("profiles.member_intro", {}), ("btn.cred_replace", {}), ("btn.cred_set", {}),
                        ("btn.cred_remove", {}), ("btn.login_test", {})):  # fmt: skip
        assert shows(page, key, lang, **params), key
    assert "gone-file" not in page and "maccabi-owner" not in page  # no file names anywhere
    for key in catalogue("en"):
        assert key not in page, key
    for key in (
        "profiles.id_label",
        "profiles.password_label",
        "btn.cred_save",
        "profiles.cred_note",
    ):
        assert shows(page, key, lang), key


def test_removed_secret_name_field_and_keys_are_gone(tmp_path):
    env = make(tmp_path)
    page = env.client.get("/profiles").text
    assert 'name="credentials_secret"' not in page and "maccabi-owner" not in page
    assert env.client.post("/profiles/1/member", data={"credentials_secret": "x"}).status_code in (
        404,
        405,
    )
    for lang in LANGS:
        keys = catalogue(lang)
        for gone in ("profiles.secret_label", "profiles.secret_help", "error.secret_name",
                     "error.secret_missing", "profiles.member_ok", "profiles.member_heading"):  # fmt: skip
            assert gone not in keys
    assert tr("profiles.member_intro")
