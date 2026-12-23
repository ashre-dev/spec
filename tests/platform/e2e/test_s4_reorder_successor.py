"""S4 — the merchant deprecates a purchased SKU with a successor at a new price → the shopper reorders →
the successor is proposed with a notice → approve → order.

Uses the real Voltline "2027-Q1 range refresh" (``ashre.seed.scenarios.refresh_plan``), applied through
the merchant admin API: it deprecates the 20000 mAh 45 W power bank in favour of its Gen 2 model at a
higher price (and changes ~100 other products). The reorder resolves the successor from the buyer's
catalog mirror, kept in sync through the change feed.
"""

from decimal import Decimal

import pytest

from ashre.buyer.events import SessionState as S
from ashre.seed import load_catalog
from ashre.seed.scenarios import refresh_plan

from .conftest import approve, shop

pytestmark = pytest.mark.e2e

OLD, NEW = "VLT-PB-20000-PD45", "VLT-PB-20000-PD45-G2"


async def buy_the_power_bank(agent):
    session = await shop(agent, "USB-C power bank 20000mAh")
    offer = next(o for o in session.offers if o.product["sku"] == OLD)
    session = await approve(agent, session, offer.offer_id)
    assert session.state == S.COMPLETED
    return session.order


async def run_seasonal_refresh(stack):
    plan = refresh_plan("voltline-components", load_catalog("voltline-components").products)
    assert any(op.sku == OLD and op.replaced_by == NEW for op in plan.deprecations)
    resp = await stack.admin("voltline-components", "POST", "/admin/plans", json=plan.model_dump(mode="json"))
    assert resp.status_code == 200, resp.text
    product = (await stack.admin("voltline-components", "GET", f"/admin/products/{OLD}")).json()
    assert product["status"] == "deprecated" and product["replaced_by"] == NEW
    return product


async def test_s4_reorder_of_a_deprecated_sku_proposes_its_successor_with_a_notice(real_stack, make_agent):
    agent = make_agent(real_stack, mirror=True)
    original = await buy_the_power_bank(agent)
    paid_before = original.order.lines[0].unit_price

    # A first reorder (before the refresh) syncs the mirror and offers the same SKU; the shopper cancels it.
    warmup = await agent.reorder(original.order_id, query_budget="0.10")
    await agent.wait(warmup.id, timeout=30)
    assert warmup.plan[0].kind == "same" and warmup.offers[0].quote.lines[0].sku == OLD
    await agent.cancel(warmup.id)
    synced_version = agent.mirror.version("voltline-components")

    deprecated = await run_seasonal_refresh(real_stack)

    session = await agent.reorder(original.order_id, query_budget="0.10")
    await agent.wait(session.id, timeout=30)
    assert session.state == S.AWAITING_APPROVAL, session.error
    assert session.mode == "reorder" and session.reorder_of == original.order_id

    [offer] = session.offers
    sub = offer.substitution
    assert sub.kind == "successor" and sub.sku == OLD and sub.successor_sku == NEW
    assert sub.status == "deprecated" and sub.chain == [OLD, NEW]
    assert sub.notice == deprecated["lifecycle_note"] and "Gen 2" in sub.notice
    assert sub.previous_unit_price == paid_before and sub.replacement.unit_price == "49.90"
    assert sub.price_change == f"+{Decimal('49.90') - Decimal(paid_before):.2f}"
    assert [line.sku for line in offer.quote.lines] == [NEW] and offer.signature_verified
    assert NEW in offer.explanation and "Gen 2" in offer.explanation

    # The mirror caught up through the change feed (delta sync) and matches the vendor's digest.
    assert agent.mirror.version("voltline-components") > synced_version
    info = (await real_stack.admin("voltline-components", "GET", "/admin/stats")).json()
    assert agent.mirror.digest("voltline-components") == info["catalog"]["digest"]

    session = await approve(agent, session)
    assert session.state == S.COMPLETED and session.order.receipt_verified
    assert [line.sku for line in session.order.order.lines] == [NEW]
    assert session.order.order.lines[0].unit_price == "49.90"


async def test_s4_without_a_mirror_the_successor_is_found_with_get_product(real_stack, make_agent):
    agent = make_agent(real_stack)
    original = await buy_the_power_bank(agent)
    await run_seasonal_refresh(real_stack)
    session = await agent.reorder(original.order_id, query_budget="0.05")
    await agent.wait(session.id, timeout=30)
    assert session.offers[0].substitution.successor_sku == NEW
    assert (await approve(agent, session)).state == S.COMPLETED
    assert session.wallet.access_spent == Decimal("0.02")  # one vendor, within the reorder budget
