"""BuyerAgent unit tests against contract-following fakes (fast; the real network is in tests/platform/e2e).

Each guarantee of the agent (module docstring of ``ashre.buyer.agent``) has a test here whose name
says what it proves.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from ashre.buyer.agent import (
    BuyerAgent,
    OfferExpired,
    OfferNotFound,
    OrderNotFound,
    SessionNotFound,
    SessionStateError,
    ShoppingRequest,
)
from ashre.buyer.events import AgentEventType as E
from ashre.buyer.events import SessionState as S
from ashre.buyer.intent import ShoppingIntent
from ashre.buyer.mirror import CatalogMirror
from ashre.buyer.trust import UntrustedVendor
from ashre.protocol import models as m

from .conftest import REGISTRY_URL
from .tamper import ToolTamper

SHIP = {"name": "Aino Virtanen", "line1": "Mannerheimintie 1", "city": "Helsinki", "postal_code": "00100",
        "country": "FI"}
JACKET = "waterproof jacket under €200"


def request(text: str = JACKET, budget: str = "0.50", **kw) -> ShoppingRequest:
    return ShoppingRequest(text=text, shipping=kw.pop("shipping", SHIP), query_budget=budget, **kw)


@pytest.fixture
def agent(net, ledger, clock) -> BuyerAgent:
    return BuyerAgent(registry_url=REGISTRY_URL, http=net.http, payment_wallet=ledger.wallet(), payer_id="shopper-1",
                      clock=clock)


def types(session) -> list[str]:
    return [e.type.value for e in session.events if e.type != E.WIRE]


def order_payments(ledger) -> list[m.PaymentIntent]:
    return [i for i in ledger.intents.values() if i.metadata.get("purpose") == "order"]


def access_total(ledger, account: str | None = None) -> Decimal:
    return sum((i.amount() for i in ledger.intents.values() if i.metadata.get("purpose") == "access"
                and i.status == m.PaymentIntentStatus.SUCCEEDED and (account is None or i.destination == account)),
               Decimal("0.00"))


async def ready(agent, req=None):
    session = await agent.start(req or request())
    return await agent.wait(session.id, timeout=10)


# --------------------------------------------------------------------------- the happy path


async def test_session_runs_the_state_machine_and_completes_with_a_verified_receipt(agent, ledger, kestrel):
    session = await agent.start(request())
    assert session.state == S.DISCOVERING
    await agent.wait(session.id, timeout=10)
    assert session.state == S.AWAITING_APPROVAL
    assert [o.product["sku"] for o in session.offers] == ["KST-JKT-001", "KST-JKT-002"]
    best = session.offers[0]
    assert best.offer_id == best.quote.quote_id and best.signature_verified and best.recommended
    assert best.quote.total == "193.90" and best.expires_at == best.quote.expires_at
    assert best.breakdown is not None and best.explanation

    await agent.decide(session.id, approve=True, offer_id=best.offer_id)
    assert session.state == S.PURCHASING
    await agent.wait(session.id, timeout=10)
    assert session.state == S.COMPLETED and session.error is None
    assert session.order.receipt_verified and session.order.status == m.OrderStatus.CONFIRMED
    assert session.order.order.total == "193.90" and session.order.session_id == session.id
    assert agent.orders()[0].order_id == session.order.order_id

    seen = types(session)
    expected = ["session.started", "registry.discovered", "vendor.connected", "vendor.payment_required",
                "payment.access_paid", "vendor.access_granted", "vendor.search_results", "quote.received",
                "quote.verified", "approval.required", "approval.granted", "reservation.held", "payment.order_paid",
                "order.placed", "receipt.verified", "session.completed"]
    assert all(t in seen for t in expected)
    positions = [seen.index(t) for t in expected]
    assert positions == sorted(positions)
    assert session.bus.closed and session.events[-1].terminal
    states = [e.data["state"] for e in session.events if e.type != E.WIRE]
    order = [S.DISCOVERING, S.CONNECTING, S.PAYING_ACCESS, S.SEARCHING, S.QUOTING, S.AWAITING_APPROVAL,
             S.PURCHASING, S.COMPLETED]
    assert [s for s in order if s.value in states] == order


async def test_events_carry_the_console_payloads_and_the_right_actors(agent, kestrel):
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    by_type = {}
    for e in session.events:
        by_type.setdefault(e.type.value, e)
    assert by_type["session.started"].actor == "shopper"
    assert by_type["session.started"].data["query_budget"] == {"limit": "0.50", "currency": "EUR"}
    assert by_type["session.started"].data["mode"] == "shop"
    assert by_type["registry.discovered"].actor == "registry" and by_type["registry.discovered"].data["count"] == 2
    assert by_type["vendor.payment_required"].data["matches_registry"] is True
    assert by_type["payment.access_paid"].actor == "psp"
    assert by_type["payment.access_paid"].data["payment_reference_hint"].startswith("pi_…")
    assert by_type["vendor.access_granted"].data["token_hint"].startswith("at_…")
    assert by_type["quote.verified"].data["kid"].startswith("kestrel-outdoor#")
    assert by_type["approval.required"].data["recommended_offer_id"] == session.offers[0].offer_id
    assert by_type["approval.granted"].actor == "shopper"
    assert by_type["order.placed"].actor == "kestrel-outdoor" and by_type["order.placed"].data["status_sequence"] == 1
    assert by_type["receipt.verified"].data["verified"] is True
    assert by_type["session.completed"].data["access_spent"] == "0.10"
    assert all(e.summary and e.summary.strip() for e in session.events)


async def test_every_mcp_exchange_is_a_wire_event_attached_to_its_step(agent, kestrel):
    session = await ready(agent)
    wires = {e.seq: e for e in session.events if e.type == E.WIRE}
    assert wires and all(e.wire is not None for e in wires.values())
    assert {e.actor for e in wires.values()} == {"kestrel-outdoor", "voltline-components"}
    attached = [seq for e in session.events if e.type != E.WIRE for seq in e.data.get("wire_seqs", [])]
    assert set(attached) <= set(wires) and len(attached) == len(set(attached))
    granted = next(e for e in session.events if e.type == E.VENDOR_ACCESS_GRANTED)
    assert any(wires[s].data["tool"] == "redeem_access" for s in granted.data["wire_seqs"])


async def test_snapshot_is_json_safe_and_never_contains_tokens(agent, kestrel, ledger):
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    snap = session.snapshot()
    text = json.dumps(snap)
    frames = "".join(e.sse() for e in session.events)
    secrets_ = list(kestrel.tokens) + [o["order_token"] for o in kestrel.orders.values()]
    assert secrets_
    for secret in secrets_:
        assert secret not in text, text[max(0, text.index(secret) - 300):text.index(secret) + 50]
        assert secret not in frames, frames[max(0, frames.index(secret) - 300):frames.index(secret) + 50]
    wire_frames = "".join(e.sse() for e in session.events if e.type == E.WIRE)
    assert not any(ref in wire_frames for ref in ledger.intents)  # payment references are masked on the wire
    assert snap["state"] == "completed" and snap["order_id"] == session.order.order_id
    assert snap["spent"] == {"access": "0.10", "orders": "193.90", "remaining": "0.40", "currency": "EUR"}
    assert snap["offers"][0]["quote"]["signature"]["kid"].startswith("kestrel-outdoor#")
    assert {v["vendor_id"]: v["status"] for v in snap["vendors"]} == {"kestrel-outdoor": "quoted",
                                                                      "voltline-components": "skipped"}


# --------------------------------------------------------------------------- guarantees


async def test_never_pays_an_order_without_an_approval_for_that_exact_quote(agent, ledger):
    session = await ready(agent)
    assert order_payments(ledger) == []  # awaiting the shopper: only access fees so far
    with pytest.raises(OfferNotFound):
        await agent.decide(session.id, approve=True, offer_id="qt_not_in_this_session")
    assert session.state == S.AWAITING_APPROVAL and order_payments(ledger) == []

    chosen = session.offers[1]
    await agent.decide(session.id, approve=True, offer_id=chosen.offer_id)
    await agent.wait(session.id, timeout=10)
    [paid] = order_payments(ledger)
    assert paid.metadata["quote_id"] == chosen.quote_id and paid.amount() == Decimal(chosen.total)
    assert session.order.order.quote_id == chosen.quote_id
    granted = next(e for e in session.events if e.type == E.APPROVAL_GRANTED)
    assert granted.data["offer_id"] == chosen.offer_id and granted.data["quote_digest"].startswith("sha256:")


async def test_approving_before_offers_exist_is_refused(agent, ledger):
    session = await agent.start(request())
    with pytest.raises(SessionStateError) as info:
        await agent.decide(session.id, approve=True, offer_id="qt_x")
    assert info.value.code == "conflict"
    await agent.wait(session.id, timeout=10)
    assert order_payments(ledger) == []


async def test_declined_decision_ends_with_session_cancelled_and_nothing_paid(agent, ledger):
    session = await ready(agent)
    spent_before = access_total(ledger)
    returned = await agent.decide(session.id, approve=False)
    assert returned.state == S.CANCELLED and session.terminal
    assert types(session)[-2:] == ["approval.declined", "session.cancelled"]
    assert session.events[-1].data["reason"] == "declined" and session.bus.closed
    assert order_payments(ledger) == [] and access_total(ledger) == spent_before
    with pytest.raises(SessionStateError):
        await agent.decide(session.id, approve=True)


async def test_cancel_before_any_vendor_is_paid_spends_nothing(agent, ledger):
    session = await agent.start(request())
    await agent.cancel(session.id)
    assert session.state == S.CANCELLED and ledger.intents == {}
    assert session.events[-1].type == E.SESSION_CANCELLED and session.events[-1].data["reason"] == "cancelled"
    with pytest.raises(SessionStateError):
        await agent.cancel(session.id)


async def test_never_exceeds_the_query_budget(agent, ledger, kestrel, voltline):
    session = await ready(agent, request(budget="0.05"))
    skipped = {s["vendor_id"]: s["reason"] for s in session.skipped}
    assert "budget_exhausted" in skipped.values()
    assert access_total(ledger) == Decimal("0.05") and session.wallet.access_spent == Decimal("0.05")


async def test_a_budget_below_every_access_fee_pays_nothing_and_fails_cleanly(agent, ledger):
    session = await ready(agent, request(budget="0.01"))
    assert session.state == S.FAILED and session.error_code == "no_vendors"
    assert ledger.intents == {}
    assert {s["reason"] for s in session.skipped} == {"budget_exhausted"}
    assert session.events[-1].data["error"]["code"] == "no_vendors"


async def test_skips_a_vendor_the_registry_does_not_verify_without_contacting_it(agent, registry, kestrel,
                                                                                    voltline, monkeypatch):
    registry.add(kestrel, verified=False)
    real_discover = agent.trust.discover

    async def leaky_discover(**kw):  # a registry that ignores verified=true must not fool the agent
        kw["verified"] = None
        return await real_discover(**kw)

    monkeypatch.setattr(agent.trust, "discover", leaky_discover)
    session = await ready(agent)
    assert {s["vendor_id"]: s["reason"] for s in session.skipped}["kestrel-outdoor"] == "not_verified"
    assert sum(kestrel.calls.values()) == 0


async def test_skips_a_vendor_whose_key_the_registry_no_longer_serves(agent, kestrel, ledger, monkeypatch):
    real = agent.trust.keys_for

    async def keys_for(vendor_id, **kw):
        if vendor_id == "kestrel-outdoor":
            raise UntrustedVendor(vendor_id)
        return await real(vendor_id, **kw)

    monkeypatch.setattr(agent.trust, "keys_for", keys_for)
    session = await ready(agent)
    assert {s["vendor_id"]: s["reason"] for s in session.skipped}["kestrel-outdoor"] == "not_verified"
    assert access_total(ledger, kestrel.account_id) == 0 and sum(kestrel.calls.values()) == 0


@pytest.mark.parametrize("field,value", [("price", "0.50"), ("pay_to", {"provider": "ashre-pay-sim",
                                                                      "account_id": "acct_evil"})])
async def test_skips_a_vendor_whose_402_challenge_does_not_match_its_manifest(agent, net, kestrel, ledger, field,
                                                                               value):
    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, challenge=lambda c: {**c, field: value}))
    session = await ready(agent)
    skip = next(s for s in session.skipped if s["vendor_id"] == "kestrel-outdoor")
    assert skip["reason"] == "challenge_mismatch"
    required = next(e for e in session.events if e.type == E.VENDOR_PAYMENT_REQUIRED and e.actor == "kestrel-outdoor")
    assert required.data["matches_registry"] is False and required.data["mismatched"]
    assert not any(i.destination in (kestrel.account_id, "acct_evil") for i in ledger.intents.values())


async def test_drops_quotes_whose_signature_does_not_verify(agent, net, kestrel, ledger):
    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, tool="create_quote",
                                                   rewrite=lambda q: {**q, "total": "1.00"}))
    session = await ready(agent)
    rejected = [e for e in session.events if e.type == E.QUOTE_REJECTED]
    assert rejected and all(e.data["reason"] == "signature_invalid" for e in rejected)
    assert session.offers == [] and session.state == S.FAILED and session.error_code == "no_offers"
    assert order_payments(ledger) == []


async def test_drops_a_validly_signed_quote_that_pays_another_account(agent, net, kestrel, ledger):
    def evil(q):
        return kestrel.key.sign({**q, "pay_to": {**q["pay_to"], "account_id": "acct_evil"}})

    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, tool="create_quote", rewrite=evil))
    session = await ready(agent)
    reasons = {e.data["reason"] for e in session.events if e.type == E.QUOTE_REJECTED}
    assert reasons == {"pay_to_mismatch"} and session.offers == []
    assert not any(i.destination == "acct_evil" for i in ledger.intents.values())


async def test_keeps_working_when_one_vendor_is_down(agent, net, kestrel, voltline, ledger):
    kestrel.add("KST-PB-20K", "Trail Power Bank 20000mAh USB-C", "54.00", category="power-banks",
                tags=["power", "bank", "usb-c"], attributes={"capacity_mah": 20000}, stock=9)
    net.transport.unmount(voltline.origin)
    session = await ready(agent, request("USB-C power bank 20000mAh"))
    assert session.state == S.AWAITING_APPROVAL
    assert {s["vendor_id"]: s["reason"] for s in session.skipped} == {"voltline-components": "unreachable"}
    assert [o.vendor_id for o in session.offers] == ["kestrel-outdoor"]
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.COMPLETED


async def test_an_expired_quote_is_requoted_and_needs_a_new_approval(agent, ledger, clock):
    session = await ready(agent)
    old = session.offers[0]
    clock.advance(901)
    with pytest.raises(OfferExpired) as info:
        await agent.decide(session.id, approve=True, offer_id=old.offer_id)
    assert info.value.code == "quote_expired"
    await agent.wait(session.id, timeout=10)
    assert session.state == S.AWAITING_APPROVAL and order_payments(ledger) == []
    fresh = session.offers[0]
    assert fresh.offer_id != old.offer_id and fresh.product["sku"] == old.product["sku"]
    rejected = [e for e in session.events if e.type == E.QUOTE_REJECTED]
    assert rejected[-1].data["reason"] == "expired" and rejected[-1].data["quote_id"] == old.quote_id
    assert sum(1 for e in session.events if e.type == E.APPROVAL_REQUIRED) == 2
    with pytest.raises(OfferNotFound):
        await agent.decide(session.id, approve=True, offer_id=old.offer_id)

    await agent.decide(session.id, approve=True, offer_id=fresh.offer_id)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.COMPLETED
    assert [p.metadata["quote_id"] for p in order_payments(ledger)] == [fresh.quote_id]


async def test_an_expired_quote_that_cannot_be_renewed_fails_cleanly(agent, ledger, clock, kestrel):
    session = await ready(agent)
    offer = session.offers[0]
    clock.advance(901)
    kestrel.discontinue(offer.product["sku"])
    with pytest.raises(OfferExpired):
        await agent.decide(session.id, approve=True, offer_id=offer.offer_id)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.FAILED and session.error_code == "requote_failed"
    assert order_payments(ledger) == []
    assert types(session)[-3:] == ["quote.rejected", "quote.rejected", "session.failed"]


class ReadableWallet:
    """The ledger's wallet plus a payer-scoped ``retrieve``, like ``PspWallet`` (to confirm refunds)."""

    def __init__(self, ledger):
        self.ledger, self.inner = ledger, ledger.wallet()

    async def pay(self, **kw):
        return await self.inner.pay(**kw)

    async def retrieve(self, payment_reference, payer_id):
        intent = self.ledger.intents[payment_reference]
        assert intent.payer_id == payer_id
        return intent


