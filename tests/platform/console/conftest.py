"""Fixtures for console tests: the real in-process network (PSP, registry, Kestrel ~120 SKUs, Voltline
606 SKUs) with the console mounted at ``http://console.test`` and a scripted buyer agent."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from ashre.buyer.trust import TrustStore
from ashre.buyer.vendor_session import VendorSession
from ashre.buyer.wallet import Approval, BuyerWallet, QueryBudget
from ashre.console import ConsoleConfig, MerchantConfig, create_console_app
from ashre.stack import InProcessStack

from .fake_agent import FakeBuyerAgent

CONSOLE = "http://console.test"
CALLBACK_URL = f"{CONSOLE}/api/callbacks/orders"
SHIP = {"name": "Aino Virtanen", "line1": "Hämeenkatu 1", "city": "Tampere", "postal_code": "33100", "country": "FI"}


def console_config(stack: InProcessStack, **overrides: Any) -> ConsoleConfig:
    merchants = {vid: MerchantConfig(vendor_id=vid, origin=h.origin, admin_key=h.admin_key)
                 for vid, h in stack.vendors.items()}
    return ConsoleConfig(registry_url=stack.registry_url, psp_url=stack.psp_url, merchants=merchants,
                         public_base_url=CONSOLE, payer_id="buyer-console",
                         **{"allow_private_urls": True, **overrides})


def make_console(stack: InProcessStack, agent: Any = None, **overrides: Any) -> Any:
    """Build the console app, mount it on the stack and wire a fake agent to its order book."""
    app = create_console_app(console_config(stack, **overrides), clock=stack.clock, http_client=stack.http,
                             buyer_agent=agent)
    stack.mount(CONSOLE, app)
    if isinstance(agent, FakeBuyerAgent):
        agent.order_book = app.state.order_book
        agent.trust = app.state.trust
        agent.http = stack.http
        agent.registry_url = stack.registry_url
        agent.keys = {vid: h.service.keypair for vid, h in stack.vendors.items()}
    return app


class Api:
    """Tiny client for ``http://console.test`` over the stack's in-process transport."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self.http = http

    async def get(self, path: str, **kw: Any) -> httpx.Response:
        return await self.http.get(CONSOLE + path, **kw)

    async def post(self, path: str, json: Any = None, **kw: Any) -> httpx.Response:
        return await self.http.post(CONSOLE + path, json=json, **kw)

    async def patch(self, path: str, json: Any = None, **kw: Any) -> httpx.Response:
        return await self.http.patch(CONSOLE + path, json=json, **kw)

    async def request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        return await self.http.request(method, CONSOLE + path, **kw)


@pytest.fixture
async def stack(clock):
    s = await InProcessStack.start(clock=clock)
    yield s
    await s.aclose()


@pytest.fixture
def agent(clock) -> FakeBuyerAgent:
    return FakeBuyerAgent(clock=clock)


@pytest.fixture
async def console(stack, agent):
    app = make_console(stack, agent)
    yield app
    app.state.order_book.close()


@pytest.fixture
def api(stack, console) -> Api:
    return Api(stack.http)


async def place_order(stack: InProcessStack, app: Any, vendor_id: str, sku: str, quantity: int = 1, *,
                      ships_to: str = "FI", callback_url: str | None = CALLBACK_URL) -> tuple[Any, Any]:
    """A genuine order at a real vendor (paid access, signed quote, reserve, pay, checkout with the
    console's callback URL), saved in the console's order book like the agent would."""
    trust = TrustStore(stack.registry_url, stack.http, clock=stack.clock)
    wallet = BuyerWallet(stack.wallet(), QueryBudget(limit="1.00"), payer_id="buyer-console", clock=stack.clock)
    record = await trust.get_vendor(vendor_id)
    session = VendorSession(record, stack.http, clock=stack.clock)
    await session.connect()
    await session.ensure_access(wallet)
    signed = await session.quote([{"sku": sku, "quantity": quantity}], ships_to)
    rsv = await session.reserve(signed.quote.quote_id)
    payment = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=stack.clock))
    placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id,
                                    shipping={**SHIP, "country": ships_to}, reservation_id=rsv.reservation_id,
                                    callback_url=callback_url)
    verification = await trust.verify_receipt(placed.receipt_raw, vendor_id)
    saved = app.state.order_book.save(placed.order, raw=placed.raw, receipt_verification=verification.result)
    return placed, saved


def parse_sse(text: str) -> list[dict[str, Any]]:
    """Split an SSE body into frames ``{"id", "event", "data", "comment"}``."""
    import json

    frames = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        frame: dict[str, Any] = {}
        for line in block.split("\n"):
            if line.startswith(":"):
                frame["comment"] = line[1:].strip()
            elif ": " in line:
                key, value = line.split(": ", 1)
                frame[key] = json.loads(value) if key == "data" else value
        frames.append(frame)
    return frames
