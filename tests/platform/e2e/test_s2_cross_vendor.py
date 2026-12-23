"""S2 — "USB-C power bank 20000mAh" → offers from both vendors compared → the shopper picks the cheaper
verified offer. Proves multi-vendor agent-to-agent search in parallel (each vendor paid for access
within one query budget) on the real Kestrel and Voltline catalogs.
"""

from decimal import Decimal

import pytest

from ashre.buyer.events import AgentEventType as E
from ashre.buyer.events import SessionState as S

from .conftest import approve, shop

pytestmark = pytest.mark.e2e


async def test_s2_offers_from_both_vendors_and_the_shopper_picks_the_cheaper_one(real_stack, make_agent):
    agent = make_agent(real_stack)
    session = await shop(agent, "USB-C power bank 20000mAh")
    assert session.state == S.AWAITING_APPROVAL

    vendors = {o.vendor_id for o in session.offers}
    assert vendors == {"kestrel-outdoor", "voltline-components"}
    assert all(o.signature_verified and o.verified for o in session.offers)
    assert all(o.product["category"] == "power-banks" for o in session.offers)
    assert all(o.product["attributes"].get("capacity_mah") == 20000 for o in session.offers)

    # Both vendors were paid for access (HTTP 402) from the same budget, and searched.
    paid = {e.data["vendor_id"]: e.data["amount"] for e in session.events if e.type == E.PAYMENT_ACCESS_PAID}
    assert paid == {"kestrel-outdoor": "0.05", "voltline-components": "0.02"}
    searched = {e.actor for e in session.events if e.type == E.VENDOR_SEARCH_RESULTS}
    assert searched == {"kestrel-outdoor", "voltline-components"}
    assert session.wallet.access_spent == Decimal("0.07")

    cheapest = min(session.offers, key=lambda o: Decimal(o.total))
    assert cheapest.vendor_id == "voltline-components" and cheapest.recommended
    session = await approve(agent, session, cheapest.offer_id)
    assert session.state == S.COMPLETED and session.order.receipt_verified
    assert session.order.vendor_id == "voltline-components" and session.order.order.total == cheapest.total
    # Only the chosen vendor was paid for the order.
    orders = [e for e in session.wallet.ledger.entries if e.kind == "order"]
    assert [(e.vendor_id, e.amount) for e in orders] == [("voltline-components", cheapest.total)]


async def test_s2_a_vendor_that_is_down_does_not_stop_the_comparison(real_stack, make_agent):
    agent = make_agent(real_stack)
    real_stack.transport.unmount("http://kestrel.test")
    session = await shop(agent, "USB-C power bank 20000mAh")
    assert session.state == S.AWAITING_APPROVAL
    assert {s["vendor_id"]: s["reason"] for s in session.skipped} == {"kestrel-outdoor": "unreachable"}
    assert {o.vendor_id for o in session.offers} == {"voltline-components"}
    assert (await approve(agent, session)).state == S.COMPLETED
