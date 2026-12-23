"""S3 — "100 × 10k ohm resistor" among ~600 SKUs → the volume discount is in the signed quote.

Proves large-catalog search plus vendor policy (Voltline: ≥10 units −5 %, ≥100 units −12 %) on the
real Voltline Components catalog, end to end through the buyer agent.
"""

from decimal import ROUND_HALF_UP, Decimal

import pytest

from ashre.buyer.events import SessionState as S
from ashre.buyer.trust import TrustStore

from .conftest import SHIP_DE, approve, shop

pytestmark = pytest.mark.e2e


async def test_s3_hundred_resistors_get_the_12_percent_tier_in_the_signed_quote(real_stack, make_agent):
    trust = TrustStore(real_stack.registry_url, real_stack.http, clock=real_stack.clock)
    voltline = next(r for r in await trust.discover() if r.vendor_id == "voltline-components")
    assert voltline.catalog.product_count >= 550

    agent = make_agent(real_stack)
    session = await shop(agent, "100 x 10k ohm resistor", shipping=SHIP_DE)
    assert session.state == S.AWAITING_APPROVAL
    assert session.intent.quantity == 100 and session.intent.attributes["resistance_ohm"] == 10000
    assert session.offers and all(o.vendor_id == "voltline-components" for o in session.offers)

    best = session.offers[0]
    assert best.product["attributes"]["resistance_ohm"] == 10000 and best.product["category"] == "resistors"
    [line] = best.quote.lines
    assert line.quantity == 100
    expected = (Decimal(line.line_total) * Decimal("0.12")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    assert Decimal(line.line_discount) == expected > 0
    q = best.quote
    assert Decimal(q.total) == Decimal(q.subtotal) - Decimal(q.discount) + Decimal(q.shipping)
    assert (await trust.verify_quote(best.raw_quote, "voltline-components")).ok

    session = await approve(agent, session, best.offer_id)
    assert session.state == S.COMPLETED and session.order.receipt_verified
    receipt = session.order.receipt_raw
    assert receipt["discount"] == q.discount and receipt["total"] == q.total
    assert session.order.order.shipping_address.country == "DE"


async def test_s3_ten_units_get_the_5_percent_tier(real_stack, make_agent):
    agent = make_agent(real_stack)
    session = await shop(agent, "10 x 10k ohm resistor", shipping=SHIP_DE)
    [line] = session.offers[0].quote.lines
    expected = (Decimal(line.line_total) * Decimal("0.05")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    assert line.quantity == 10 and Decimal(line.line_discount) == expected