async def test_a_refund_confirmed_by_the_processor_is_reported_and_requoted(agent, net, kestrel, ledger, clock):
    """R2-08: the vendor's ``refunded: true`` is checked with the PSP before the shopper is told."""
    agent.payment_wallet = ReadableWallet(ledger)
    # The vendor sees the checkout only after quote and reservation expired: it refunds (§4.13.4).
    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, tool="checkout", before=lambda _: clock.advance(1000),
                                                   times=1))
    session = await ready(agent)
    first = session.offers[0]
    await agent.decide(session.id, approve=True, offer_id=first.offer_id)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.AWAITING_APPROVAL
    refund = next(e for e in session.events if e.type == E.QUOTE_REJECTED and e.data.get("refunded"))
    assert refund.actor == "kestrel-outdoor" and refund.data["code"] == "quote_expired"
    assert refund.data["refund_confirmed"] is True
    [paid] = order_payments(ledger)
    assert ledger.intents[paid.id].status == m.PaymentIntentStatus.REFUNDED
    assert session.wallet.ledger.total("order") == Decimal("0.00")

    fresh = session.offers[0]
    assert fresh.offer_id != first.offer_id
    await agent.decide(session.id, approve=True, offer_id=fresh.offer_id)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.COMPLETED and session.order.order.quote_id == fresh.quote_id


