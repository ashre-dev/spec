"""Fixtures for the vendor platform tests: a small fixture catalog and an in-process harness.

The harness wires one vendor app to an ``InMemoryPaymentLedger`` and a ``RoutingTransport`` (so
callback receivers and MCP clients run in-process), all on the shared ``FrozenClock``.
"""

from __future__ import annotations

import itertools
from typing import Any

import httpx
import pytest

from ashre.mcp import McpClient
from ashre.payments.fake import InMemoryPaymentLedger
from ashre.protocol import money
from ashre.protocol.clock import FrozenClock
from ashre.protocol.models import (
    CheckoutParams,
    CreateQuoteParams,
    PaymentIntent,
    PaymentTerms,
    ProductInput,
    ShippingAddress,
)
from ashre.seed.models import ShippingPolicy, VolumeTier
from ashre.testing import RoutingTransport, test_keypair
from ashre.vendor import VendorConfig, create_vendor_app

VENDOR_ID = "test-outdoor"
ORIGIN = "http://vendor.test"
ACCOUNT = "acct_test_outdoor"
ADMIN_KEY = "test-admin-key"
ADMIN = {"X-Admin-Key": ADMIN_KEY}
PUBLIC_TEST_ADDRESS = "93.184.216.34"


def fake_resolver(host: str, port: int) -> list[str]:
    """DNS stand-in for the callback URL policy: ``*.test`` hosts resolve to a public address, nothing
    else resolves. Tests never touch real DNS."""
    if host.endswith(".test"):
        return [PUBLIC_TEST_ADDRESS]
    raise OSError(f"{host}: unknown host (tests never resolve real names)")


ADDRESS = {"name": "Aino Buyer", "line1": "Mannerheimintie 1", "city": "Helsinki", "postal_code": "00100",
           "country": "FI"}


def product(sku: str, name: str, category: str, price: str, stock: int = 10, **kw: Any) -> ProductInput:
    """A fixture ``ProductInput`` priced in EUR."""
    return ProductInput(sku=sku, name=name, category=category, price=price, currency="EUR", stock=stock, **kw)


def fixture_products() -> list[ProductInput]:
    """Fourteen products over four categories, with one out-of-stock item and one restricted destination."""
    return [
        product("JKT-SHELL-01", "Fjell Waterproof Shell Jacket", "jackets", "179.00", 8,
                tags=["waterproof", "shell", "hiking"], brand="Kestrel",
                description="Three-layer shell for wet Nordic hikes.",
                attributes={"color": "red", "membrane": "Gore-Tex"}),
        product("JKT-SHELL-02", "Fjell Waterproof Shell Jacket II", "jackets", "189.00", 5,
                tags=["waterproof", "shell"], brand="Kestrel", description="Updated shell with pit zips."),
        product("JKT-DOWN-01", "Aurora Down Jacket", "jackets", "229.00", 4, tags=["down", "insulated", "winter"],
                description="Warm 700-fill down for dry cold."),
        product("JKT-FLEECE-01", "Tundra Fleece Jacket", "jackets", "79.00", 12, tags=["fleece", "midlayer"]),
        product("JKT-RAIN-01", "Drizzle Packable Rain Jacket", "jackets", "59.00", 0, tags=["waterproof", "packable"]),
        product("BOOT-HIKE-01", "Ridge Waterproof Hiking Boot", "footwear", "149.00", 6,
                tags=["waterproof", "hiking", "leather"]),
        product("BOOT-TRAIL-01", "Trail Runner Shoe", "footwear", "119.00", 10, tags=["running", "trail"]),
        product("TENT-2P-01", "Lynx 2-Person Tent", "camping", "299.00", 3, tags=["tent", "backpacking"],
                ships_to=["FI", "SE"]),
        product("TENT-3P-01", "Lynx 3-Person Tent", "camping", "349.00", 2, tags=["tent"]),
        product("STOVE-01", "Ember Camp Stove", "camping", "49.00", 20, tags=["stove", "cooking"]),
        product("SOCK-WOOL-01", "Merino Hiking Socks", "accessories", "14.90", 100, tags=["merino", "wool", "socks"]),
        product("BOTTLE-01", "Steel Water Bottle 1L", "accessories", "24.00", 50, brand="Fjällgård",
                attributes={"volume_l": 1}),
        product("LAMP-01", "Nordlys Headlamp", "accessories", "39.00", 15, attributes={"lumens": "400 lumen"}),
        product("WARMER-01", "Hand Warmer Sachet", "accessories", "0.10", 500, tags=["warmer", "winter"]),
    ]


