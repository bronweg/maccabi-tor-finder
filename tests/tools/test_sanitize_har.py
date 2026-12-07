"""Tests for tools/sanitize_har.py using a fully synthetic HAR (no real data)."""

import base64
import importlib.util
import json
import os
import stat
from pathlib import Path
from urllib.parse import quote

import pytest

_PATH = Path(__file__).resolve().parents[2] / "tools" / "sanitize_har.py"
_spec = importlib.util.spec_from_file_location("sanitize_har", _PATH)
sh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sh)

FAKE_ID = "012345674"
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJmYWtlLXVzZXIifQ.ZmFrZXNpZ25hdHVyZTEyMw"  # gitleaks:allow (fake test token)
SAML_RAW = base64.b64encode(b"<samlp:Response>FAKEASSERTION" + b"x" * 400).decode()

SECRETS = [
    "Sup3rS3cretPw",
    "NestedPw123",
    "COOKIEHEADERSECRET",
    "COOKIEARRAYSECRET",
    "SETCOOKIESECRET",
    "BEARERSECRET99",
    "csrfsecretvalue",
    "querytokensecret",
    "relaystatesecret",
    "b64tokensecret",
    "otp-654321",
    "formsidsecret",
    "htmlsamlsecret",
    JWT,
    SAML_RAW,
    quote(SAML_RAW),
    "12345674",  # the fake ID, every form of it
]


def _hdr(name, value):
    return {"name": name, "value": value}


def _entry(**kw):
    base = {
        "startedDateTime": "2026-01-01T00:00:00.000Z",
        "time": 12.5,
        "request": {
            "method": "GET",
            "url": "https://example.test/api",
            "httpVersion": "HTTP/2",
            "headers": [],
            "cookies": [],
            "queryString": [],
            "headersSize": -1,
            "bodySize": 0,
        },
        "response": {
            "status": 200,
            "statusText": "OK",
            "httpVersion": "HTTP/2",
            "headers": [],
            "cookies": [],
            "content": {"size": 0, "mimeType": "application/json"},
            "redirectURL": "",
            "headersSize": -1,
            "bodySize": 0,
        },
        "timings": {"send": 1, "wait": 20, "receive": 3},
    }
    for k, v in kw.items():
        section, _, field = k.partition("__")
        base[section][field] = v
    return base


def make_har():
    b64_json = base64.b64encode(
        json.dumps(
            {
                "access_token": "b64tokensecret",
                "idNumber": FAKE_ID,
                "doctors": [{"name": "Dr Fake", "city": "Haifa"}],
            }
        ).encode()
    ).decode()
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n\x00\x00binary").decode()
    saml_form = f"SAMLResponse={quote(SAML_RAW)}&RelayState=relaystatesecret&lang=he"
    entries = [
        # login: form with password, otp, ID with 0- prefix, session id
        _entry(
            request__method="POST",
            request__url="https://example.test/login?lang=he&otp=otp-654321",
            request__queryString=[_hdr("lang", "he"), _hdr("otp", "otp-654321")],
            request__headers=[
                _hdr("User-Agent", "UA/1.0"),
                _hdr("Cookie", "foo=COOKIEHEADERSECRET; a=b"),
                _hdr("Authorization", "Bearer BEARERSECRET99"),
                _hdr("X-CSRF-Token", "csrfsecretvalue"),
                _hdr("X-User", "12345674"),
                _hdr(":authority", "example.test"),
            ],
            request__cookies=[_hdr("sid", "COOKIEARRAYSECRET")],
            request__postData={
                "mimeType": "application/x-www-form-urlencoded",
                "text": f"userId=0-{FAKE_ID}&Password=Sup3rS3cretPw&sid=formsidsecret&remember=1",
            },
            response__headers=[
                _hdr("Set-Cookie", "ASP.NET_SessionId=SETCOOKIESECRET; path=/"),
                _hdr("Content-Type", "application/json"),
            ],
            response__cookies=[_hdr("x", "SETCOOKIESECRET")],
            response__content={
                "size": 10,
                "mimeType": "application/json",
                "text": json.dumps(
                    {
                        "status": "ok",
                        "data": {"auth": {"jwt": JWT}, "list": [{"note": JWT}]},
                        "user": {"creds": {"password": "NestedPw123"}},
                        "count": 3,
                    }
                ),
            },
        ),
        # URL with ID and token; base64 JSON body; image body
        _entry(
            request__url=f"https://example.test/api/patients/{FAKE_ID}/visits?token=querytokensecret&sp=12",
            request__queryString=[_hdr("token", "querytokensecret"), _hdr("sp", "12")],
            response__content={
                "size": 99,
                "mimeType": "application/json",
                "text": b64_json,
                "encoding": "base64",
            },
        ),
        _entry(
            request__url="https://example.test/logo.png",
            response__content={
                "size": 9,
                "mimeType": "image/png",
                "text": png,
                "encoding": "base64",
            },
        ),
        # SAML post + HTML auto-submit form
        _entry(
            request__method="POST",
            request__url="https://idp.example.test/saml",
            request__postData={"mimeType": "application/x-www-form-urlencoded", "text": saml_form},
            response__content={
                "size": 5,
                "mimeType": "text/html",
                "text": '<form><input type="hidden" name="SAMLResponse" value="htmlsamlsecret">'
                '<input name="title" value="keep me"></form>',
            },
        ),
    ]
    return {"log": {"version": "1.2", "creator": {"name": "t", "version": "1"}, "entries": entries}}