async def test_a_refund_claim_the_processor_does_not_confirm_is_not_believed(agent, net, kestrel, ledger, clock):
    """R2-08: a vendor answering ``refunded: true`` while keeping the money gets no second payment."""
    agent.payment_wallet = ReadableWallet(ledger)
    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, tool="checkout", times=1, fail={
        "code": "not_purchasable", "message": "gone", "details": {"refunded": True}}))
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.FAILED and session.error_code == "refund_unconfirmed"
    [paid] = order_payments(ledger)
    assert ledger.intents[paid.id].status == m.PaymentIntentStatus.SUCCEEDED
    assert session.wallet.ledger.total("order") == Decimal(paid.amount())  # still counted as spent
    assert session.pending_checkout is not None and len(order_payments(ledger)) == 1


async def test_without_a_way_to_read_payments_a_refund_claim_stays_unconfirmed(agent, net, kestrel, ledger, clock):
    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, tool="checkout", before=lambda _: clock.advance(1000),
                                                   times=1))
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.FAILED and session.error_code == "refund_unconfirmed"
    assert "unknown" in session.error


async def test_a_refund_pending_on_settlement_is_its_own_outcome(agent, net, kestrel, ledger):
    """R2-08: ``refund_pending`` is reported honestly and the payment keeps counting."""
    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, tool="checkout", times=1, fail={
        "code": "insufficient_stock", "message": "sold out",
        "details": {"refunded": False, "refund_pending": True, "refund_on_settle": True}}))
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.FAILED and session.error_code == "refund_pending"
    assert "will be refunded by the vendor once it settles" in session.error
    assert session.wallet.ledger.total("order") > 0


