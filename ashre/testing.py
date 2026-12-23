"""Test and dev harness: run many ASHRE services in one process.

``RoutingTransport`` dispatches each request to an in-process ASGI app by origin, so a buyer agent,
registry, PSP and several vendors can talk to each other over "HTTP" with no sockets::

    transport = RoutingTransport()
    http = httpx.AsyncClient(transport=transport)
    psp_app = create_psp_app(...)
    vendor_app = create_vendor_app(cfg, http_client=http, ...)
    transport.mount("http://psp.test", psp_app)
    transport.mount("http://kestrel.test", vendor_app)

Apps may hold a reference to ``http`` before they are mounted, so services can call each other in
any direction. Lifespan events do not run; factories must initialise eagerly.
"""

from __future__ import annotations

from typing import Any, Mapping

import httpx

from .protocol.clock import FrozenClock, SystemClock  # re-exported for tests
from .protocol.crypto import KeyPair

__all__ = ["RoutingTransport", "routed_client", "test_keypair", "FrozenClock", "SystemClock"]


def _origin(url: httpx.URL) -> str:
    default = {"http": 80, "https": 443}.get(url.scheme)
    port = f":{url.port}" if url.port and url.port != default else ""
    return f"{url.scheme}://{url.host}{port}"


class RoutingTransport(httpx.AsyncBaseTransport):
    """An httpx transport that routes requests to ASGI apps keyed by origin."""

    def __init__(self, routes: Mapping[str, Any] | None = None, *, raise_app_exceptions: bool = True) -> None:
        """``raise_app_exceptions=False`` turns unhandled app errors into HTTP 500 like a real server."""
        self.raise_app_exceptions = raise_app_exceptions
        self._routes: dict[str, httpx.ASGITransport] = {}
        for origin, app in (routes or {}).items():
            self.mount(origin, app)

    def mount(self, origin: str, app: Any) -> None:
        url = httpx.URL(origin)
        self._routes[_origin(url)] = httpx.ASGITransport(app=app, raise_app_exceptions=self.raise_app_exceptions)

    def unmount(self, origin: str) -> None:
        """Remove an app — later requests to it fail like an unreachable host."""
        self._routes.pop(_origin(httpx.URL(origin)), None)

    @property
    def origins(self) -> list[str]:
        return list(self._routes)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        transport = self._routes.get(_origin(request.url))
        if transport is None:
            raise httpx.ConnectError(f"no in-process app mounted for {_origin(request.url)}", request=request)
        return await transport.handle_async_request(request)


def routed_client(routes: Mapping[str, Any] | None = None, *, timeout: float = 30.0) -> tuple[httpx.AsyncClient, RoutingTransport]:
    """An ``httpx.AsyncClient`` over a fresh ``RoutingTransport``; returns both."""
    transport = RoutingTransport(routes)
    return httpx.AsyncClient(transport=transport, timeout=timeout), transport


def test_keypair(owner: str, label: str = "test") -> KeyPair:
    """Deterministic Ed25519 key for tests (never for real deployments)."""
    return KeyPair.deterministic(owner, label)


test_keypair.__test__ = False  # not a pytest test
