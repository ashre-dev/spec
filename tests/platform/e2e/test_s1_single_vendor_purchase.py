"""S1 — "waterproof rain jacket under €200, ship to FI" → Kestrel offer → approve → order + verified receipt.

Proves catalog discovery, paid access (HTTP 402) and a secure purchase over the real protocol, on the
real Kestrel Outdoor catalog (~120 SKUs) with the real registry and PSP simulator.
"""

from decimal import Decimal

import pytest

from ashre.buyer.events import SessionState as S
from ashre.buyer.trust import TrustStore

from .conftest import approve, event_types, shop

pytestmark = pytest.mark.e2e

REQUEST = "waterproof rain jacket under €200, ship to FI"


async def test_s1_shopper_buys_a_kestrel_rain_jacket_with_a_verified_receipt(real_stack, make_agent):
    agent = make_agent(real_stack)
    session = await shop(agent, REQUEST)

    assert session.state == S.AWAITING_APPROVAL
    assert session.offers and all(o.vendor_id == "kestrel-outdoor" for o in session.offers)
    for offer in session.offers:
        assert offer.signature_verified and offer.verified
        assert offer.product["category"] == "rain-jackets"
        assert Decimal(offer.quote.lines[0].unit_price) <= Decimal("200.00") and offer.quote.ships_to == "FI"
    assert session.wallet.access_spent <= Decimal("0.50")

    best = session.offers[0]
    stock_before = (await real_stack.admin("kestrel-outdoor", "GET", f"/admin/products/{best.product['sku']}")).json()
    session = await approve(agent, session, best.offer_id)

    assert session.state == S.COMPLETED, session.error
    record = session.order
    assert record.receipt_verified and record.status.value == "confirmed"
    assert record.order.total == best.total and record.order.quote_id == best.quote_id
    assert record.order.shipping_address.country == "FI" and record.order.payer_id == "shopper-aino"

    # The receipt verifies independently with the key the registry serves for Kestrel.
    trust = TrustStore(real_stack.registry_url, real_stack.http, clock=real_stack.clock)
    assert (await trust.verify_receipt(record.receipt_raw, "kestrel-outdoor")).ok

    # The vendor committed the stock and holds the order; the PSP holds the succeeded payment.
    stock_after = (await real_stack.admin("kestrel-outdoor", "GET", f"/admin/products/{best.product['sku']}")).json()
    assert stock_after["stock"] == stock_before["stock"] - 1
    orders = (await real_stack.admin("kestrel-outdoor", "GET", "/admin/orders")).json()["items"]
    assert [o["order_id"] for o in orders] == [record.order_id]
    intents = await real_stack.psp_admin().list_for("acct_kestrel")
    paid = next(i for i in intents if i.id == record.order.payment_reference)
    assert paid.status == "succeeded" and paid.amount() == Decimal(best.total)
    assert paid.metadata == {"purpose": "order", "vendor_id": "kestrel-outdoor", "quote_id": best.quote_id}

    # The whole agent-to-agent conversation is on the event stream, ending in session.completed.
    seen = event_types(session)
    for step in ("session.started", "registry.discovered", "vendor.connected", "vendor.payment_required",
                 "payment.access_paid", "vendor.access_granted", "vendor.search_results", "quote.received",
                 "quote.verified", "approval.required", "approval.granted", "reservation.held", "payment.order_paid",
                 "order.placed", "receipt.verified", "session.completed"):
        assert step in seen, step
    assert seen[-1] == "session.completed"
    tools = {e.data.get("tool") for e in session.events if e.type.value == "wire"}
    assert {"catalog_info", "search_products", "redeem_access", "create_quote", "reserve", "checkout"} <= tools


async def test_s1_the_shopper_sees_the_order_in_the_order_book(real_stack, make_agent):
    agent = make_agent(real_stack)
    session = await approve(agent, await shop(agent, REQUEST))
    [stored] = agent.orders()
    assert stored.order_id == session.order.order_id and stored.session_id == session.id
    snap = session.snapshot()
    assert snap["state"] == "completed" and snap["order"]["receipt_verified"] is True
    assert snap["spent"]["access"] == "0.07"  # Kestrel 0.05 + Voltline 0.02, both searched in parallel