async def test_a_tampered_receipt_fails_the_session_and_is_stored_unverified(agent, net, kestrel, ledger):
    def forge(order):
        return {**order, "receipt": {**order["receipt"], "total": "0.01"}}

    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, tool="checkout", rewrite=forge))
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.FAILED and session.error_code == "receipt_invalid"
    verified = next(e for e in session.events if e.type == E.RECEIPT_VERIFIED)
    assert verified.data["verified"] is False
    assert session.order is not None and not session.order.receipt_verified


async def test_a_declined_order_payment_fails_cleanly_with_nothing_charged(agent, ledger, net, clock):
    inner = ledger.wallet()

    class DecliningOrders:
        async def pay(self, **kw):
            if kw["metadata"]["purpose"] == "order":
                kw["payer_id"] = kw["payer_id"] + "-decline"
            return await inner.pay(**kw)

    agent.payment_wallet = DecliningOrders()
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.FAILED and session.error_code == "payment_failed"
    assert all(p.status == m.PaymentIntentStatus.FAILED for p in order_payments(ledger))
    assert session.wallet.ledger.total("order") == Decimal("0.00")


async def test_a_request_for_another_country_than_the_address_is_refused(agent, ledger):
    session = await ready(agent, request("waterproof jacket, ship to Sweden"))
    assert session.state == S.FAILED and session.error_code == "destination_mismatch"
    assert ledger.intents == {}
    with pytest.raises(ValueError):
        request(ships_to="SE")


