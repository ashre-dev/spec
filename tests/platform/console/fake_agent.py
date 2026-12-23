"""A scripted stand-in for ``ashre.buyer.agent.BuyerAgent`` (built in parallel by the buyer developer).

``FakeBuyerAgent`` has the same public API the console codes against (``start``, ``session``,
``sessions``, ``decide``, ``cancel``, ``wait``, ``reorder``, ``refresh_order``, ``orders``) and drives
a real ``EventBus`` through a realistic session that follows the console-ux §10 event contract:
discovery → two vendors (HTTP 402, paid access, search) → signed quotes → ``approval.required`` →
the shopper's decision → reserve, pay, order, verified receipt → ``session.completed``.

Quotes and receipts are signed with the vendors' deterministic dev keys, so they verify against the
real in-process registry. Wire frames deliberately carry *unredacted* secrets (a full access token,
an order token, payment references) so tests can prove the console masks them.

``refresh_order`` is real: it calls the vendor's free ``order_status`` through ``VendorSession``.
"""

from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from ashre.buyer.events import AgentEventType, EventBus
from ashre.buyer.intent import parse_intent
from ashre.buyer.trust import TrustStore, VerificationResult
from ashre.buyer.vendor_session import VendorSession
from ashre.buyer.wallet import QuoteExpired
from ashre.protocol.clock import Clock, is_past, utc_iso
from ashre.protocol.crypto import KeyPair
from ashre.protocol.ids import new_id, new_token

SESSION_CANCELLED = getattr(AgentEventType, "SESSION_CANCELLED", None)

ACCESS_TOKEN = "at_" + "Q" * 39 + "9fQx"   # a full, unredacted bearer token (43 chars after at_)
ORDER_TOKEN = "ot_" + "Z" * 39 + "abcd"

VENDORS = {
    "kestrel-outdoor": {
        "name": "Kestrel Outdoor Co.", "origin": "http://kestrel.test", "account": "acct_kestrel", "access": "0.05",
        "catalog": {"version": 121, "product_count": 121, "active_count": 121, "deprecated_count": 0,
                    "discontinued_count": 0, "digest": "sha256:" + "5d0d4ccc65" + "0" * 54},
        "line": {"sku": "KST-PB-RV20K-BLK", "name": "Revonvolt 20000 USB-C PD Power Bank (Black)",
                 "unit_price": "59.00", "shipping": "6.90"},
    },
    "voltline-components": {
        "name": "Voltline Components", "origin": "http://voltline.test", "account": "acct_voltline", "access": "0.02",
        "catalog": {"version": 606, "product_count": 606, "active_count": 606, "deprecated_count": 0,
                    "discontinued_count": 0, "digest": "sha256:" + "9a1c" + "0" * 60},
        "line": {"sku": "VLT-PB-20000-PD45", "name": "Voltline 20000 mAh USB-C PD power bank 45 W",
                 "unit_price": "44.90", "shipping": "4.90"},
    },
}


def _money(value: float) -> str:
    return f"{value:.2f}"


@dataclass
class FakeRequest:
    text: str
    ships_to: str
    query_budget: Any
    shipping: Any = None
    method: str = "card"
    max_offers: int = 3
    reorder_of: str | None = None


@dataclass
class FakeOffer:
    """Shaped like the real agent's ``Offer``: attributes, a validated-ish quote and the raw signed dict."""

    offer_id: str
    vendor_id: str
    vendor_name: str
    verified: bool
    raw_quote: dict[str, Any]
    signature_verified: bool
    expires_at: str
    rank: int
    explanation: list[str]
    substitution: dict[str, Any] | None = None
    quantity: int = 1

    @property
    def quote(self) -> dict[str, Any]:
        return self.raw_quote


@dataclass
class FakeSession:
    """Shaped like ``BuyerSession``."""

    id: str
    request: Any
    bus: EventBus
    created_at: str
    updated_at: str
    state: str = "discovering"
    intent: Any = None
    offers: list[FakeOffer] = field(default_factory=list)
    order: Any = None
    error: Any = None
    reorder_of: str | None = None
    spent: float = 0.0
    task: asyncio.Task | None = None

    def snapshot(self) -> dict[str, Any]:
        return {"id": self.id, "state": self.state, "offers": [o.offer_id for o in self.offers]}


