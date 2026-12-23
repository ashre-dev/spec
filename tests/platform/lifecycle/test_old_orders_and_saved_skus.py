"""Old orders and saved SKUs keep resolving after a range refresh: tombstones with ``replaced_by``,
deprecation notices on quotes before sunset, and ``quote_rejected`` with successors or alternatives after."""

from __future__ import annotations

import pytest

from ashre.buyer.vendor_session import QuoteRejected

from .conftest import VOLTLINE

DEPRECATED = "VLT-PB-20000-PD45"          # → VLT-PB-20000-PD45-G2 (deprecated, still sold until sunset)
DISCONTINUED_SUCCESSOR = "VLT-LED-5MM-RGBCA-P10"  # → VLT-LED-5MM-RGBCC-P10 (discontinued with successor)
DISCONTINUED_ALONE = "VLT-CBL-C2MB-1M"   # discontinued, no successor


@pytest.fixture
async def refreshed(make_shopper):
    """A shopper who bought three soon-to-be-retired SKUs, then the merchant ran the seasonal refresh."""
    shopper = await make_shopper(VOLTLINE)
    session = await shopper.session(VOLTLINE)
    await shopper.mirror.full_sync(session, VOLTLINE)
    items = [{"sku": DEPRECATED, "quantity": 1}, {"sku": DISCONTINUED_SUCCESSOR, "quantity": 2},
             {"sku": DISCONTINUED_ALONE, "quantity": 3}]
    signed, placed = await shopper.buy(VOLTLINE, items, "DE")
    assert placed.order.status == "confirmed"
    applied = await shopper.refresh(VOLTLINE)
    assert set(applied["result"]["deprecated"]) >= {DEPRECATED}
    assert set(applied["result"]["discontinued"]) >= {DISCONTINUED_SUCCESSOR, DISCONTINUED_ALONE}
    await shopper.mirror.delta_sync(session, VOLTLINE)
    return shopper, session, signed, placed


async def test_old_orders_still_resolve_with_verifiable_receipts(refreshed):
    shopper, session, signed, placed = refreshed
    status = await session.order_status(placed.order.order_id, placed.order_token)
    assert status.order.status == "confirmed" and status.order.total == signed.quote.total
    assert [line.sku for line in status.order.lines] == [line.sku for line in signed.quote.lines]
    assert (await shopper.trust.verify_receipt(status.receipt_raw, VOLTLINE)).ok


async def test_every_sku_of_an_old_order_resolves_to_its_tombstone_or_deprecated_record(refreshed):
    shopper, session, _, placed = refreshed
    products = {line.sku: await session.get_product(line.sku) for line in placed.order.lines}
    dep = products[DEPRECATED]
    assert dep.status == "deprecated" and dep.replaced_by == "VLT-PB-20000-PD45-G2" and dep.purchasable
    assert dep.sunset_at is not None and dep.lifecycle_note
    tomb = products[DISCONTINUED_SUCCESSOR]
    assert tomb.status == "discontinued" and tomb.replaced_by == "VLT-LED-5MM-RGBCC-P10" and not tomb.purchasable
    alone = products[DISCONTINUED_ALONE]
    assert alone.status == "discontinued" and alone.replaced_by is None and not alone.purchasable
    for sku, product in products.items():  # the mirror holds the same versions
        assert shopper.mirror.get(VOLTLINE, sku).version == product.version


async def test_quotes_for_deprecated_skus_before_sunset_carry_the_notice(refreshed):
    shopper, session, _, _ = refreshed
    signed = await session.quote([{"sku": DEPRECATED, "quantity": 1}], "DE")
    line = signed.quote.lines[0]
    assert line.status == "deprecated" and line.replaced_by == "VLT-PB-20000-PD45-G2"
    assert line.sunset_at == (await session.get_product(DEPRECATED)).sunset_at
    assert "replaced by VLT-PB-20000-PD45-G2" in line.notice
    assert (await shopper.trust.verify_quote(signed.raw, VOLTLINE)).ok


async def test_discontinued_skus_are_rejected_with_successor_or_alternatives(refreshed):
    shopper, session, _, _ = refreshed
    with pytest.raises(QuoteRejected) as exc:
        await session.quote([{"sku": DISCONTINUED_SUCCESSOR, "quantity": 2}, {"sku": DISCONTINUED_ALONE, "quantity": 1}],
                            "DE")
    issues = {i.sku: i for i in exc.value.rejection.lines}
    assert issues[DISCONTINUED_SUCCESSOR].reason == "not_purchasable"
    assert issues[DISCONTINUED_SUCCESSOR].replaced_by == "VLT-LED-5MM-RGBCC-P10"
    assert issues[DISCONTINUED_ALONE].reason == "not_purchasable" and issues[DISCONTINUED_ALONE].replaced_by is None
    alternatives = issues[DISCONTINUED_ALONE].alternatives
    assert alternatives and DISCONTINUED_ALONE not in alternatives
    for sku in alternatives:
        alt = await session.get_product(sku)
        assert alt.purchasable and alt.category == "cables"
    assert exc.value.substitutes()[DISCONTINUED_SUCCESSOR][0] == "VLT-LED-5MM-RGBCC-P10"
    # a saved SKU's reorder through the mirror lands on the same successor the vendor names
    assert shopper.mirror.resolve_successor(VOLTLINE, DISCONTINUED_SUCCESSOR).product.sku == "VLT-LED-5MM-RGBCC-P10"
    assert shopper.mirror.resolve_successor(VOLTLINE, DEPRECATED).product.sku == "VLT-PB-20000-PD45-G2"


async def test_after_sunset_a_deprecated_sku_behaves_as_discontinued_but_still_resolves(refreshed):
    shopper, session, _, _ = refreshed
    shopper.stack.clock.advance(days=31)  # past the 30-day deprecation notice; access is re-bought on 402
    product = await session.get_product(DEPRECATED)
    assert product.status == "deprecated" and product.purchasable is False
    with pytest.raises(QuoteRejected) as exc:
        await session.quote([{"sku": DEPRECATED, "quantity": 1}], "DE")
    issue = exc.value.rejection.lines[0]
    assert issue.reason == "not_purchasable" and issue.replaced_by == "VLT-PB-20000-PD45-G2"
    found = await session.search({"query": "20000mah power bank", "include_deprecated": True, "page_size": 50})
    assert DEPRECATED not in {r.sku for r in found.results}
    assert "VLT-PB-20000-PD45-G2" in {r.sku for r in found.results}
    assert shopper.mirror.resolve_successor(VOLTLINE, DEPRECATED).product.sku == "VLT-PB-20000-PD45-G2"