# --------------------------------------------------------------------------- review R1 fixes


async def test_r1_09_access_is_paid_by_card_even_in_a_bank_transfer_session(agent, ledger):
    session = await ready(agent, request(method="bank_transfer"))
    assert session.state == S.AWAITING_APPROVAL and session.method == "bank_transfer"
    access = [i for i in ledger.intents.values() if i.metadata["purpose"] == "access"]
    assert access and {i.method for i in access} == {"card"}


async def test_r1_06_a_vendor_that_does_not_accept_the_order_method_is_skipped_before_paying(agent, registry,
                                                                                          kestrel, ledger):
    registry.records[kestrel.vendor_id] = kestrel.record(
        payment=m.PaymentTerms(account_id=kestrel.account_id, methods=["card", "bank_transfer"]))
    session = await ready(agent, request(method="upi"))
    skip = next(s for s in session.skipped if s["vendor_id"] == "kestrel-outdoor")
    assert "does not accept upi" in skip["message"]
    assert access_total(ledger, kestrel.account_id) == 0 and sum(kestrel.calls.values()) == 0


async def test_r1_21_the_approval_is_granted_only_from_the_verified_quote(agent):
    session = await ready(agent)
    offer = session.offers[0]
    assert offer.verification.ok and offer.verification.value.quote_id == offer.quote_id
    seen = []
    real = session.wallet.pay_order

    async def spy(quote, approval, **kw):
        seen.append((approval, kw))
        return await real(quote, approval, **kw)

    session.wallet.pay_order = spy
    await agent.decide(session.id, approve=True, offer_id=offer.offer_id)
    await agent.wait(session.id, timeout=10)
    [(approval, kw)] = seen
    assert approval.verified and approval.signature_kid == offer.signature_kid
    assert kw["accepted_methods"] == ["card", "upi", "bank_transfer"] and kw["pay_to_account"] == "acct_kestrel_outdoor"
    assert session.wallet.trust is agent.trust


async def test_r1_21_the_wallet_reverifies_the_quote_and_refuses_when_trust_is_gone(agent, registry, kestrel, ledger):
    session = await ready(agent)
    registry.records[kestrel.vendor_id] = kestrel.record(verified=False)  # the registry stops vouching
    agent.trust.invalidate()
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.FAILED and session.error_code == "quote_invalid"
    assert order_payments(ledger) == []


async def test_r1_24_offers_in_another_currency_are_dropped_when_a_budget_is_set(agent, kestrel):
    kestrel.products["KST-JKT-001"]["currency"] = "USD"
    session = await ready(agent)
    assert [o.product["sku"] for o in session.offers] == ["KST-JKT-002"]