class FakeBuyerAgent:
    """Scripted buyer agent. ``script``: ``"happy"`` (two vendors), ``"one_vendor"``, ``"fail"``,
    ``"bad_signature"`` (one offer with an invalid signature)."""

    def __init__(self, *, clock: Clock, order_book: Any = None, http: Any = None, registry_url: str | None = None,
                 trust: TrustStore | None = None, script: str = "happy", payer_id: str = "buyer-console",
                 hold_after_start: bool = False, keys: dict[str, KeyPair] | None = None) -> None:
        self.clock = clock
        self.order_book = order_book
        self.http = http
        self.registry_url = registry_url
        self.trust = trust
        self.script = script
        self.payer_id = payer_id
        self.hold_after_start = hold_after_start
        self.keys: dict[str, KeyPair] = dict(keys or {})
        self._sessions: dict[str, FakeSession] = {}
        self._gates: dict[str, asyncio.Event] = {}
        self._decisions: dict[str, asyncio.Event] = {}
        self.calls: list[tuple[str, Any]] = []
        self.refreshed: list[str] = []

    # ----------------------------------------------------------------- public API (BuyerAgent shape)

    async def start(self, request: Any) -> FakeSession:
        self.calls.append(("start", request))
        return self._open(request, mode="shop", reorder_of=None)

    def session(self, session_id: str) -> FakeSession | None:
        return self._sessions.get(session_id)

    def sessions(self) -> list[FakeSession]:
        return list(self._sessions.values())

    def orders(self) -> list[Any]:
        return self.order_book.list() if self.order_book is not None else []

    def release(self, session_id: str) -> None:
        """Let a session started with ``hold_after_start`` continue past ``session.started``."""
        self._gates[session_id].set()

    async def wait(self, session_id: str, timeout: float | None = None) -> FakeSession:
        s = self._sessions[session_id]
        async def _until_end() -> None:
            async for _ in s.bus.subscribe():
                pass
        await asyncio.wait_for(_until_end(), timeout)
        return s

    async def wait_state(self, session_id: str, state: str) -> FakeSession:
        """Await (no sleeping) until the session reaches ``state`` or ends."""
        s = self._sessions[session_id]
        if s.state == state:
            return s
        async for _ in s.bus.subscribe(since=s.bus.last_seq):
            if s.state == state:
                break
        return s

    async def decide(self, session_id: str, *, approve: bool, offer_id: str | None = None) -> FakeSession:
        self.calls.append(("decide", (session_id, approve, offer_id)))
        s = self._sessions[session_id]
        if s.state != "awaiting_approval":
            raise ValueError(f"session is {s.state}, not awaiting approval")
        if not approve:
            self._pub(s, "approval.declined", "shopper", "The shopper declined every offer.",
                      {"offer_id": offer_id, "reason": "declined"})
            self._cancelled(s, "declined")
            return s
        offer = next((o for o in s.offers if o.offer_id == offer_id), None)
        if offer is None:
            raise KeyError(offer_id)
        if is_past(offer.expires_at, self.clock):
            # re-quote in the background and tell the caller the approval did not go through
            s.task = asyncio.ensure_future(self._requote(s))
            raise QuoteExpired(f"quote {offer_id} expired at {offer.expires_at}")
        self._pub(s, "approval.granted", "shopper", f"The shopper approved €{offer.raw_quote['total']} at {offer.vendor_name}.",
                  {"offer_id": offer.offer_id, "vendor_id": offer.vendor_id, "total": offer.raw_quote["total"],
                   "currency": "EUR", "approved_by": "shopper"}, state="purchasing")
        s.task = asyncio.ensure_future(self._purchase(s, offer))
        return s

    async def cancel(self, session_id: str) -> FakeSession:
        self.calls.append(("cancel", session_id))
        s = self._sessions[session_id]
        if s.state in ("purchasing", "completed", "failed", "cancelled"):
            raise ValueError(f"session is {s.state}")
        if s.task is not None and not s.task.done():
            s.task.cancel()
        self._pub(s, "approval.declined", "shopper", "The shopper cancelled the session.",
                  {"offer_id": None, "reason": "cancelled"})
        self._cancelled(s, "cancelled")
        return s

    async def reorder(self, order_id: str, *, query_budget: Any, method: str | None = None) -> FakeSession:
        self.calls.append(("reorder", (order_id, str(getattr(query_budget, "limit", query_budget)))))
        record = self.order_book.get(order_id) if self.order_book is not None else None
        if record is None:
            raise KeyError(order_id)
        line = record.order.lines[0]
        limit = getattr(query_budget, "limit", query_budget)
        request = FakeRequest(text=f"reorder {line.name}", ships_to=record.order.shipping_address.country,
                              query_budget=str(limit), reorder_of=order_id)
        return self._open(request, mode="reorder", reorder_of=order_id, vendor_only=record.vendor_id)

    async def refresh_order(self, order_id: str) -> Any:
        """Real ``order_status`` against the vendor, saved as a poll."""
        self.refreshed.append(order_id)
        record = self.order_book.get(order_id)
        if record is None:
            raise KeyError(order_id)
        trust = self.trust or TrustStore(self.registry_url, self.http, clock=self.clock)
        vendor = await trust.get_vendor(record.vendor_id)
        session = VendorSession(vendor, self.http, clock=self.clock)
        placed = await session.order_status(order_id, self.order_book.order_token(order_id))
        verification = await trust.verify_receipt(placed.receipt_raw, record.vendor_id) if placed.receipt_raw else None
        return self.order_book.save(placed.order, raw=placed.public_raw,
                                    receipt_verification=verification.result if verification else None,
                                    source="poll")

    # ----------------------------------------------------------------- scripting

    def _key(self, vendor_id: str) -> KeyPair:
        """The vendor's real signing key when wired to a stack, else its development key."""
        return self.keys.get(vendor_id) or KeyPair.deterministic(vendor_id)

    def _open(self, request: Any, *, mode: str, reorder_of: str | None, vendor_only: str | None = None) -> FakeSession:
        sid = new_id("ses")
        bus = EventBus(sid, clock=self.clock)
        now = utc_iso(self.clock.now())
        s = FakeSession(id=sid, request=request, bus=bus, created_at=now, updated_at=now, reorder_of=reorder_of)
        text = getattr(request, "text", "")
        s.intent = parse_intent(text, default_country=getattr(request, "ships_to", None))
        budget = getattr(request, "query_budget", "0.50")
        limit = getattr(budget, "limit", budget)
        self._sessions[sid] = s
        self._pub(s, "session.started", "shopper", f'The shopper asked for "{text}".',
                  {"intent": s.intent.model_dump(mode="json"), "ships_to": request.ships_to,
                   "query_budget": {"limit": str(limit), "currency": "EUR"}, "mode": mode, "reorder_of": reorder_of},
                  state="discovering")
        self._gates[sid] = asyncio.Event()
        if not self.hold_after_start:
            self._gates[sid].set()
        s.task = asyncio.ensure_future(self._run(s, float(limit), vendor_only))
        return s

    def _pub(self, s: FakeSession, etype: str, actor: str, summary: str, data: dict[str, Any] | None = None,
             *, state: str | None = None) -> None:
        if state:
            s.state = state
        s.updated_at = utc_iso(self.clock.now())
        s.bus.publish(etype, actor=actor, summary=summary, data=data or {})

    def _wire(self, s: FakeSession, actor: str, endpoint: str, method: str, tool: str | None, status: int | None,
              request: dict[str, Any], response: dict[str, Any] | None, error: str | None = None) -> None:
        s.bus.publish_wire({"at": utc_iso(self.clock.now()), "endpoint": endpoint, "method": method, "tool": tool,
                            "request": request, "http_status": status, "response": response, "elapsed_ms": 3.5,
                            "error": error, "headers": {"Authorization": f"Bearer {ACCESS_TOKEN}"}}, actor=actor)

    def _cancelled(self, s: FakeSession, reason: str) -> None:
        s.state = "cancelled"
        if SESSION_CANCELLED is not None:
            self._pub(s, SESSION_CANCELLED, "buyer-agent", "Session cancelled. Nothing was bought.",
                      {"reason": reason, "access_spent": _money(s.spent)}, state="cancelled")
        else:
            s.bus.close()

    async def _run(self, s: FakeSession, limit: float, vendor_only: str | None) -> None:
        await self._gates[s.id].wait()
        if self.script == "fail":
            self._wire(s, "registry", "http://registry.test/v2/vendors", "GET", None, None, {}, None,
                       error="ConnectError: registry down")
            s.error = {"code": "registry_unavailable", "message": "The registry could not be reached."}
            self._pub(s, "session.failed", "buyer-agent", "The agent could not finish.",
                      {"error": s.error, "state_at_failure": "discovering", "access_spent": "0.00"}, state="failed")
            return
        ids = [vendor_only] if vendor_only else (["kestrel-outdoor"] if self.script == "one_vendor"
                                                 else ["kestrel-outdoor", "voltline-components"])
        self._wire(s, "registry", "http://registry.test/v2/vendors", "GET", None, 200,
                   {"q": s.intent.query, "ships_to": s.request.ships_to, "verified": "true"},
                   {"count": len(ids), "vendors": [{"vendor_id": v} for v in ids]})
        self._pub(s, "registry.discovered", "registry", f"The registry returned {len(ids)} verified vendors.",
                  {"query": {"q": s.intent.query, "category": None, "ships_to": s.request.ships_to, "verified": True},
                   "count": len(ids),
                   "vendors": [{"vendor_id": v, "name": VENDORS[v]["name"], "verified": True, "health": "healthy",
                                "mcp_endpoint": VENDORS[v]["origin"] + "/mcp",
                                "access": {"price": VENDORS[v]["access"], "currency": "EUR"}} for v in ids]},
                  state="connecting")
        offers: list[FakeOffer] = []
        for rank, vid in enumerate(ids, start=1):
            v = VENDORS[vid]
            mcp = v["origin"] + "/mcp"
            self._wire(s, vid, mcp, "initialize", None, 200, {"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                       {"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": vid, "version": "0.2.0"}}})
            self._pub(s, "vendor.connected", vid, f"Connected to {v['name']}.",
                      {"vendor_id": vid, "name": v["name"], "protocol_version": "0.2.0",
                       "server_info": {"name": vid, "version": "0.2.0"}, "catalog": v["catalog"],
                       "access": {"price": v["access"], "currency": "EUR"}})
            challenge = {"error": "payment_required", "vendor_id": vid, "purpose": "access", "price": v["access"],
                         "currency": "EUR", "pay_to": {"provider": "ashre-pay-sim", "account_id": v["account"]},
                         "methods": ["card"], "redeem_tool": "redeem_access", "token_ttl_seconds": 3600}
            self._wire(s, vid, mcp, "tools/call", "search_products", 402,
                       {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_products"}},
                       {"jsonrpc": "2.0", "id": 2, "error": {"code": -32040, "message": "Payment Required",
                                                             "data": challenge}})
            self._pub(s, "vendor.payment_required", vid, f"{v['name']} asks €{v['access']} for catalog access.",
                      {"vendor_id": vid, "challenge": challenge, "matches_registry": True, "mismatched": [],
                       "budget_remaining": _money(limit - s.spent)}, state="paying_access")
            ref = new_id("pi")
            s.spent += float(v["access"])
            self._wire(s, "psp", "http://psp.test/v1/payment_intents", "POST", None, 200,
                       {"amount_minor": int(float(v["access"]) * 100), "destination": v["account"]},
                       {"id": ref, "status": "succeeded", "payment_reference": ref})
            self._pub(s, "payment.access_paid", "psp", f"Paid €{v['access']} to {v['name']} for catalog access.",
                      {"vendor_id": vid, "amount": v["access"], "currency": "EUR", "method": "card",
                       "status": "succeeded", "payment_reference_hint": f"pi_…{ref[-4:]}",
                       "budget_spent": _money(s.spent), "budget_remaining": _money(limit - s.spent)})
            self._wire(s, vid, mcp, "tools/call", "redeem_access", 200,
                       {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                        "params": {"name": "redeem_access", "arguments": {"payment_reference": ref}}},
                       {"jsonrpc": "2.0", "id": 3, "result": {"structuredContent": {
                           "access_token": ACCESS_TOKEN, "token_type": "Bearer", "payer_id": self.payer_id}}})
            expires = utc_iso(self.clock.now() + timedelta(hours=1))
            self._pub(s, "vendor.access_granted", vid, f"{v['name']} granted catalog access.",
                      {"vendor_id": vid, "payer_id": self.payer_id, "expires_at": expires, "token_hint": "at_…9fQx"})
            line = v["line"]
            self._wire(s, vid, mcp, "tools/call", "search_products", 200,
                       {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "search_products"}},
                       {"jsonrpc": "2.0", "id": 4, "result": {"structuredContent": {"total": 3}}})
            self._pub(s, "vendor.search_results", vid, f"{v['name']} found 3 matching products.",
                      {"vendor_id": vid, "query": {"query": s.intent.query}, "total": 3,
                       "catalog_version": v["catalog"]["version"],
                       "results": [{"sku": line["sku"], "name": line["name"], "price": line["unit_price"],
                                    "currency": "EUR", "status": "active", "in_stock": True, "available": 20,
                                    "category": "power-banks"}]}, state="searching")
            offers.append(self._quote(s, vid, rank))
        self._offer(s, offers)

    def _quote(self, s: FakeSession, vid: str, rank: int, *, price_bump: float = 0.0) -> FakeOffer:
        v = VENDORS[vid]
        line = v["line"]
        unit = float(line["unit_price"]) + price_bump
        reorder = s.reorder_of is not None
        lines = [{"sku": line["sku"] + ("-G2" if reorder else ""), "name": line["name"] + (" (Gen 2)" if reorder else ""),
                  "quantity": 1, "unit_price": _money(unit), "line_total": _money(unit), "line_discount": "0.00",
                  "product_version": 1, "status": "active", "replaced_by": None, "sunset_at": None, "notice": None}]
        total = unit + float(line["shipping"])
        quote = {"object": "quote", "quote_id": new_id("qt"), "vendor_id": vid, "catalog_version": v["catalog"]["version"],
                 "currency": "EUR", "ships_to": s.request.ships_to, "lines": lines, "subtotal": _money(unit),
                 "discount": "0.00", "shipping": line["shipping"], "total": _money(total),
                 "created_at": utc_iso(self.clock.now()),
                 "expires_at": utc_iso(self.clock.now() + timedelta(seconds=900)),
                 "pay_to": {"provider": "ashre-pay-sim", "account_id": v["account"], "psp_url": None}}
        signed = self._key(vid).sign(quote)
        bad = self.script == "bad_signature" and vid == "voltline-components"
        if bad:
            signed = dict(signed, total="1.00")
        self._wire(s, vid, v["origin"] + "/mcp", "tools/call", "create_quote", 200,
                   {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "create_quote"}},
                   {"jsonrpc": "2.0", "id": 5, "result": {"structuredContent": signed}})
        self._pub(s, "quote.received", vid, f"{v['name']} quoted €{signed['total']}.",
                  {"vendor_id": vid, "quote_id": signed["quote_id"], "total": signed["total"], "currency": "EUR",
                   "expires_at": signed["expires_at"], "lines": lines}, state="quoting")
        kid = signed["signature"]["kid"]
        if bad:
            self._pub(s, "quote.rejected", "buyer-agent", f"The quote from {v['name']} does not verify.",
                      {"vendor_id": vid, "quote_id": signed["quote_id"], "reason": "signature_invalid",
                       "message": "signature does not verify", "rejection": None})
        else:
            self._pub(s, "quote.verified", "buyer-agent", f"Signature verified for {v['name']}'s quote.",
                      {"vendor_id": vid, "quote_id": signed["quote_id"], "kid": kid, "offer_id": signed["quote_id"]})
        substitution = None
        if reorder:
            substitution = {"kind": "successor", "sku": line["sku"], "name": line["name"], "quantity": 1,
                            "status": "deprecated", "previous_unit_price": line["unit_price"],
                            "replacement": {"sku": line["sku"] + "-G2", "name": line["name"] + " (Gen 2)",
                                            "unit_price": _money(unit)},
                            "notice": "Replaced by the Gen 2 model.", "sunset_at": "2027-02-14T23:59:59.000Z",
                            "alternatives": []}
        return FakeOffer(offer_id=signed["quote_id"], vendor_id=vid, vendor_name=v["name"], verified=True,
                         raw_quote=signed, signature_verified=not bad, expires_at=signed["expires_at"], rank=rank,
                         explanation=['matches "20000mah", "usb-c"', "in stock"], substitution=substitution)

    def _offer(self, s: FakeSession, offers: list[FakeOffer]) -> None:
        offers.sort(key=lambda o: float(o.raw_quote["total"]))
        for i, o in enumerate(offers, start=1):
            o.rank = i
        s.offers = offers
        data_offers = []
        for o in offers:
            data_offers.append({
                "offer_id": o.offer_id, "vendor_id": o.vendor_id, "vendor_name": o.vendor_name, "vendor_verified": True,
                "signature": {"verified": o.signature_verified, "kid": o.raw_quote["signature"]["kid"],
                              "reason": None if o.signature_verified else "signature does not verify"},
                "quote": o.raw_quote, "title": o.raw_quote["lines"][0]["name"], "expires_at": o.expires_at,
                "rank": o.rank, "recommended": o.rank == 1, "score": {"total": 0.8, "reasons": o.explanation},
                "substitutions": [o.substitution] if o.substitution else [],
            })
        self._pub(s, "approval.required", "buyer-agent", f"{len(offers)} offers are waiting for the shopper.",
                  {"offers": data_offers, "recommended_offer_id": offers[0].offer_id,
                   "expires_at": min(o.expires_at for o in offers)}, state="awaiting_approval")

    async def _requote(self, s: FakeSession) -> None:
        offers = [self._quote(s, o.vendor_id, o.rank, price_bump=1.0) for o in s.offers]
        self._offer(s, offers)

    async def _purchase(self, s: FakeSession, offer: FakeOffer) -> None:
        vid = offer.vendor_id
        v = VENDORS[vid]
        quote = offer.raw_quote
        self._pub(s, "reservation.held", vid, f"{v['name']} is holding the stock.",
                  {"vendor_id": vid, "reservation_id": new_id("rsv"), "quote_id": quote["quote_id"],
                   "expires_at": utc_iso(self.clock.now() + timedelta(minutes=10))})
        ref = new_id("pi")
        self._wire(s, "psp", "http://psp.test/v1/payment_intents", "POST", None, 200,
                   {"amount_minor": int(float(quote["total"]) * 100), "metadata": {"quote_id": quote["quote_id"]}},
                   {"id": ref, "status": "succeeded"})
        self._pub(s, "payment.order_paid", "psp", f"Paid €{quote['total']} to {v['name']}.",
                  {"vendor_id": vid, "quote_id": quote["quote_id"], "amount": quote["total"], "currency": "EUR",
                   "method": "card", "status": "succeeded", "payment_reference_hint": f"pi_…{ref[-4:]}"})
        now = utc_iso(self.clock.now())
        order_id = new_id("ord")
        shipping = {"name": "Aino Virtanen", "line1": "Hämeenkatu 1", "city": "Tampere", "postal_code": "33100",
                    "country": s.request.ships_to}
        key = self._key(vid)
        receipt = key.sign({"object": "receipt", "receipt_id": new_id("rcpt"), "order_id": order_id, "vendor_id": vid,
                            "quote_id": quote["quote_id"], "payer_id": self.payer_id, "lines": quote["lines"],
                            "subtotal": quote["subtotal"], "discount": quote["discount"],
                            "shipping": quote["shipping"], "total": quote["total"], "currency": "EUR",
                            "payment_reference": ref, "shipping_address": shipping, "issued_at": now})
        order = {"order_id": order_id, "vendor_id": vid, "status": "confirmed", "quote_id": quote["quote_id"],
                 "payer_id": self.payer_id, "lines": quote["lines"], "subtotal": quote["subtotal"],
                 "discount": quote["discount"], "shipping": quote["shipping"], "total": quote["total"],
                 "currency": "EUR", "payment_reference": ref, "shipping_address": shipping, "created_at": now,
                 "updated_at": now, "receipt": receipt, "tracking_number": None,
                 "status_history": [{"status": "confirmed", "at": now, "note": None}],
                 "order_token": ORDER_TOKEN, "status_sequence": 1}
        self._wire(s, vid, v["origin"] + "/mcp", "tools/call", "checkout", 200,
                   {"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                    "params": {"name": "checkout", "arguments": {"quote_id": quote["quote_id"], "payment_reference": ref}}},
                   {"jsonrpc": "2.0", "id": 9, "result": {"structuredContent": order}})
        if self.order_book is not None:
            s.order = self.order_book.save(order, raw=order, session_id=s.id,
                                           receipt_verification=VerificationResult(True, vid, kid=key.kid))
        self._pub(s, "order.placed", vid, f"{v['name']} placed order {order_id}.",
                  {"vendor_id": vid, "order_id": order_id, "status": "confirmed", "total": quote["total"],
                   "currency": "EUR", "order_token_hint": "ot_…abcd", "status_sequence": 1})
        self._pub(s, "receipt.verified", "buyer-agent", "The receipt signature verifies.",
                  {"vendor_id": vid, "order_id": order_id, "receipt_id": receipt["receipt_id"], "verified": True,
                   "kid": key.kid, "reason": None})
        self._pub(s, "session.completed", "buyer-agent", f"Order {order_id} placed.",
                  {"order_id": order_id, "vendor_id": vid, "total": quote["total"], "currency": "EUR",
                   "access_spent": _money(s.spent)}, state="completed")


def random_secret() -> str:
    return secrets.token_urlsafe(16)


__all__ = ["FakeBuyerAgent", "FakeSession", "FakeOffer", "ACCESS_TOKEN", "ORDER_TOKEN", "VENDORS", "new_token"]
