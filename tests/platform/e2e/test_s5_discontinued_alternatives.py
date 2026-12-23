"""S5 — a purchased SKU is discontinued without a successor → the reorder proposes alternatives.

On the real Kestrel catalog: the shopper buys the Lepo Self-Inflating Mat (Regular); the merchant
discontinues it with no successor (as the Spring 2027 collection does); the reorder offers up to three
similar mats from Kestrel's own search (same category), each as a separately signed, verified offer.
"""

import pytest

from ashre.buyer.events import AgentEventType as E
from ashre.buyer.events import SessionState as S

from .conftest import approve, shop

pytestmark = pytest.mark.e2e

SKU = "KST-SM-LEPOSI-REG"
NOTE = "Self-inflating mat discontinued; no direct successor."


async def test_s5_reorder_of_a_discontinued_sku_without_successor_proposes_alternatives(real_stack, make_agent):
    agent = make_agent(real_stack)
    session = await shop(agent, "Lepo self-inflating sleeping mat regular")
    offer = next(o for o in session.offers if o.product["sku"] == SKU)
    original = (await approve(agent, session, offer.offer_id)).order
    assert original.order.lines[0].sku == SKU

    resp = await real_stack.admin("kestrel-outdoor", "POST", f"/admin/products/{SKU}/discontinue", json={"reason": NOTE})
    assert resp.status_code == 200 and resp.json()["status"] == "discontinued"

    reorder = await agent.reorder(original.order_id, query_budget="0.10")
    await agent.wait(reorder.id, timeout=30)
    assert reorder.state == S.AWAITING_APPROVAL, reorder.error

    [plan] = reorder.plan
    assert plan.kind == "alternatives" and plan.status == "discontinued" and plan.notice == NOTE
    assert 1 <= len(plan.alternatives) <= 3 and SKU not in {a.sku for a in plan.alternatives}

    assert 1 <= len(reorder.offers) <= 3
    for offer in reorder.offers:
        assert offer.signature_verified and offer.product["category"] == "sleeping-mats"
        sub = offer.substitution
        assert sub.kind == "alternatives" and sub.sku == SKU and sub.successor_sku == offer.quote.lines[0].sku
        assert sub.successor_sku in {a.sku for a in plan.alternatives} and sub.price_change is not None
    assert reorder.offers[0].product["sku"] == "KST-SM-LEPOAIR-REG"  # same family name and size first

    lookups = [e for e in reorder.events if e.type == E.VENDOR_SEARCH_RESULTS and e.data["query"].get("sku") == SKU]
    assert lookups and lookups[0].data["substitution"]["kind"] == "alternatives"

    chosen = reorder.offers[0]
    reorder = await approve(agent, reorder, chosen.offer_id)
    assert reorder.state == S.COMPLETED and reorder.order.receipt_verified
    assert reorder.order.order.lines[0].sku == chosen.quote.lines[0].sku


async def test_s5_the_discontinued_sku_itself_can_no_longer_be_quoted(real_stack, make_agent):
    agent = make_agent(real_stack)
    session = await shop(agent, "Lepo self-inflating sleeping mat regular")
    offer = next(o for o in session.offers if o.product["sku"] == SKU)
    original = (await approve(agent, session, offer.offer_id)).order
    await real_stack.admin("kestrel-outdoor", "POST", f"/admin/products/{SKU}/discontinue", json={"reason": NOTE})
    reorder = await agent.reorder(original.order_id, query_budget="0.10")
    await agent.wait(reorder.id, timeout=30)
    assert all(o.quote.lines[0].sku != SKU for o in reorder.offers)