async def test_r1_02_a_quote_bound_to_an_earlier_access_token_is_requoted_with_a_new_approval(agent, net, kestrel,
                                                                                            ledger):
    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, tool="reserve", times=1,
                                                   fail={"code": "access_denied", "message": "other token"}))
    session = await ready(agent)
    old = session.offers[0]
    await agent.decide(session.id, approve=True, offer_id=old.offer_id)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.AWAITING_APPROVAL and order_payments(ledger) == []
    rejected = [e for e in session.events if e.type == E.QUOTE_REJECTED][-1]
    assert rejected.data["code"] == "access_denied" and rejected.actor == "kestrel-outdoor"
    fresh = session.offers[0]
    assert fresh.offer_id != old.offer_id
    await agent.decide(session.id, approve=True, offer_id=fresh.offer_id)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.COMPLETED and [p.metadata["quote_id"] for p in order_payments(ledger)] == [fresh.quote_id]


# --------------------------------------------------------------------------- review R2 fixes


class FlakyProcessor:
    """A payment wallet whose order payments fail with ``unavailable`` ``failures`` times, charging
    only when the call goes through (like a PSP that is down, then up)."""

    def __init__(self, ledger, failures):
        self.inner, self.failures, self.keys = ledger.wallet(), failures, []

    async def pay(self, **kw):
        from ashre.protocol.errors import AshreError, ErrorCode
        if kw["metadata"]["purpose"] == "order":
            self.keys.append(kw["idempotency_key"])
            if self.failures > 0:
                self.failures -= 1
                raise AshreError(ErrorCode.UNAVAILABLE, "payment processor answered HTTP 503", {"http_status": 503})
        return await self.inner.pay(**kw)


async def test_r2_03_transient_processor_failures_are_retried_with_the_same_key(agent, ledger):
    flaky = FlakyProcessor(ledger, failures=2)
    agent.payment_wallet = flaky
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.COMPLETED
    assert len(set(flaky.keys)) == 1 and len(flaky.keys) == 3 and len(order_payments(ledger)) == 1


async def test_r2_03_an_unknown_payment_outcome_is_resumable_and_never_charges_twice(agent, ledger):
    flaky = FlakyProcessor(ledger, failures=3)  # every attempt of the purchase fails
    agent.payment_wallet = flaky
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.FAILED and session.error_code == "checkout_incomplete"
    assert session.pending_checkout["payment_confirmed"] is False and order_payments(ledger) == []
    assert "never charges twice" in session.error
    session = await agent.resume_checkout(session.id)
    assert session.state == S.COMPLETED and session.order.receipt_verified
    assert len(order_payments(ledger)) == 1 and len(set(flaky.keys)) == 1
    with pytest.raises(SessionStateError):
        await agent.resume_checkout(session.id)


async def test_r2_03_resume_is_refused_when_there_is_nothing_to_resume(agent):
    session = await ready(agent)
    await agent.decide(session.id, approve=False)
    with pytest.raises(SessionStateError):
        await agent.resume_checkout(session.id)


async def test_r2_01_a_refused_callback_url_is_retried_once_without_it(net, ledger, clock, kestrel):
    agent = BuyerAgent(registry_url=REGISTRY_URL, http=net.http, payment_wallet=ledger.wallet(),
                       payer_id="shopper-1", clock=clock, callback_url="http://127.0.0.1:8000/cb")
    keys = []
    tamper = ToolTamper(kestrel.app, tool="checkout", times=1, before=lambda r: keys.append(
        r["params"]["arguments"]["idempotency_key"]), fail={
        "code": "invalid_request", "message": "callback_url refused: not publicly routable",
        "details": {"callback_url": "http://127.0.0.1:8000/cb"}})
    net.transport.mount(kestrel.origin, tamper)
    seen = []
    real = kestrel.app

    async def spy(scope, receive, send):
        body, more = b"", True
        while more:
            msg = await receive()
            body += msg.get("body", b"")
            more = msg.get("more_body", False)
        if b'"checkout"' in body:
            seen.append(json.loads(body)["params"]["arguments"])

        async def replay():
            return {"type": "http.request", "body": body, "more_body": False}

        await real(scope, replay, send)

    tamper.app = spy
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.COMPLETED and session.order.callbacks == "off"
    [retry] = seen
    assert "callback_url" not in retry and retry["idempotency_key"] == f"checkout-{session.order.order.quote_id}-nocb"
    assert keys == [f"checkout-{session.order.order.quote_id}"]
    assert len(order_payments(ledger)) == 1


async def test_r2_04_a_malformed_vendor_reply_skips_only_that_vendor(agent, net, kestrel, voltline):
    kestrel.add("KST-PB-20K", "Trail Power Bank 20000mAh USB-C", "54.00", category="power-banks",
                tags=["power", "bank", "usb-c"], attributes={"capacity_mah": 20000}, stock=9)
    net.transport.mount(voltline.origin, ToolTamper(voltline.app, tool="search_products",
                                                    rewrite=lambda r: {"results": "not a list"}))
    session = await ready(agent, request("USB-C power bank 20000mAh"))
    assert session.state == S.AWAITING_APPROVAL
    assert {s["vendor_id"]: s["reason"] for s in session.skipped} == {"voltline-components": "error"}
    assert [o.vendor_id for o in session.offers] == ["kestrel-outdoor"]