def make_config(**overrides: Any) -> VendorConfig:
    """The fixture vendor config; keyword arguments override fields."""
    base: dict[str, Any] = dict(
        vendor_id=VENDOR_ID,
        name="Test Outdoor Co.",
        description="Fixture vendor for the vendor platform tests.",
        categories=["jackets", "footwear", "camping", "accessories"],
        ships_to=["FI", "SE", "NO", "EE"],
        currency="EUR",
        base_url=ORIGIN,
        access_price="0.05",
        payment=PaymentTerms(account_id=ACCOUNT, methods=["card", "upi", "bank_transfer"]),
        shipping=ShippingPolicy(flat="6.90", free_over="150.00", per_country={"NO": "19.90"}),
        volume_discounts=[VolumeTier(min_quantity=10, percent=5), VolumeTier(min_quantity=50, percent=12)],
        admin_key=ADMIN_KEY,
        contact_email="ops@test-outdoor.example",
        seed_products=fixture_products(),
        dev_mode=True,  # fixture vendor: the derivable dev key is fine (PLAN §4.13.15)
    )
    base.update(overrides)
    return VendorConfig(**base)


class Harness:
    """One vendor app plus a payment ledger, transport and helpers."""

    def __init__(self, config: VendorConfig, clock: FrozenClock) -> None:
        self.config = config
        self.clock = clock
        self.ledger = InMemoryPaymentLedger(clock)
        self.transport = RoutingTransport()
        self.http = httpx.AsyncClient(transport=self.transport, timeout=10.0)
        self.key = test_keypair(config.vendor_id)
        self.app = create_vendor_app(config, clock=clock, http_client=self.http,
                                     gateway=self.ledger.gateway(config.payment.account_id), keypair=self.key,
                                     url_resolver=fake_resolver)
        self.transport.mount(config.base_url, self.app)
        self.service = self.app.state.service
        self.catalog = self.service.catalog
        self._keys = itertools.count(1)

    # ----------------------------------------------------------------- payments & access

    def pay_access(self, payer: str = "buyer-1", *, amount: str | None = None, method: str = "card",
                   **metadata: str) -> PaymentIntent:
        meta = {"purpose": "access", "vendor_id": self.config.vendor_id, **metadata}
        return self.ledger.create(amount_minor=money.to_minor(amount or self.config.access_price, "EUR"),
                                  currency="EUR", destination=self.config.payment.account_id, method=method,
                                  payer_id=payer, metadata=meta)

    async def token(self, payer: str = "buyer-1") -> str:
        grant = await self.service.redeem_access(self.pay_access(payer).id)
        return grant.access_token

    def pay_order(self, quote: dict[str, Any], payer: str = "buyer-1", *, method: str = "card",
                  amount: str | None = None, currency: str | None = None, destination: str | None = None,
                  **metadata: str) -> PaymentIntent:
        meta = {"purpose": "order", "vendor_id": self.config.vendor_id, "quote_id": quote["quote_id"], **metadata}
        cur = currency or quote["currency"]
        return self.ledger.create(amount_minor=money.to_minor(amount or quote["total"], cur), currency=cur,
                                  destination=destination or self.config.payment.account_id, method=method,
                                  payer_id=payer, metadata=meta)

    # ----------------------------------------------------------------- commerce helpers

    def quote(self, items: dict[str, int], ships_to: str = "FI", payer: str = "buyer-1", **kw: Any) -> dict[str, Any]:
        params = CreateQuoteParams(items=[{"sku": s, "quantity": q} for s, q in items.items()], ships_to=ships_to, **kw)
        return self.service.create_quote(params, payer)

    def next_key(self) -> str:
        return f"idem-{next(self._keys):06d}"

    def checkout_params(self, quote: dict[str, Any], payment_reference: str, *, key: str | None = None,
                        reservation_id: str | None = None, callback_url: str | None = None,
                        country: str | None = None) -> CheckoutParams:
        address = ShippingAddress(**{**ADDRESS, "country": country or quote["ships_to"]})
        return CheckoutParams(quote_id=quote["quote_id"], reservation_id=reservation_id,
                              payment_reference=payment_reference, shipping=address,
                              idempotency_key=key or self.next_key(), callback_url=callback_url)

    async def buy(self, items: dict[str, int], payer: str = "buyer-1", *, reserve: bool = True,
                  method: str = "card", callback_url: str | None = None, ships_to: str = "FI") -> dict[str, Any]:
        quote = self.quote(items, ships_to=ships_to, payer=payer)
        reservation_id = self.service.reserve(quote["quote_id"], payer).reservation_id if reserve else None
        intent = self.pay_order(quote, payer, method=method)
        params = self.checkout_params(quote, intent.id, reservation_id=reservation_id, callback_url=callback_url)
        return await self.service.checkout(params, payer)

    def available(self, sku: str) -> int:
        return self.catalog.get_product(sku).available

    # ----------------------------------------------------------------- transports

    def mcp(self, token: str | None = None, wire: list | None = None) -> McpClient:
        return McpClient(self.config.mcp_endpoint, self.http, access_token=token, clock=self.clock,
                         on_wire=wire.append if wire is not None else None)

    async def admin(self, method: str, path: str, **kw: Any) -> httpx.Response:
        headers = {**ADMIN, **kw.pop("headers", {})}
        return await self.http.request(method, f"{self.config.base_url}{path}", headers=headers, **kw)

    @property
    def public_jwk(self) -> dict[str, str]:
        return self.key.public_jwk()

    async def close(self) -> None:
        await self.http.aclose()
        self.service.close()


