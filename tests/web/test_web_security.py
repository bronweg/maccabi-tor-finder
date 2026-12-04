"""Trusted-proxy logic: forwarded headers are believed only from trusted peers."""

import pytest

from tor_finder.web import security as sec

TRUSTED = sec.parse_trusted_proxies("10.0.0.5, 172.18.0.0/16 ,fd00::/8")


def test_parse_trusted_proxies():
    assert sec.parse_trusted_proxies(None) == () and sec.parse_trusted_proxies(" , ") == ()
    assert len(TRUSTED) == 3
    for bad in ("not-an-ip", "10.0.0.5/99", "10.0.0.5;1.2.3.4"):
        with pytest.raises(ValueError):
            sec.parse_trusted_proxies(bad)


@pytest.mark.parametrize(
    ("peer", "expected"),
    [
        ("10.0.0.5", True),
        ("10.0.0.6", False),
        ("172.18.4.9", True),  # CIDR match
        ("172.19.0.1", False),
        ("fd12::1", True),  # IPv6 peer in an IPv6 CIDR
        ("fe80::1", False),
        ("::ffff:10.0.0.5", True),  # IPv4-mapped IPv6 peer
        ("::1", False),
        ("testclient", False),
        ("", False),
        (None, False),
    ],
)
def test_peer_is_trusted(peer, expected):
    assert sec.peer_is_trusted(peer, TRUSTED) is expected


def test_nobody_is_trusted_by_default():
    assert sec.peer_is_trusted("127.0.0.1", ()) is False


def test_scheme_comes_from_the_header_only_for_a_trusted_peer():
    https = {"x-forwarded-proto": "https"}
    assert sec.request_scheme(https, "10.0.0.5", TRUSTED) == "https"
    assert sec.request_scheme({"x-forwarded-proto": "http"}, "10.0.0.5", TRUSTED) == "http"
    assert sec.request_scheme(https, "10.0.0.99", TRUSTED) == "http"  # untrusted peer
    assert sec.request_scheme(https, "10.0.0.5", ()) == "http"  # no proxy configured
    assert sec.request_scheme({}, "10.0.0.5", TRUSTED) == "http"
    assert sec.request_scheme({"x-forwarded-proto": "ftp"}, "10.0.0.5", TRUSTED) == "http"
    # a client-supplied first value cannot override what the nearest proxy appended
    assert sec.request_scheme({"x-forwarded-proto": "https, http"}, "10.0.0.5", TRUSTED) == "http"
    assert sec.request_scheme({"x-forwarded-proto": "http, HTTPS"}, "10.0.0.5", TRUSTED) == "https"


def test_host_comes_from_the_forwarded_header_only_for_a_trusted_peer():
    headers = {"host": "app:8080", "x-forwarded-host": "tor.example.org"}
    assert sec.request_host(headers, "10.0.0.5", TRUSTED) == "tor.example.org"
    assert sec.request_host(headers, "10.0.0.99", TRUSTED) == "app:8080"
    assert sec.request_host({"host": "app:8080"}, "10.0.0.5", TRUSTED) == "app:8080"
    assert sec.request_host({}, None, TRUSTED) == ""


def block(mode, headers=None, peer="10.0.0.5", writable=True):
    return sec.credentials_form_block(mode, headers or {}, peer, TRUSTED, writable)


def test_form_policy_per_mode():
    https = {"x-forwarded-proto": "https"}
    assert block("off", https) == sec.REASON_OFF
    assert block("off", https, writable=False) == sec.REASON_OFF
    assert block("https", https, writable=False) == sec.REASON_UNWRITABLE
    assert block("https", https) is None
    assert block("https", {"x-forwarded-proto": "http"}) == sec.REASON_HTTP
    assert block("https", {}) == sec.REASON_HTTP
    assert block("https", https, peer="10.9.9.9") == sec.REASON_PROXY  # untrusted peer sends it
    assert block("https", https, peer="fd12::7") is None  # IPv6 peer
    assert block("insecure", {}, peer="203.0.113.9") is None  # plain HTTP, anyone
    assert block("insecure", {}, writable=False) == sec.REASON_UNWRITABLE


def test_parse_form_mode():
    assert sec.parse_form_mode(None) == "https" and sec.parse_form_mode(" Insecure ") == "insecure"
    assert sec.parse_form_mode("off") == "off"
    with pytest.raises(ValueError):
        sec.parse_form_mode("yes")
