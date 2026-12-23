"""S6 — catalog continuity at scale (PLAN §10): a buyer's mirror of Voltline (~606 SKUs) stays provably
in sync across a seasonal refresh, a retention overflow and edits made while it is paging.

Everything the buyer sees comes over MCP (``VendorSession``); the merchant acts through the admin API.
"""

from __future__ import annotations

from typing import Any

from ashre.protocol.models import ChangeFeed, ProductPage

from .conftest import VOLTLINE


async def test_full_sync_of_600_skus_reproduces_the_vendor_digest(make_shopper):
    shopper = await make_shopper(VOLTLINE)
    session = await shopper.session(VOLTLINE)
    result = await shopper.mirror.full_sync(session, VOLTLINE)
    info = await shopper.catalog_info(VOLTLINE)
    assert result.mode == "full" and result.products == info.catalog.product_count >= 600
    assert result.pages == -(-result.products // 200) and result.to_version == info.catalog.version
    assert shopper.mirror.digest(VOLTLINE) == info.catalog.digest == result.digest
    assert shopper.mirror.stats(VOLTLINE)["active_count"] == info.catalog.active_count
    # the registry's snapshot (refreshed from the well-known document) agrees too
    record = (await shopper.stack.http.post(f"{shopper.stack.registry_url}/v2/vendors/{VOLTLINE}/refresh")).json()
    assert record["catalog"]["digest"] == shopper.mirror.digest(VOLTLINE)


async def test_seasonal_refresh_then_delta_sync_is_equal_and_deprecations_resolve_to_successors(make_shopper):
    shopper = await make_shopper(VOLTLINE)
    session = await shopper.session(VOLTLINE)
    await shopper.mirror.full_sync(session, VOLTLINE)
    plan = shopper.expected_refresh(VOLTLINE)
    version_before = shopper.mirror.version(VOLTLINE)

    applied = await shopper.refresh(VOLTLINE)
    changes = sum(applied["counts"].values())
    assert applied["result"]["errors"] == [] and changes >= 130
    assert shopper.mirror.digest(VOLTLINE) != await shopper.vendor_digest(VOLTLINE)  # stale until synced

    delta = await shopper.mirror.delta_sync(session, VOLTLINE)
    assert delta.mode == "delta" and delta.events == changes
    assert (delta.from_version, delta.to_version) == (version_before, version_before + changes)
    assert len(delta.refetched) == len({e.sku for e in plan.deprecations} | {e.sku for e in plan.discontinuations}
                                       | {e.sku for e in plan.price_changes} | {a.sku for a in plan.additions})
    info = await shopper.catalog_info(VOLTLINE)
    assert shopper.mirror.digest(VOLTLINE) == info.catalog.digest
    stats = shopper.mirror.stats(VOLTLINE)
    assert (stats["product_count"], stats["deprecated_count"], stats["discontinued_count"]) == (
        info.catalog.product_count, info.catalog.deprecated_count, info.catalog.discontinued_count)

    # every deprecated product resolves to its (purchasable) successor in the mirror
    for op in plan.deprecations:
        resolution = shopper.mirror.resolve_successor(VOLTLINE, op.sku)
        assert resolution.replaced and resolution.product.sku == op.replaced_by, op.sku
        assert shopper.mirror.get(VOLTLINE, op.sku).status == "deprecated"
    for op in plan.discontinuations:
        resolution = shopper.mirror.resolve_successor(VOLTLINE, op.sku)
        if op.replaced_by:
            assert resolution.product is not None and resolution.product.sku == op.replaced_by
        else:
            assert not resolution.found and shopper.mirror.alternatives(VOLTLINE, op.sku), op.sku
    for change in plan.price_changes:
        assert shopper.mirror.get(VOLTLINE, change.sku).price == change.price

    # nothing more to apply: a second delta sync is a no-op
    again = await shopper.mirror.delta_sync(session, VOLTLINE)
    assert again.events == 0 and again.to_version == delta.to_version


async def test_retention_overflow_forces_resync_which_also_ends_equal(make_shopper):
    shopper = await make_shopper(VOLTLINE)
    session = await shopper.session(VOLTLINE)
    await shopper.mirror.full_sync(session, VOLTLINE)
    mirrored_at = shopper.mirror.version(VOLTLINE)

    policies = await shopper.admin(VOLTLINE, "PATCH", "/admin/policies", json={"feed_retention_events": 50})
    assert policies["feed_retention_events"] == 50
    assert (await shopper.catalog_info(VOLTLINE)).policies.feed_retention_events == 50
    applied = await shopper.refresh(VOLTLINE)
    assert sum(applied["counts"].values()) > 50  # more changes than the vendor now retains

    feed = await session.catalog_changes(mirrored_at)
    assert feed.resync_required is True and feed.events == []
    assert feed.oldest_retained_version == feed.current_version - 49 > mirrored_at + 1

    result = await shopper.mirror.delta_sync(session, VOLTLINE)
    assert result.mode == "resync" and result.from_version == mirrored_at
    assert shopper.mirror.digest(VOLTLINE) == await shopper.vendor_digest(VOLTLINE)
    assert shopper.mirror.version(VOLTLINE) == feed.current_version

    # after the resync the mirror is back inside the retained window: deltas work again
    await shopper.admin(VOLTLINE, "PATCH", "/admin/products/VLT-RES-025W-10K-P10", json={"price": "0.39"})
    delta = await shopper.mirror.delta_sync(session, VOLTLINE)
    assert delta.mode == "delta" and delta.events == 1
    assert shopper.mirror.digest(VOLTLINE) == await shopper.vendor_digest(VOLTLINE)


class EditsWhilePaging:
    """A ``MirrorSource`` around a ``VendorSession`` that lets the merchant edit the catalog right after
    the first ``list_products`` page — the race the mirror resume point exists for (PLAN §4.8)."""

    def __init__(self, session: Any, on_first_page: Any) -> None:
        self.session = session
        self.on_first_page = on_first_page
        self.pages: list[ProductPage] = []
        self.listed: set[str] = set()

    async def list_products(self, **kw: Any) -> ProductPage:
        page = await self.session.list_products(**kw)
        self.pages.append(page)
        self.listed.update(p.sku for p in page.items)
        if len(self.pages) == 1:
            await self.on_first_page(page)
        return page

    async def catalog_changes(self, since_version: int, *, limit: int = 500) -> ChangeFeed:
        return await self.session.catalog_changes(since_version, limit=limit)

    async def get_product(self, sku: str):
        return await self.session.get_product(sku)


async def test_edits_made_while_a_full_sync_is_paging_are_caught_by_the_resume_rule(make_shopper):
    shopper = await make_shopper(VOLTLINE)
    session = await shopper.session(VOLTLINE)
    edited: dict[str, str] = {}

    async def merchant_edits(first_page: ProductPage) -> None:
        early, late = first_page.items[0].sku, first_page.items[-1].sku
        # 1. a product already listed on page 1 changes price
        await shopper.admin(VOLTLINE, "PATCH", f"/admin/products/{early}", json={"price": "999.00"})
        # 2. a new product whose SKU sorts before the cursor: the listing can never see it
        new = {"sku": "VLT-AAA-PROTO-01", "name": "Prototype kit", "category": "breadboards", "price": "9.90",
               "currency": "EUR", "stock": 10}
        await shopper.admin(VOLTLINE, "POST", "/admin/products", json=new)
        # 3. a product on a later page is deprecated (the listing sees the new version; the feed replays it)
        later = (await shopper.admin(VOLTLINE, "GET", "/admin/products", params={"q": "VLT-SLD-LW-IRON60"}))
        await shopper.admin(VOLTLINE, "POST", "/admin/products/VLT-SLD-LW-IRON60/deprecate",
                            json={"replaced_by": "VLT-SLD-LW-ST80", "note": "use the station"})
        edited.update(early=early, late=late, new=new["sku"], deprecated=later["items"][0]["sku"])

    source = EditsWhilePaging(session, merchant_edits)
    result = await shopper.mirror.full_sync(source, VOLTLINE)

    first_version = source.pages[0].catalog_version
    assert source.pages[-1].catalog_version == first_version + 3  # pages after the edits saw newer versions
    assert edited["new"] not in source.listed  # the listing alone would have missed the new product
    assert result.from_version == first_version and result.events == 3 and result.to_version == first_version + 3
    assert shopper.mirror.get(VOLTLINE, edited["new"]) is not None
    assert shopper.mirror.get(VOLTLINE, edited["early"]).price == "999.00"
    deprecated = shopper.mirror.get(VOLTLINE, edited["deprecated"])
    assert deprecated.status == "deprecated" and deprecated.replaced_by == "VLT-SLD-LW-ST80"
    assert shopper.mirror.digest(VOLTLINE) == await shopper.vendor_digest(VOLTLINE)
    assert shopper.mirror.version(VOLTLINE) == first_version + 3
