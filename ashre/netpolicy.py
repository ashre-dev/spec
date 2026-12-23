"""Outbound URL safety policy (SSRF defence) shared by vendor callbacks and registry fetches.

A service that makes HTTP requests to URLs supplied by someone else (a buyer's ``callback_url``, a
registrant's ``mcp_endpoint``) must not become a proxy into private networks. ``check_outbound_url``
refuses:

* non-http(s) schemes and URLs with credentials;
* ``localhost`` and ``*.localhost``;
* IP literals that are not globally routable, including IPv4 shorthand spellings that resolvers accept
  (``127.1``, ``2130706433``, ``0x7f000001``, ``0177.0.0.1``) and IPv4-mapped IPv6;
* host names whose resolved addresses include any non-public address (all of them are checked).

Development stacks pass ``allow_private=True`` (everything runs on localhost or ``*.test`` hosts).
Residual risk: a name that changes between this check and the connection (DNS rebinding) is not
pinned; callers should also use short timeouts and never follow redirects.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from typing import Callable
from urllib.parse import urlparse

__all__ = ["UnsafeUrl", "check_outbound_url", "parse_ip_literal", "is_public_address"]

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str, int], list[str]]

_IPV4_SHORTHAND = re.compile(r"^(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+)){0,3}$", re.IGNORECASE)


class UnsafeUrl(ValueError):
    """The URL is not safe to request from this service."""


def parse_ip_literal(host: str) -> IPAddress | None:
    """The address a host string denotes as an IP literal (incl. IPv4 shorthand), else ``None``."""
    h = host.strip("[]").lower()
    try:
        return ipaddress.ip_address(h)
    except ValueError:
        pass
    if _IPV4_SHORTHAND.fullmatch(h):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(h))
        except OSError:
            return None
    return None


def is_public_address(ip: IPAddress) -> bool:
    """True when ``ip`` is globally routable (and not an IPv4-mapped private address)."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global) and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified)


def _default_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


def check_outbound_url(
    url: str,
    *,
    allow_private: bool = False,
    resolve: bool = True,
    resolver: Resolver | None = None,
) -> list[str]:
    """Raise ``UnsafeUrl`` unless ``url`` is safe to request. Returns the checked addresses (empty when
    the host was not resolved, e.g. ``allow_private`` or ``resolve=False``)."""
    try:
        u = urlparse(url)
    except ValueError as exc:
        raise UnsafeUrl(f"unparsable URL: {exc}") from exc
    if u.scheme not in ("http", "https"):
        raise UnsafeUrl("only http and https URLs are allowed")
    if u.username is not None or u.password is not None:
        raise UnsafeUrl("URLs must not contain credentials")
    host = u.hostname
    if not host:
        raise UnsafeUrl("URL has no host")
    if allow_private:
        return []
    lowered = host.lower().rstrip(".")
    if lowered == "localhost" or lowered.endswith(".localhost"):
        raise UnsafeUrl("localhost is not allowed")
    literal = parse_ip_literal(lowered)
    if literal is not None:
        if not is_public_address(literal):
            raise UnsafeUrl(f"address {literal} is not publicly routable")
        return [str(literal)]
    if not resolve:
        return []
    try:
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeUrl("invalid port") from exc
    try:
        addresses = (resolver or _default_resolver)(lowered, port)
    except (OSError, UnicodeError) as exc:
        raise UnsafeUrl(f"cannot resolve {host}: {exc}") from exc
    if not addresses:
        raise UnsafeUrl(f"{host} resolves to no address")
    for addr in addresses:
        ip = parse_ip_literal(addr.split("%")[0])
        if ip is None or not is_public_address(ip):
            raise UnsafeUrl(f"{host} resolves to non-public address {addr}")
    return addresses
