"""Catalog continuity over the real protocol: ``InProcessStack`` (PSP + registry + seed vendors) and the
buyer's own building blocks (``TrustStore``, ``BuyerWallet``, ``VendorSession``, ``CatalogMirror``).

Merchant actions go through the vendor admin API (``stack.admin``); every buyer-side observation goes
through MCP tools, so these tests prove continuity end to end rather than against vendor internals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from ashre.buyer.mirror import CatalogMirror
from ashre.buyer.trust import TrustStore
from ashre.buyer.vendor_session import VendorSession
from ashre.buyer.wallet import Approval, BuyerWallet, QueryBudget
from ashre.protocol.models import CatalogInfo, Product
from ashre.seed.models import RefreshPlan
from ashre.seed.scenarios import refresh_plan
from ashre.stack import InProcessStack

VOLTLINE = "voltline-components"
KESTREL = "kestrel-outdoor"
SHIP = {"FI": {"name": "Aino Shopper", "line1": "Hämeenkatu 1", "city": "Tampere", "postal_code": "33100",
               "country": "FI"},
        "DE": {"name": "Jonas Käufer", "line1": "Torstraße 1", "city": "Berlin", "postal_code": "10119",
               "country": "DE"}}


@dataclass
class Shopper:
    """A buyer agent's view of the network, built from the buyer package's public classes."""

    stack: InProcessStack
    trust: TrustStore
    wallet: BuyerWallet
    mirror: CatalogMirror
    sessions: dict[str, VendorSession] = field(default_factory=dict)

    async def session(self, vendor_id: str) -> VendorSession:
        """A connected session with paid access (402 → pay → redeem), cached per vendor."""
        if vendor_id not in self.sessions:
            record = await self.trust.get_vendor(vendor_id)
            session = VendorSession(record, self.stack.http, clock=self.stack.clock)
            await session.connect()
            await session.ensure_access(self.wallet)
            self.sessions[vendor_id] = session
        return self.sessions[vendor_id]

    async def catalog_info(self, vendor_id: str) -> CatalogInfo:
        """Free ``catalog_info`` over MCP (live stats and digest)."""
        session = await self.session(vendor_id)
        return CatalogInfo.model_validate(await session.client.call("catalog_info", {}))

    async def vendor_digest(self, vendor_id: str) -> str:
        return (await self.catalog_info(vendor_id)).catalog.digest

    def mirrored_products(self, vendor_id: str) -> list[Product]:
        return [p for p in (self.mirror.get(vendor_id, s) for s in self.mirror.skus(vendor_id)) if p is not None]

    def expected_refresh(self, vendor_id: str) -> RefreshPlan:
        """The seasonal plan as the buyer can predict it from its (in-sync) mirror."""
        return refresh_plan(vendor_id, self.mirrored_products(vendor_id))

    async def refresh(self, vendor_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        """Merchant runs the seasonal refresh through the admin API."""
        resp = await self.stack.admin(vendor_id, "POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": dry_run})
        assert resp.status_code == 200, resp.text
        return resp.json()

    async def admin(self, vendor_id: str, method: str, path: str, **kw: Any) -> dict[str, Any]:
        resp = await self.stack.admin(vendor_id, method, path, **kw)
        assert resp.status_code in (200, 201), resp.text
        return resp.json()

    async def buy(self, vendor_id: str, items: list[dict[str, Any]], country: str) -> Any:
        """Quote → approve → reserve → pay → checkout; returns ``(signed_quote, placed_order)``."""
        session = await self.session(vendor_id)
        signed = await session.quote(items, country)
        assert (await self.trust.verify_quote(signed.raw, vendor_id)).ok
        reservation = await session.reserve(signed.quote.quote_id)
        payment = await self.wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=self.stack.clock))
        placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP[country],
                                        reservation_id=reservation.reservation_id)
        return signed, placed


@pytest.fixture
async def make_shopper(clock):
    """Factory: ``await make_shopper(VOLTLINE)`` starts a stack with those seed vendors and a shopper."""
    stacks: list[InProcessStack] = []
    mirrors: list[CatalogMirror] = []

    async def factory(*vendors: str, budget: str = "2.00", payer_id: str = "buyer-continuity") -> Shopper:
        stack = await InProcessStack.start(clock=clock, vendors=vendors or (VOLTLINE,))
        stacks.append(stack)
        mirror = CatalogMirror(":memory:", clock=clock)
        mirrors.append(mirror)
        trust = TrustStore(stack.registry_url, stack.http, clock=clock)
        wallet = BuyerWallet(stack.wallet(), QueryBudget(limit=budget), payer_id=payer_id, clock=clock)
        return Shopper(stack, trust, wallet, mirror)

    yield factory
    for mirror in mirrors:
        mirror.close()
    for stack in stacks:
        await stack.aclose()
