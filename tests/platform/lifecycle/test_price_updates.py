"""Price updates vs. the price lock (S7): a quote's prices hold until ``expires_at``; after expiry the buyer
re-quotes at the new catalog price. Over the real protocol, with the merchant editing via the admin API."""

from __future__ import annotations

from decimal import Decimal

import pytest

from ashre.buyer.vendor_session import VendorToolError
from ashre.buyer.wallet import Approval

from .conftest import SHIP, VOLTLINE

SKU = "VLT-PB-20000-PD65"


async def test_price_rise_after_quote_does_not_change_the_quoted_price_before_expiry(make_shopper):
    shopper = await make_shopper(VOLTLINE)
    session = await shopper.session(VOLTLINE)
    await shopper.mirror.full_sync(session, VOLTLINE)
    old_price = (await session.get_product(SKU)).price
    signed = await session.quote([{"sku": SKU, "quantity": 2}], "FI")
    assert signed.quote.lines[0].unit_price == old_price

    new_price = f"{Decimal(old_price) + Decimal('10.00'):.2f}"
    updated = await shopper.admin(VOLTLINE, "PATCH", f"/admin/products/{SKU}", json={"price": new_price})
    assert updated["price"] == new_price
    delta = await shopper.mirror.delta_sync(session, VOLTLINE)  # the buyer's mirror learns the new price
    assert delta.events == 1 and shopper.mirror.get(VOLTLINE, SKU).price == new_price

    shopper.stack.clock.advance(600)  # still inside the 900 s quote TTL; no reservation needed
    payment = await shopper.wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=shopper.stack.clock))
    placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP["FI"])
    assert placed.order.status == "confirmed" and placed.order.total == signed.quote.total
    assert placed.order.lines[0].unit_price == old_price
    receipt = await shopper.trust.verify_receipt(placed.receipt_raw, VOLTLINE)
    assert receipt.ok and receipt.value.total == signed.quote.total


async def test_after_expiry_the_old_quote_is_refused_and_a_requote_uses_the_new_price(make_shopper):
    shopper = await make_shopper(VOLTLINE)
    session = await shopper.session(VOLTLINE)
    old_price = (await session.get_product(SKU)).price
    signed = await session.quote([{"sku": SKU, "quantity": 1}], "FI")
    lower = f"{Decimal(old_price) - Decimal('5.00'):.2f}"
    await shopper.admin(VOLTLINE, "PATCH", f"/admin/products/{SKU}", json={"price": lower})

    shopper.stack.clock.advance(901)
    with pytest.raises(VendorToolError) as exc:
        await session.reserve(signed.quote.quote_id)
    assert exc.value.code == "quote_expired"

    fresh = await session.quote([{"sku": SKU, "quantity": 1}], "FI")
    assert fresh.quote.lines[0].unit_price == lower != signed.quote.lines[0].unit_price
    assert Decimal(fresh.quote.subtotal) == Decimal(signed.quote.subtotal) - Decimal("5.00")
    _, placed = await shopper.buy(VOLTLINE, [{"sku": SKU, "quantity": 1}], "FI")
    assert placed.order.lines[0].unit_price == lower


async def test_a_held_reservation_keeps_the_locked_price_even_after_the_quote_expires(make_shopper):
    shopper = await make_shopper(VOLTLINE)
    session = await shopper.session(VOLTLINE)
    signed = await session.quote([{"sku": SKU, "quantity": 1}], "FI")
    shopper.stack.clock.advance(800)  # quote valid until t=900; reservation (600 s) runs until t=1400
    reservation = await session.reserve(signed.quote.quote_id)
    payment = await shopper.wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=shopper.stack.clock))
    up = f"{Decimal(signed.quote.lines[0].unit_price) + Decimal('20.00'):.2f}"
    await shopper.admin(VOLTLINE, "PATCH", f"/admin/products/{SKU}", json={"price": up})
    shopper.stack.clock.advance(200)  # t=1000: quote expired, reservation still held → honour rule
    placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP["FI"],
                                    reservation_id=reservation.reservation_id)
    assert placed.order.status == "confirmed" and placed.order.total == signed.quote.total
    assert placed.order.lines[0].unit_price == signed.quote.lines[0].unit_price != up
