"""Versioning, digest, change feed and cursor listing (content vs. inventory, PLAN §4.7)."""

from __future__ import annotations

import pytest

from ashre.protocol.canonical import catalog_digest
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import ListProductsParams, Policies

from .conftest import product


def events_since(h, version):
    return h.catalog.changes(version).events


async def test_seed_publishes_each_product_once_with_one_added_event(h):
    n = len(h.config.seed_products)
    assert h.catalog.version() == n
    feed = h.catalog.changes(0)
    assert [e.version for e in feed.events] == list(range(1, n + 1))
    assert {e.type for e in feed.events} == {"product.added"}
    first = feed.events[0]
    assert first.product_version == 1 and first.changes["status"] == [None, "active"]
    assert first.changes["name"][0] is None and first.changes["price"][0] is None
    assert all(p.version == 1 for p in h.catalog.list_products(ListProductsParams(limit=200)).items)


async def test_content_edit_bumps_product_and_catalog_version_and_emits_exactly_one_event(h):
    v0 = h.catalog.version()
    p = h.catalog.update_product("JKT-FLEECE-01", {"name": "Tundra Fleece Jacket 2", "tags": ["fleece"]})
    assert p.version == 2 and h.catalog.version() == v0 + 1
    events = events_since(h, v0)
    assert len(events) == 1
    ev = events[0]
    assert ev.type == "product.updated" and ev.sku == "JKT-FLEECE-01" and ev.version == v0 + 1
    assert ev.product_version == 2 and ev.at == "2027-01-15T10:00:00.000Z"
    assert ev.changes == {"name": ["Tundra Fleece Jacket", "Tundra Fleece Jacket 2"],
                          "tags": [["fleece", "midlayer"], ["fleece"]]}


async def test_price_change_emits_price_changed_event_with_old_and_new(h):
    v0 = h.catalog.version()
    h.catalog.update_product("JKT-FLEECE-01", {"price": "85"})
    (ev,) = events_since(h, v0)
    assert ev.type == "product.price_changed" and ev.changes == {"price": ["79.00", "85.00"]}
    assert h.catalog.get_product("JKT-FLEECE-01").price == "85.00"


async def test_lifecycle_changes_are_versioned_events(h):
    v0 = h.catalog.version()
    h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02")
    h.catalog.reactivate("JKT-SHELL-01")
    h.catalog.discontinue("JKT-SHELL-01")
    events = events_since(h, v0)
    assert [e.type for e in events] == ["product.deprecated", "product.reactivated", "product.discontinued"]
    assert events[0].replaced_by == "JKT-SHELL-02"
    assert events[0].changes["status"] == ["active", "deprecated"]
    assert [e.product_version for e in events] == [2, 3, 4]


async def test_stock_edits_bump_nothing_and_emit_no_event(h):
    v0, digest0 = h.catalog.version(), h.catalog.digest()
    before = h.catalog.get_product("STOVE-01")
    h.catalog.set_stock("STOVE-01", set_to=3)
    h.catalog.set_stock("STOVE-01", delta=4)
    h.catalog.update_product("STOVE-01", {"stock": 9})
    await h.buy({"STOVE-01": 2})  # checkout decrements stock
    after = h.catalog.get_product("STOVE-01")
    assert after.stock == 7 and after.version == before.version and after.updated_at == before.updated_at
    assert h.catalog.version() == v0 and h.catalog.digest() == digest0
    assert events_since(h, v0) == []


async def test_noop_edit_emits_nothing(h):
    v0 = h.catalog.version()
    p = h.catalog.update_product("STOVE-01", {"name": "Ember Camp Stove", "price": "49.00"})
    assert p.version == 1 and h.catalog.version() == v0


async def test_digest_changes_iff_content_changes(h):
    d0 = h.catalog.digest()
    h.catalog.set_stock("STOVE-01", set_to=1)
    assert h.catalog.digest() == d0
    h.catalog.update_product("STOVE-01", {"description": "now with piezo"})
    d1 = h.catalog.digest()
    assert d1 != d0
    h.catalog.deprecate("STOVE-01")
    d2 = h.catalog.digest()
    assert d2 != d1
    h.catalog.update_product("STOVE-01", {"description": "now with piezo"})  # no-op
    assert h.catalog.digest() == d2


