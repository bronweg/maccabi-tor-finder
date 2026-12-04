"""Trusted-proxy logic and the credentials-form policy.

Forwarded headers are believed only when the TCP peer is in ``TOR_FINDER_TRUSTED_PROXIES``;
nothing is trusted globally. (``uvicorn`` runs with ``proxy_headers=False`` so that the peer
seen here is the real one.)
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

FORM_OFF = "off"
FORM_HTTPS = "https"
FORM_INSECURE = "insecure"
FORM_MODES = (FORM_OFF, FORM_HTTPS, FORM_INSECURE)

# Reasons the credentials form is unavailable (the web layer maps them to catalogue keys).
REASON_OFF = "off"
REASON_UNWRITABLE = "unwritable"
REASON_PROXY = "proxy"  # not reached through a trusted proxy
REASON_HTTP = "http"  # a trusted proxy reports plain HTTP


def parse_trusted_proxies(value: str | None) -> tuple[IPNetwork, ...]:
    """``"10.0.0.5, 172.18.0.0/16, ::1"`` -> networks. Raises ``ValueError`` on a bad entry."""
    networks: list[IPNetwork] = []
    for part in (value or "").split(","):
        part = part.strip()
        if part:
            networks.append(ipaddress.ip_network(part, strict=False))
    return tuple(networks)


def parse_form_mode(value: str | None) -> str:
    mode = (value or FORM_HTTPS).strip().lower()
    if mode not in FORM_MODES:
        raise ValueError("TOR_FINDER_CREDENTIALS_FORM must be one of: off, https, insecure")
    return mode


def peer_is_trusted(peer: str | None, trusted: tuple[IPNetwork, ...]) -> bool:
    """True if ``peer`` (the TCP peer address) lies in one of the trusted networks."""
    if not peer or not trusted:
        return False
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:  # a hostname, a unix socket, "testclient": never trusted
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return any(address.version == net.version and address in net for net in trusted)


def _last(value: str | None) -> str:
    """Last element of a comma-separated header: the one the nearest proxy added."""
    return (value or "").split(",")[-1].strip()


def request_scheme(
    headers: Mapping[str, str], peer: str | None, trusted: tuple[IPNetwork, ...]
) -> str:
    """``"https"`` or ``"http"``. ``X-Forwarded-Proto`` counts only from a trusted peer."""
    if peer_is_trusted(peer, trusted):
        proto = _last(headers.get("x-forwarded-proto")).lower()
        if proto in ("http", "https"):
            return proto
    return "http"


def request_host(
    headers: Mapping[str, str], peer: str | None, trusted: tuple[IPNetwork, ...]
) -> str:
    """Host the client used. ``X-Forwarded-Host`` counts only from a trusted peer."""
    if peer_is_trusted(peer, trusted):
        forwarded = _last(headers.get("x-forwarded-host"))
        if forwarded:
            return forwarded
    return headers.get("host", "")


def credentials_form_block(
    mode: str,
    headers: Mapping[str, str],
    peer: str | None,
    trusted: tuple[IPNetwork, ...],
    writable: bool,
) -> str | None:
    """Why the credentials form must not be offered or accepted, or ``None`` if it may be."""
    if mode == FORM_OFF:
        return REASON_OFF
    if not writable:
        return REASON_UNWRITABLE
    if mode == FORM_INSECURE:
        return None
    if not peer_is_trusted(peer, trusted):
        return REASON_PROXY
    if request_scheme(headers, peer, trusted) != "https":
        return REASON_HTTP
    return None
