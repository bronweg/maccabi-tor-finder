"""Trusted-proxy logic and the credentials-form policy.

Forwarded headers are believed only when the TCP peer is in ``TOR_FINDER_TRUSTED_PROXIES``;
nothing is trusted globally. (``uvicorn`` runs with ``proxy_headers=False`` so that the peer
seen here is the real one.)
"""

from __future__ import annotations

import ipaddress
from collections.abc import Mapping
from typing import Any

from tor_finder.core.access import Principal
from tor_finder.core.service import normalize_username

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

FORM_OFF = "off"
FORM_HTTPS = "https"
FORM_INSECURE = "insecure"
FORM_MODES = (FORM_OFF, FORM_HTTPS, FORM_INSECURE)

AUTH_NONE = "none"
AUTH_FORWARD = "forward"
AUTH_MODES = (AUTH_NONE, AUTH_FORWARD)
DEFAULT_ADMIN_GROUPS = ("admins",)


class ConfigError(ValueError):
    """A start-up configuration the application refuses to run with."""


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


# ---------------------------------------------------------------- identity


def parse_auth_mode(value: str | None) -> str:
    mode = (value or AUTH_NONE).strip().lower()
    if mode not in AUTH_MODES:
        raise ConfigError("TOR_FINDER_AUTH must be one of: none, forward")
    return mode


def parse_groups(value: str | None) -> tuple[str, ...]:
    """``"a, b,,c"`` -> ``("a", "b", "c")``."""
    return tuple(g for g in (part.strip() for part in (value or "").split(",")) if g)


def parse_admin_groups(value: str | None) -> tuple[str, ...]:
    """``TOR_FINDER_ADMIN_GROUPS``; unset means ``admins``, an empty value means no administrators."""
    return DEFAULT_ADMIN_GROUPS if value is None else parse_groups(value)


def make_principal(
    username: str, groups: tuple[str, ...], admin_groups: tuple[str, ...]
) -> Principal:
    return Principal(
        username=username,
        is_admin=any(g in admin_groups for g in groups),
        groups=groups,
        enforced=True,
    )


def parse_dev_identity(value: str | None, admin_groups: tuple[str, ...]) -> Principal | None:
    """``"user:group1,group2"`` -> a principal. Raises ``ConfigError`` on a malformed value."""
    if not (value or "").strip():
        return None
    name, _, groups = value.partition(":")  # type: ignore[union-attr]
    username = normalize_username(name)
    if username is None:
        raise ConfigError("TOR_FINDER_DEV_IDENTITY must look like user:group1,group2")
    return make_principal(username, parse_groups(groups), admin_groups)


def validate_auth_config(mode: str, trusted: tuple[IPNetwork, ...]) -> None:
    if mode == AUTH_FORWARD and not trusted:
        raise ConfigError(
            "TOR_FINDER_AUTH=forward needs TOR_FINDER_TRUSTED_PROXIES (the address of the "
            "authenticating reverse proxy); without it every request would be refused"
        )


def _last_header(values: list[str]) -> str:
    """The last occurrence of a repeated header (the one the nearest proxy set)."""
    return values[-1].strip() if values else ""


def identity_from_request(
    headers: Any,
    peer: str | None,
    trusted: tuple[IPNetwork, ...],
    admin_groups: tuple[str, ...],
) -> Principal | None:
    """The forwarded identity, or ``None`` (refuse the request).

    ``Remote-User`` and ``Remote-Groups`` count only from a trusted peer; from any other peer
    they are never read. A missing, empty or malformed user name gives ``None``.
    """
    if not peer_is_trusted(peer, trusted):
        return None
    username = normalize_username(_last_header(headers.getlist("remote-user")))
    if username is None:
        return None
    groups = parse_groups(_last_header(headers.getlist("remote-groups")))
    return make_principal(username, groups, admin_groups)