@pytest.fixture
async def h(clock: FrozenClock):
    """A harness over the fixture catalog."""
    harness = Harness(make_config(), clock)
    yield harness
    await harness.close()


@pytest.fixture
async def make_harness(clock: FrozenClock):
    """Factory for harnesses with config overrides, e.g. ``make_harness(policies=Policies(...))``."""
    created: list[Harness] = []

    def factory(**overrides: Any) -> Harness:
        harness = Harness(make_config(**overrides), clock)
        created.append(harness)
        return harness

    yield factory
    for harness in created:
        await harness.close()


def seed_harness(vendor_id: str, clock: FrozenClock, **overrides: Any) -> Harness:
    """A harness over a real seed catalog (``voltline-components``, ``kestrel-outdoor``)."""
    config = VendorConfig.from_seed(vendor_id, f"http://{vendor_id}.test", admin_key=ADMIN_KEY)
    if overrides:
        config = config.model_copy(update=overrides)
    return Harness(config, clock)


@pytest.fixture
async def voltline(clock: FrozenClock):
    """Voltline Components booted from its generator (~606 SKUs)."""
    harness = seed_harness("voltline-components", clock)
    yield harness
    await harness.close()


@pytest.fixture
async def kestrel(clock: FrozenClock):
    """Kestrel Outdoor booted from its JSON seed (~121 SKUs)."""
    harness = seed_harness("kestrel-outdoor", clock)
    yield harness
    await harness.close()