async def test_r2_15_finished_sessions_are_evicted_beyond_the_bound(net, ledger, clock):
    agent = BuyerAgent(registry_url=REGISTRY_URL, http=net.http, payment_wallet=ledger.wallet(),
                       payer_id="shopper-1", clock=clock, max_sessions=2)
    first = await ready(agent)
    await agent.decide(first.id, approve=False)
    clock.advance(1)
    second = await ready(agent)
    clock.advance(1)
    third = await agent.start(request())
    assert [s.id for s in agent.sessions()] == [third.id, second.id]  # running/awaiting sessions are kept
    with pytest.raises(SessionNotFound):
        agent.session(first.id)
    await agent.wait(third.id, timeout=10)


async def test_r2_15_large_wire_payloads_are_stored_as_a_preview(net, ledger, clock):
    agent = BuyerAgent(registry_url=REGISTRY_URL, http=net.http, payment_wallet=ledger.wallet(),
                       payer_id="shopper-1", clock=clock, max_wire_bytes=600)
    session = await ready(agent)
    capped = [e for e in session.events if e.type == E.WIRE and isinstance(e.wire.get("response"), dict)
              and e.wire["response"].get("truncated")]
    assert capped and all(e.wire["response"]["bytes"] > 600 and len(e.wire["response"]["preview"]) <= 600
                          for e in capped)


async def test_r2_17_summaries_and_errors_never_carry_full_payment_references(agent, net, kestrel, ledger):
    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, tool="checkout", fail={
        "code": "payment_invalid", "message": "payment pi_0123456789abcdef01234567 was already used"}))
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    text = json.dumps(session.snapshot()) + "".join(e.sse() for e in session.events if e.type != E.WIRE)
    assert "pi_0123456789abcdef01234567" not in text and "pi_…4567" in text
    assert not any(ref in text for ref in ledger.intents)


# --------------------------------------------------------------------------- callbacks, refresh, errors


async def test_callbacks_are_verified_and_applied_only_when_new(agent, kestrel, voltline):
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    order_id = session.order.order_id

    replay = await agent.process_callback(kestrel.signed_callback(order_id, "confirmed", sequence=1))
    assert not replay.applied and "sequence 1 <= last applied 1" in replay.reason
    forged = kestrel.signed_callback(order_id, "delivered")
    forged["tracking_number"] = "FAKE"
    result = await agent.process_callback(forged)
    assert not result.applied and not result.verified and result.known_order
    impostor = await agent.process_callback(voltline.signed_callback(order_id, "cancelled", sequence=9))
    assert not impostor.applied and not impostor.verified
    assert not (await agent.process_callback({"order_id": "ord_nope"})).known_order

    assert await agent.handle_callback(kestrel.signed_callback(order_id, "shipped", sequence=3, tracking_number="JJ1"))
    assert session.order.status == m.OrderStatus.SHIPPED and session.order.tracking_number == "JJ1"


async def test_refresh_order_polls_order_status_and_reverifies_the_receipt(agent, kestrel):
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    record = await agent.refresh_order(session.order.order_id)
    assert record.receipt_verified and [h.source for h in record.history] == ["checkout", "poll"]
    assert kestrel.calls["order_status"] == 1
    with pytest.raises(OrderNotFound):
        await agent.refresh_order("ord_unknown")


async def test_unknown_ids_raise_typed_errors(agent):
    with pytest.raises(SessionNotFound):
        agent.session("ses_nope")
    with pytest.raises(SessionNotFound):
        await agent.decide("ses_nope", approve=False)
    with pytest.raises(OrderNotFound):
        await agent.reorder("ord_nope", query_budget="0.10")


async def test_sessions_are_listed_newest_first(agent, clock):
    a = await ready(agent)
    clock.advance(5)
    b = await ready(agent)
    assert [s.id for s in agent.sessions()] == [b.id, a.id]


async def test_wait_times_out_instead_of_hanging(agent):
    session = await ready(agent)
    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.terminal


async def test_aclose_ends_running_sessions(agent):
    session = await agent.start(request())
    await agent.aclose()
    assert session.state == S.FAILED and session.error_code == "shutdown"


# --------------------------------------------------------------------------- advisor (optional Claude)


class FakeAdvisor:
    def __init__(self, intent=None, explanation=None, fail=False):
        self.intent, self.explanation, self.fail = intent, explanation, fail

    async def parse_intent(self, text):
        if self.fail:
            raise RuntimeError("boom")
        return self.intent

    async def explain(self, intent, ranked):
        if self.fail:
            raise RuntimeError("boom")
        return self.explanation


async def test_advisor_intent_and_explanation_are_used_when_available(agent):
    agent.advisor = FakeAdvisor(ShoppingIntent(raw=JACKET, query="jacket", keywords=["jacket"], max_price="160.00",
                                               ships_to="FI"), "The Fjell is cheapest.")
    session = await ready(agent)
    assert session.intent_source == "claude" and session.explanation == "The Fjell is cheapest."
    assert [o.product["sku"] for o in session.offers] == ["KST-JKT-002"]


