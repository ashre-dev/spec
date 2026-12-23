"""Registry test harness: the registry plus fake vendors on one shared ``RoutingTransport``."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from ashre.registry import create_registry_app
from ashre.testing import RoutingTransport, routed_client

from .fake_vendor import FakeVendor

REGISTRY = "http://registry.test"


@dataclass
class Env:
    http: httpx.AsyncClient
    transport: RoutingTransport
    app: Any
    clock: Any
    vendors: dict[str, FakeVendor] = field(default_factory=dict)

    def vendor(self, vendor_id: str, origin: str | None = None, **kwargs: Any) -> FakeVendor:
        v = FakeVendor(vendor_id, origin or f"http://{vendor_id}.test", self.clock, **kwargs)
        self.transport.mount(v.origin, v.app)
        self.vendors[vendor_id] = v
        return v

    async def register(self, vendor: FakeVendor, **overrides: Any) -> httpx.Response:
        return await self.http.post(f"{REGISTRY}/v2/vendors", json=vendor.manifest(**overrides))

    async def verify(self, vendor_id: str) -> httpx.Response:
        return await self.http.post(f"{REGISTRY}/v2/vendors/{vendor_id}/verify")

    async def get(self, path: str, **kwargs: Any) -> httpx.Response:
        return await self.http.get(f"{REGISTRY}{path}", **kwargs)

    async def post(self, path: str, **kwargs: Any) -> httpx.Response:
        return await self.http.post(f"{REGISTRY}{path}", **kwargs)

    async def onboard(self, vendor: FakeVendor) -> dict[str, Any]:
        """Register and verify; returns the verified record."""
        assert (await self.register(vendor)).status_code in (200, 201)
        r = await self.verify(vendor.vendor_id)
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture
async def env(clock):
    """Registry on ``*.test`` hosts: private URLs allowed (dev mode), dev keys refused (fakes use test keys)."""
    http, transport = routed_client()
    app = create_registry_app(clock=clock, http_client=http, allow_private_urls=True)
    transport.mount(REGISTRY, app)
    yield Env(http=http, transport=transport, app=app, clock=clock)
    await http.aclose()
    app.state.store.close()


@pytest.fixture
def kestrel(env) -> FakeVendor:
    return env.vendor("kestrel-outdoor", name="Kestrel Outdoor Co.",
                      description="Waterproof jackets, hiking boots and camping gear for the Nordics.",
                      categories=["jackets", "footwear", "camping"], ships_to=["FI", "SE", "NO", "DK", "EE", "DE"])


def assert_error(r: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert r.status_code == status, r.text
    body = r.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message", "details"}
    assert body["error"]["code"] == code
    return body["error"]
