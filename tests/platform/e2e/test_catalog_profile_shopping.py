"""Shopping across both listing levels (v0.3 draft): checkout-profile vendors give signed, price-locked offers;
catalog-profile shops (onboarded by the operator) give links to the merchant's own webshop and are never paid.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from ashre.buyer.agent import OfferNotFound
from ashre.buyer.events import SessionState as S
from ashre.onboard.demo_shop import create_demo_shop
from ashre.onboard.operator import Operator
from ashre.protocol import models as m
from ashre.stack import InProcessStack

from .conftest import event_types, shop

KUURA = "https://kuura-knitwear.example"


async def onboard_kuura(stack: InProcessStack) -> str:
    shop_app = create_demo_shop(KUURA, "shopify")
    stack.mount(KUURA, shop_app)
    shop_app.state.shop.declare("kuura-knitwear")
    operator = Operator(http=stack.http, registry_url=stack.registry_url, mount=stack.mount, clock=stack.clock)
    result = await operator.onboard(KUURA, ships_to=["FI", "SE"])
    assert result.status == "live", result.verification_error
    return result.vendor_id


async def test_quote_offers_and_shop_links_side_by_side(real_stack, make_agent):
    await onboard_kuura(real_stack)
    agent = make_agent(real_stack)
    session = await shop(agent, "merino socks")
    assert session.state == S.AWAITING_APPROVAL
    assert session.offers and all(o.vendor_id != "kuura-knitwear" for o in session.offers)  # quotes: checkout only
    assert session.shop_links and {link.vendor_id for link in session.shop_links} == {"kuura-knitwear"}
    best = session.shop_links[0]
    assert best.url.startswith(f"{KUURA}/products/") and best.operator == "ashre-hosted"
    assert best.public_dict()["price_is_indicative"] is True
    required = [e for e in session.events if e.type.value == "approval.required"][-1]
    assert required.data["shop_links"][0]["url"] == best.url
    snapshot = session.snapshot()
    assert snapshot["shop_links"][0]["kind"] == "shop_link"
    connected = [e for e in session.events if e.type.value == "vendor.connected" and e.data["vendor_id"] == "kuura-knitwear"]
    assert "catalog access is free" in connected[0].summary and connected[0].data["profile"] == "catalog"
    with pytest.raises(OfferNotFound):  # a shop link can never be approved or paid
        await agent.decide(session.id, approve=True, offer_id=best.sku)


async def test_only_catalog_shops_ends_with_links_and_no_payment_at_all(clock, make_agent):
    stack = await InProcessStack.start(clock=clock, vendors=[])
    try:
        await onboard_kuura(stack)
        agent = make_agent(stack)
        session = await shop(agent, "warm merino socks for hiking")
        assert session.state == S.COMPLETED and session.order is None and session.offers == []
        assert [link.sku for link in session.shop_links][0] == "SHP-70071"  # Hiking merino socks
        assert event_types(session)[-1] == "session.completed"
        assert "buy at https://kuura-knitwear.example/products/hiking-socks" in session.events[-1].summary
        assert Decimal(session.snapshot()["spent"]["access"]) == Decimal("0.00")
        assert not [e for e in session.events if e.type.value in ("vendor.payment_required", "payment.access_paid")]
    finally:
        await stack.aclose()


def test_shop_link_model_is_not_an_offer():
    from ashre.buyer.agent import ShopLink

    link = ShopLink(vendor_id="v", vendor_name="V", sku="SHP-1", name="x", price="1.00", currency="EUR",
                    in_stock=True, url="https://shop.example/p/x", rank=1)
    assert not hasattr(link, "quote") and link.public_dict()["kind"] == "shop_link"
    assert m.Product.model_fields.get("url") is not None
