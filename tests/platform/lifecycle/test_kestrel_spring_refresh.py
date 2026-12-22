"""Kestrel Outdoor (~121 SKUs): the "Spring 2027 collection" refresh keeps a buyer's mirror provably in sync."""

from __future__ import annotations

from .conftest import KESTREL


async def test_kestrel_spring_refresh_full_then_delta_sync_stays_equal(make_shopper):
    shopper = await make_shopper(KESTREL)
    session = await shopper.session(KESTREL)
    full = await shopper.mirror.full_sync(session, KESTREL)
    assert full.products >= 100 and full.digest == await shopper.vendor_digest(KESTREL)

    plan = shopper.expected_refresh(KESTREL)
    dry = await shopper.refresh(KESTREL, dry_run=True)
    assert dry["name"] == plan.name == "Spring 2027 collection"
    assert dry["counts"] == {"additions": len(plan.additions), "price_changes": len(plan.price_changes),
                             "deprecations": len(plan.deprecations), "discontinuations": len(plan.discontinuations)}
    assert shopper.mirror.digest(KESTREL) == await shopper.vendor_digest(KESTREL)  # dry run changed nothing

    applied = await shopper.refresh(KESTREL)
    assert applied["result"]["errors"] == [] and applied["counts"] == dry["counts"]
    delta = await shopper.mirror.delta_sync(session, KESTREL)
    assert delta.mode == "delta" and delta.events == sum(applied["counts"].values())
    info = await shopper.catalog_info(KESTREL)
    assert shopper.mirror.digest(KESTREL) == info.catalog.digest
    assert shopper.mirror.count(KESTREL) == info.catalog.product_count == full.products + len(plan.additions)

    for op in plan.deprecations:  # e.g. Fjell 2025 → Fjell 2027, Saukko 400 → 450R
        assert shopper.mirror.resolve_successor(KESTREL, op.sku).product.sku == op.replaced_by
    for op in plan.discontinuations:
        resolution = shopper.mirror.resolve_successor(KESTREL, op.sku)
        assert (resolution.product.sku if resolution.found else None) == op.replaced_by


async def test_kestrel_retention_overflow_resyncs_to_equality(make_shopper):
    shopper = await make_shopper(KESTREL)
    session = await shopper.session(KESTREL)
    await shopper.mirror.full_sync(session, KESTREL)
    await shopper.admin(KESTREL, "PATCH", "/admin/policies", json={"feed_retention_events": 10})
    applied = await shopper.refresh(KESTREL)
    assert sum(applied["counts"].values()) > 10
    result = await shopper.mirror.delta_sync(session, KESTREL)
    assert result.mode == "resync"
    assert shopper.mirror.digest(KESTREL) == await shopper.vendor_digest(KESTREL)