async def test_digest_matches_mirror_rebuilt_from_list_products(h):
    h.catalog.discontinue("JKT-DOWN-01")
    h.catalog.update_product("STOVE-01", {"price": "45.00"})
    mirror: dict[str, int] = {}
    cursor = None
    while True:
        page = h.catalog.list_products(ListProductsParams(cursor=cursor, limit=4))
        mirror.update({p.sku: p.version for p in page.items})
        cursor = page.next_cursor
        if cursor is None:
            break
    assert catalog_digest(mirror) == h.catalog.digest() == h.catalog.stats().digest
    assert len(mirror) == h.catalog.product_count()


async def test_change_feed_pages_in_version_order_with_has_more(h):
    v0 = h.catalog.version()
    for i in range(5):
        h.catalog.update_product("STOVE-01", {"description": f"rev {i}"})
    page1 = h.catalog.changes(v0, limit=2)
    assert [e.version for e in page1.events] == [v0 + 1, v0 + 2]
    assert page1.from_version == v0 and page1.to_version == v0 + 2 and page1.current_version == v0 + 5
    assert page1.has_more is True and page1.resync_required is False
    page2 = h.catalog.changes(page1.to_version, limit=2)
    page3 = h.catalog.changes(page2.to_version, limit=2)
    assert [e.version for e in page3.events] == [v0 + 5] and page3.has_more is False
    caught_up = h.catalog.changes(page3.to_version)
    assert caught_up.events == [] and caught_up.has_more is False and caught_up.to_version == v0 + 5


async def test_change_feed_requires_resync_when_since_is_older_than_retention(make_harness):
    h = make_harness(policies=Policies(feed_retention_events=10))
    n = len(h.config.seed_products)  # 14 seed events, only the last 10 are kept
    assert h.service.store.event_count() == 10
    stale = h.catalog.changes(0)
    assert stale.resync_required is True and stale.events == [] and stale.current_version == n
    assert stale.has_more is False
    oldest_kept = n - 10 + 1
    edge = h.catalog.changes(oldest_kept - 1)
    assert edge.resync_required is False and edge.events[0].version == oldest_kept
    assert h.catalog.changes(oldest_kept - 2).resync_required is True


async def test_change_feed_since_ahead_of_vendor_is_invalid_request(h):
    with pytest.raises(AshreError) as exc:
        h.catalog.changes(h.catalog.version() + 1)
    assert exc.value.code == ErrorCode.INVALID_REQUEST


async def test_list_products_pages_in_sku_order_with_opaque_cursor(h):
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        page = h.catalog.list_products(ListProductsParams(cursor=cursor, limit=5))
        pages += 1
        assert page.catalog_version == h.catalog.version()
        seen.extend(p.sku for p in page.items)
        cursor = page.next_cursor
        if cursor is None:
            break
        assert "JKT" not in cursor  # opaque
    assert seen == sorted(seen) and len(seen) == h.catalog.product_count() and pages == 3


async def test_list_products_include_inactive_false_lists_only_active(h):
    h.catalog.deprecate("JKT-SHELL-01")
    h.catalog.discontinue("JKT-DOWN-01")
    all_items = h.catalog.list_products(ListProductsParams(limit=200)).items
    assert {p.sku for p in all_items} >= {"JKT-SHELL-01", "JKT-DOWN-01"}
    active = h.catalog.list_products(ListProductsParams(limit=200, include_inactive=False)).items
    assert all(p.status == "active" for p in active)
    assert len(active) == len(all_items) - 2


async def test_list_products_rejects_garbage_cursor(h):
    with pytest.raises(AshreError) as exc:
        h.catalog.list_products(ListProductsParams(cursor="not-a-cursor"))
    assert exc.value.code == ErrorCode.INVALID_REQUEST


async def test_new_product_appears_in_feed_and_digest(h):
    v0, d0 = h.catalog.version(), h.catalog.digest()
    h.catalog.create_product(product("NEW-0001", "New Thing", "accessories", "9.99", 3))
    (ev,) = events_since(h, v0)
    assert ev.type == "product.added" and ev.product_version == 1 and ev.changes["price"] == [None, "9.99"]
    assert h.catalog.digest() != d0