@pytest.fixture
def result():
    har = make_har()
    out, counts = sh.sanitize_har(har, FAKE_ID)
    return har, out, counts


def test_no_secret_survives(result):
    _, out, _ = result
    blob = json.dumps(out, ensure_ascii=False)
    for secret in SECRETS:
        assert secret not in blob, f"leaked: {secret[:6]}..."
    assert "0-[ID]" not in blob  # prefix form is replaced as a whole


def test_input_not_mutated(result):
    har, _, _ = result
    assert har == make_har()


def test_structure_survives(result):
    _, out, counts = result
    entries = out["log"]["entries"]
    assert len(entries) == 4
    e0 = entries[0]
    assert e0["request"]["method"] == "POST"
    assert e0["request"]["url"].startswith("https://example.test/login?lang=he&otp=")
    assert e0["response"]["status"] == 200
    assert e0["timings"] == {"send": 1, "wait": 20, "receive": 3}
    headers = {h["name"]: h["value"] for h in e0["request"]["headers"]}
    assert headers["User-Agent"] == "UA/1.0"
    assert headers[":authority"] == "example.test"
    assert headers["Cookie"] == headers["Authorization"] == headers["X-CSRF-Token"] == "[REDACTED]"
    assert headers["X-User"] == "[ID]"
    assert e0["request"]["cookies"] == [] and e0["response"]["cookies"] == []
    assert "remember=1" in e0["request"]["postData"]["text"]
    body = json.loads(e0["response"]["content"]["text"])
    assert body["status"] == "ok" and body["count"] == 3
    assert body["data"]["list"][0]["note"] == "[JWT]"
    assert body["user"]["creds"]["password"] == "[REDACTED]"
    assert entries[1]["request"]["url"].endswith("sp=12")
    assert "/patients/[ID]/visits" in entries[1]["request"]["url"]
    for category in (
        "headers",
        "cookies",
        "query_params",
        "form_params",
        "json_fields",
        "html_inputs",
        "jwt",
        "national_id",
        "bodies_dropped",
    ):
        assert counts[category] > 0, category


def test_base64_bodies(result):
    _, out, _ = result
    c = out["log"]["entries"][1]["response"]["content"]
    assert "encoding" not in c
    data = json.loads(c["text"])
    assert data["access_token"] == "[REDACTED]"
    assert data["doctors"] == [{"name": "Dr Fake", "city": "Haifa"}]
    img = out["log"]["entries"][2]["response"]["content"]
    assert "text" not in img and "encoding" not in img and img["size"] == 9


def test_saml_and_html(result):
    _, out, _ = result
    saml = out["log"]["entries"][3]
    text = saml["request"]["postData"]["text"]
    assert "SAMLResponse=[REDACTED]" in text and "lang=he" in text
    html = saml["response"]["content"]["text"]
    assert 'name="title" value="keep me"' in html


def test_idempotent():
    once, _ = sh.sanitize_har(make_har(), FAKE_ID)
    twice, counts = sh.sanitize_har(once, FAKE_ID)
    assert twice == once
    assert sum(counts.values()) == 0


def test_without_id_keeps_non_secret_digits():
    out, counts = sh.sanitize_har(make_har(), None)
    assert counts["national_id"] == 0
    assert "token=[REDACTED]" in out["log"]["entries"][1]["request"]["url"]


def test_key_matching():
    for key in (
        "password",
        "Password",
        "access_token",
        "SAMLResponse",
        "ASP.NET_SessionId",
        "sid",
        "user_sid",
        "otp",
        "pwd",
        "pass",
        "userPass",
        "Signature",
    ):
        assert sh.is_secret_key(key), key
    for key in ("inside", "passport", "city", "specialty", "name"):
        assert not sh.is_secret_key(key), key


def test_short_id_rejected():
    with pytest.raises(ValueError):
        sh.sanitize_har(make_har(), "12")


def test_file_mode_and_cli(tmp_path, capsys):
    src, dst = tmp_path / "in.har", tmp_path / "out.har"
    src.write_text(json.dumps(make_har()), encoding="utf-8")
    assert sh.main([str(src), str(dst), "--no-id-prompt"]) == 0
    assert stat.S_IMODE(os.stat(dst).st_mode) == 0o600
    printed = capsys.readouterr().out
    for secret in SECRETS:
        assert secret not in printed
    assert "headers" in printed
    assert "Sup3rS3cretPw" not in dst.read_text(encoding="utf-8")
