"""S7 — the price rises after quoting → checkout at the locked price before expiry; after expiry the
agent re-quotes at the new price and needs a new approval.

On the real Kestrel catalog; the merchant changes the price through the admin API while the shopper
is deciding.
"""

from decimal import Decimal

import pytest

from ashre.buyer.agent import OfferExpired
from ashre.buyer.events import AgentEventType as E
from ashre.buyer.events import SessionState as S

from .conftest import approve, shop

pytestmark = pytest.mark.e2e

REQUEST = "waterproof rain jacket under €200, ship to FI"


async def raise_price(stack, sku: str, by: str = "10.00") -> str:
    product = (await stack.admin("kestrel-outdoor", "GET", f"/admin/products/{sku}")).json()
    new = f"{Decimal(product['price']) + Decimal(by):.2f}"
    resp = await stack.admin("kestrel-outdoor", "PATCH", f"/admin/products/{sku}", json={"price": new})
    assert resp.status_code == 200 and resp.json()["price"] == new
    return new


async def test_s7_checkout_before_expiry_pays_the_locked_price(real_stack, make_agent, clock):
    agent = make_agent(real_stack)
    session = await shop(agent, REQUEST)
    offer = session.offers[0]
    locked = offer.quote.lines[0].unit_price
    new_price = await raise_price(real_stack, offer.product["sku"])
    assert Decimal(new_price) > Decimal(locked)

    clock.advance(600)  # still inside the 900 s price lock
    session = await approve(agent, session, offer.offer_id)
    assert session.state == S.COMPLETED and session.order.receipt_verified
    assert session.order.order.lines[0].unit_price == locked
    assert session.order.order.total == offer.total
    assert session.order.receipt_raw["total"] == offer.total


async def test_s7_after_expiry_the_agent_requotes_at_the_new_price_and_asks_again(real_stack, make_agent, clock):
    agent = make_agent(real_stack)
    session = await shop(agent, REQUEST)
    old = session.offers[0]
    new_price = await raise_price(real_stack, old.product["sku"])

    clock.advance(901)  # the price lock is over
    with pytest.raises(OfferExpired):
        await agent.decide(session.id, approve=True, offer_id=old.offer_id)
    await agent.wait(session.id, timeout=30)
    assert session.state == S.AWAITING_APPROVAL
    assert [e for e in session.wallet.ledger.entries if e.kind == "order"] == []  # nothing paid without approval

    fresh = next(o for o in session.offers if o.product["sku"] == old.product["sku"])
    assert fresh.offer_id != old.offer_id and fresh.quote.lines[0].unit_price == new_price
    assert Decimal(fresh.total) > Decimal(old.total) and f"was {old.total}" in fresh.explanation
    expired = [e for e in session.events if e.type == E.QUOTE_REJECTED and e.data["quote_id"] == old.quote_id]
    assert expired and expired[0].data["reason"] == "expired"
    assert sum(1 for e in session.events if e.type == E.APPROVAL_REQUIRED) == 2

    session = await approve(agent, session, fresh.offer_id)
    assert session.state == S.COMPLETED and session.order.order.lines[0].unit_price == new_price
    paid = [e for e in session.wallet.ledger.entries if e.kind == "order"]
    assert [(e.quote_id, e.amount) for e in paid] == [(fresh.quote_id, fresh.total)]
