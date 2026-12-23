"""Shared harness for the end-to-end scenarios (PLAN §10): the whole ASHRE network in one process.

* ``real_stack``: ``InProcessStack`` on the reference catalogs — Kestrel Outdoor (~120 SKUs) at
  ``http://kestrel.test`` and Voltline Components (~600 SKUs) at ``http://voltline.test`` — with the
  real PSP simulator and registry, all on a ``FrozenClock``.
* ``fixture_stack``: two small fixture vendors that overlap (a 20000 mAh power bank at different
  prices; 10 kΩ resistors with volume discounts at one of them). Used where a scenario needs full
  control of the catalog (abuse cases, S8).
* ``make_agent(stack, ...)``: a ``BuyerAgent`` wired to the stack, with a vendor-callback receiver
  mounted at ``http://buyer.test/callbacks`` that hands each signed callback to the agent.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ashre.buyer.agent import BuyerAgent, BuyerSession, ShoppingRequest
from ashre.buyer.mirror import CatalogMirror
from ashre.protocol.models import PaymentTerms, Policies, ProductInput
from ashre.seed.models import ShippingPolicy, VolumeTier
from ashre.stack import VENDOR_ADMIN_KEY, InProcessStack
from ashre.vendor.config import VendorConfig

CALLBACK_ORIGIN = "http://buyer.test"
CALLBACK_URL = f"{CALLBACK_ORIGIN}/callbacks"

SHIP_FI = {"name": "Aino Virtanen", "line1": "Hämeenkatu 1", "city": "Tampere", "postal_code": "33100",
           "country": "FI"}
SHIP_DE = {"name": "Jonas Weber", "line1": "Torstraße 12", "city": "Berlin", "postal_code": "10119", "country": "DE"}


def fixture_vendor(vendor_id: str, host: str, account: str, products: list[dict[str, Any]], **extra: Any
                   ) -> VendorConfig:
    """A small vendor for scenarios that need full control over the catalog."""
    return VendorConfig(
        vendor_id=vendor_id, name=extra.pop("name", vendor_id.replace("-", " ").title()),
        description="e2e fixture vendor", categories=sorted({p["category"] for p in products}),
        ships_to=["FI", "SE", "DE"], currency="EUR", base_url=f"http://{host}.test",
        access_price=extra.pop("access_price", "0.05"),
        payment=PaymentTerms(account_id=account, methods=["card", "bank_transfer"], psp_url="http://psp.test"),
        policies=Policies(), admin_key=VENDOR_ADMIN_KEY,
        allow_private_callbacks=extra.pop("allow_private_callbacks", True),
        shipping=ShippingPolicy(flat="4.90", free_over="100.00"),
        seed_products=[ProductInput(currency="EUR", **{"stock": 50, **p}) for p in products], **extra,
    )


def nordpack() -> VendorConfig:
    return fixture_vendor("nordpack-gear", "nordpack", "acct_nordpack", [
        {"sku": "NP-PB-20K", "name": "Polar 20000mAh USB-C Power Bank", "category": "power-banks", "price": "49.00",
         "tags": ["power bank", "usb-c", "20000mah"], "attributes": {"capacity_mah": 20000, "usb_c": True}},
        {"sku": "NP-HL-300", "name": "Ridge 300 Headlamp", "category": "headlamps", "price": "29.00",
         "tags": ["headlamp"], "attributes": {"lumens": 300}},
    ], name="Nordpack Gear")


def ohm_supply() -> VendorConfig:
    return fixture_vendor("ohm-supply", "ohm", "acct_ohm", [
        {"sku": "OS-PB-20K", "name": "VoltPack 20000mAh USB-C PD Power Bank", "category": "power-banks",
         "price": "44.00", "tags": ["power bank", "usb-c", "20000mah"],
         "attributes": {"capacity_mah": 20000, "usb_c": True}},
        {"sku": "OS-RES-10K", "name": "Resistor 10k ohm 0.25W metal film", "category": "resistors", "price": "0.05",
         "tags": ["resistor", "10k"], "attributes": {"resistance_ohm": 10000}, "stock": 5000},
    ], name="Ohm Supply", access_price="0.02",
        volume_discounts=[VolumeTier(min_quantity=10, percent=5), VolumeTier(min_quantity=100, percent=12)])


@pytest.fixture
async def real_stack(clock):
    stack = await InProcessStack.start(clock=clock)
    yield stack
    await stack.aclose()


@pytest.fixture
async def fixture_stack(clock):
    stack = await InProcessStack.start(clock=clock, vendors=[nordpack(), ohm_supply()])
    yield stack
    await stack.aclose()


def callback_receiver(agent: BuyerAgent) -> FastAPI:
    """What the console's ``POST /api/callbacks/orders`` does (console-ux §12.8), minimally."""
    app = FastAPI()

    @app.post("/callbacks")
    async def receive(request: Request) -> JSONResponse:
        try:
            raw = await request.json()
        except ValueError:
            return JSONResponse({"error": {"code": "invalid_request"}}, status_code=400)
        result = await agent.process_callback(raw)
        if not result.known_order:
            return JSONResponse({"error": {"code": "not_found", "message": result.reason}}, status_code=404)
        if not result.verified:
            return JSONResponse({"error": {"code": "unauthorized", "message": result.reason}}, status_code=401)
        return JSONResponse({"applied": result.applied, "reason": result.reason, "order_id": result.order_id})

    return app


@pytest.fixture
def make_agent(clock):
    def build(stack: InProcessStack, *, payer_id: str = "shopper-aino", mirror: bool = False,
              callbacks: bool = True, **kw: Any) -> BuyerAgent:
        agent = BuyerAgent(registry_url=stack.registry_url, http=stack.http, payment_wallet=stack.wallet(),
                           payer_id=payer_id, clock=clock, mirror=CatalogMirror(clock=clock) if mirror else None,
                           **{"callback_url": CALLBACK_URL if callbacks else None, **kw})
        if callbacks:
            stack.mount(CALLBACK_ORIGIN, callback_receiver(agent))
        return agent

    return build


async def shop(agent: BuyerAgent, text: str, *, shipping: dict[str, str] = SHIP_FI, budget: str = "0.50",
               **kw: Any) -> BuyerSession:
    """Start a session and wait until it needs the shopper (or ended)."""
    session = await agent.start(ShoppingRequest(text=text, shipping=shipping, query_budget=budget, **kw))
    return await agent.wait(session.id, timeout=30)


async def approve(agent: BuyerAgent, session: BuyerSession, offer_id: str | None = None) -> BuyerSession:
    await agent.decide(session.id, approve=True, offer_id=offer_id or session.offers[0].offer_id)
    return await agent.wait(session.id, timeout=30)


def event_types(session: BuyerSession) -> list[str]:
    return [e.type.value for e in session.events if e.type.value != "wire"]