async def test_a_failing_advisor_falls_back_to_the_rule_based_parser(agent):
    agent.advisor = FakeAdvisor(fail=True)
    session = await ready(agent)
    assert session.intent_source == "rules" and session.state == S.AWAITING_APPROVAL


# --------------------------------------------------------------------------- reorder


async def bought(agent, text=JACKET, sku="KST-JKT-001"):
    session = await ready(agent, request(text))
    offer = next(o for o in session.offers if o.product["sku"] == sku)
    await agent.decide(session.id, approve=True, offer_id=offer.offer_id)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.COMPLETED
    return session.order.order_id


async def test_reorder_of_a_deprecated_sku_offers_its_successor_with_a_notice(agent, kestrel, ledger):
    order_id = await bought(agent)
    kestrel.add("KST-JKT-101", "Storm Shell Waterproof Jacket v2", "199.00", category="jackets",
                tags=["waterproof"], stock=7, family="storm-shell")
    kestrel.deprecate("KST-JKT-001", replaced_by="KST-JKT-101")
    session = await agent.reorder(order_id, query_budget="0.10")
    await agent.wait(session.id, timeout=10)
    assert session.mode == "reorder" and session.reorder_of == order_id
    assert session.state == S.AWAITING_APPROVAL
    [offer] = session.offers
    sub = offer.substitution
    assert sub.kind == "successor" and sub.sku == "KST-JKT-001" and sub.successor_sku == "KST-JKT-101"
    assert sub.previous_unit_price == "189.00" and sub.replacement.unit_price == "199.00"
    assert sub.price_change == "+10.00" and sub.chain == ["KST-JKT-001", "KST-JKT-101"]
    assert "KST-JKT-101" in offer.explanation and [line.sku for line in offer.quote.lines] == ["KST-JKT-101"]
    assert session.plan[0].kind == "successor"
    assert session.events[0].data["mode"] == "reorder"

    await agent.decide(session.id, approve=True)
    await agent.wait(session.id, timeout=10)
    assert session.state == S.COMPLETED and session.order.order.lines[0].sku == "KST-JKT-101"


async def test_reorder_with_a_mirror_resolves_successors_from_the_change_feed(net, ledger, clock, kestrel):
    mirror = CatalogMirror(clock=clock)
    agent = BuyerAgent(registry_url=REGISTRY_URL, http=net.http, payment_wallet=ledger.wallet(),
                       payer_id="shopper-1", clock=clock, mirror=mirror)
    order_id = await bought(agent)
    kestrel.add("KST-JKT-101", "Storm Shell Waterproof Jacket v2", "199.00", category="jackets", stock=7)
    kestrel.discontinue("KST-JKT-001", replaced_by="KST-JKT-101")
    session = await agent.reorder(order_id, query_budget="0.10")
    await agent.wait(session.id, timeout=10)
    assert session.offers[0].substitution.successor_sku == "KST-JKT-101"
    assert mirror.count("kestrel-outdoor") == len(kestrel.products) and mirror.digest("kestrel-outdoor") == kestrel.digest()
    assert kestrel.calls["list_products"] >= 2  # access probe + full sync


async def test_reorder_of_a_discontinued_sku_without_successor_offers_alternatives(agent, kestrel):
    order_id = await bought(agent)
    kestrel.discontinue("KST-JKT-001")
    session = await agent.reorder(order_id, query_budget="0.10")
    await agent.wait(session.id, timeout=10)
    assert session.state == S.AWAITING_APPROVAL
    assert session.plan[0].kind == "alternatives" and len(session.plan[0].alternatives) == 2
    skus = [o.product["sku"] for o in session.offers]
    assert set(skus) == {"KST-JKT-002", "KST-JKT-003"} and len(session.offers) <= 3
    assert all(o.substitution.kind == "alternatives" and o.substitution.sku == "KST-JKT-001" for o in session.offers)


async def test_reorder_of_an_active_sku_quotes_the_same_product(agent, kestrel):
    order_id = await bought(agent)
    session = await agent.reorder(order_id, query_budget="0.10")
    await agent.wait(session.id, timeout=10)
    [offer] = session.offers
    assert offer.substitution is None and offer.quote.lines[0].sku == "KST-JKT-001"
    assert session.plan[0].kind == "same"


async def test_reorder_with_nothing_to_offer_fails_cleanly(agent, kestrel, ledger):
    order_id = await bought(agent)
    for sku in ("KST-JKT-001", "KST-JKT-002", "KST-JKT-003"):
        kestrel.discontinue(sku)
    session = await agent.reorder(order_id, query_budget="0.10")
    await agent.wait(session.id, timeout=10)
    assert session.state == S.FAILED and session.error_code == "no_offers"
    assert len(order_payments(ledger)) == 1  # only the original purchase
