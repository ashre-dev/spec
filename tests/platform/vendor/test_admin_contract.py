"""Admin API shapes the console GUI relies on (console-ux §12.7), incl. ``POST /admin/scenarios/{name}``."""

from __future__ import annotations

from ashre.protocol.models import CatalogStats, Policies, Product
from ashre.seed.scenarios import refresh_plan

from .conftest import product

COUNT_KEYS = {"additions", "price_changes", "deprecations", "discontinuations"}


# ----------------------------------------------------------------- scenarios: seasonal refresh


async def test_seasonal_refresh_dry_run_reports_plan_and_counts_without_changing_anything(voltline):
    before = voltline.catalog.stats()
    resp = await voltline.admin("POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body == {"scenario": "seasonal-refresh", "name": "2027-Q1 range refresh", "dry_run": True,
                    "counts": {"additions": 40, "price_changes": 60, "deprecations": 30, "discontinuations": 10}}
    assert voltline.catalog.stats() == before


async def test_seasonal_refresh_apply_runs_the_seed_plan_and_returns_catalog_before_and_after(voltline):
    expected = refresh_plan("voltline-components", voltline.catalog.rows())
    before = voltline.catalog.stats().model_dump(mode="json")
    resp = await voltline.admin("POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": False})
    assert resp.status_code == 200
    body = resp.json()
    assert body["scenario"] == "seasonal-refresh" and body["dry_run"] is False and set(body["counts"]) == COUNT_KEYS
    assert body["catalog_before"] == before
    after = CatalogStats.model_validate(body["catalog"])
    assert body["catalog"] == voltline.catalog.stats().model_dump(mode="json")
    assert after.version == before["version"] + sum(body["counts"].values()) and body["result"]["errors"] == []
    assert (after.product_count, after.deprecated_count, after.discontinued_count) == (
        before["product_count"] + len(expected.additions), len(expected.deprecations), len(expected.discontinuations))
    for op in expected.deprecations:
        old = voltline.catalog.get_product(op.sku)
        assert old.status == "deprecated" and old.replaced_by == op.replaced_by
        assert voltline.catalog.get_product(op.replaced_by).purchasable
    for change in expected.price_changes:
        assert voltline.catalog.get_product(change.sku).price == change.price


async def test_seasonal_refresh_can_be_reapplied_safely(voltline):
    first = (await voltline.admin("POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": False})).json()
    dry = (await voltline.admin("POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": True})).json()
    # recomputed against the refreshed catalog: nothing left to add or retire
    assert dry["counts"]["additions"] == dry["counts"]["deprecations"] == dry["counts"]["discontinuations"] == 0
    again = (await voltline.admin("POST", "/admin/scenarios/seasonal-refresh", json={})).json()  # dry_run defaults false
    assert again["dry_run"] is False and again["result"]["errors"] == []
    assert again["catalog_before"] == first["catalog"]
    stats = voltline.catalog.stats()
    assert (stats.product_count, stats.deprecated_count, stats.discontinued_count) == (
        first["catalog"]["product_count"], first["catalog"]["deprecated_count"], first["catalog"]["discontinued_count"])
    assert again["catalog"]["version"] == first["catalog"]["version"] + again["counts"]["price_changes"]


async def test_kestrel_spring_refresh_runs_through_the_same_endpoint(kestrel):
    body = (await kestrel.admin("POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": False})).json()
    assert body["name"] == "Spring 2027 collection" and body["result"]["errors"] == []
    assert body["catalog"]["deprecated_count"] == body["counts"]["deprecations"]


async def test_unknown_scenarios_and_vendors_without_a_plan_are_not_found(h, voltline):
    resp = await voltline.admin("POST", "/admin/scenarios/black-friday", json={"dry_run": True})
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"
    resp = await h.admin("POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": True})
    assert resp.status_code == 404  # the fixture vendor has no seed scenario
    resp = await voltline.admin("POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": "maybe", "x": 1})
    assert resp.status_code == 400
    resp = await voltline.admin("POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": True},
                                headers={"X-Admin-Key": "wrong-key-123"})
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "unauthorized"


# ----------------------------------------------------------------- products table


async def test_products_listing_shape_is_paged_and_in_sku_order_even_with_a_query(voltline):
    body = (await voltline.admin("GET", "/admin/products", params={"page_size": 50})).json()
    assert {"total", "page", "page_size", "items"} <= set(body)
    assert body["total"] == voltline.catalog.product_count() and len(body["items"]) == 50
    skus = [Product.model_validate(p).sku for p in body["items"]]
    assert skus == sorted(skus)
    hits = (await voltline.admin("GET", "/admin/products", params={"q": "10k resistor", "page_size": 100})).json()
    hit_skus = [p["sku"] for p in hits["items"]]
    assert hit_skus == sorted(hit_skus) and hits["total"] == len(hit_skus) >= 4
    assert all(p["attributes"]["resistance_ohm"] == 10000 for p in hits["items"])  # every term must match
    assert sum(p["category"] == "resistors" for p in hits["items"]) >= 4
    by_sku = (await voltline.admin("GET", "/admin/products", params={"q": "PB-20000"})).json()
    assert [p["sku"] for p in by_sku["items"]] == ["VLT-PB-20000-PD45", "VLT-PB-20000-PD65"]
    assert (await voltline.admin("GET", "/admin/products", params={"page_size": 201})).status_code == 400


async def test_products_listing_filters_by_status_and_category(h):
    h.catalog.deprecate("BOOT-TRAIL-01")
    body = (await h.admin("GET", "/admin/products", params={"status": "deprecated"})).json()
    assert [p["sku"] for p in body["items"]] == ["BOOT-TRAIL-01"]
    body = (await h.admin("GET", "/admin/products", params={"category": "camping", "q": "tent"})).json()
    assert [p["sku"] for p in body["items"]] == ["TENT-2P-01", "TENT-3P-01"]


async def test_create_patch_stock_and_lifecycle_bodies_per_console_contract(h):
    created = await h.admin("POST", "/admin/products",
                            json=product("TARP-01", "Ridge Tarp", "camping", "59.00", 5).model_dump(mode="json"))
    assert created.status_code == 201 and created.json()["version"] == 1
    patched = (await h.admin("PATCH", "/admin/products/TARP-01", json={"price": "62.90"})).json()
    assert patched["price"] == "62.90" and patched["version"] == 2
    stock = (await h.admin("POST", "/admin/products/TARP-01/stock", json={"stock": 40})).json()
    assert stock["stock"] == 40 and stock["version"] == 2  # inventory bumps nothing
    assert (await h.admin("POST", "/admin/products/TARP-01/stock", json={"stock": 1, "delta": 1})).status_code == 400
    dep = (await h.admin("POST", "/admin/products/TENT-2P-01/deprecate",
                         json={"replaced_by": "TENT-3P-01", "sunset_at": "2027-02-14T23:59:59.000Z",
                               "note": "Replaced by the 3-person model"})).json()
    assert (dep["status"], dep["replaced_by"], dep["sunset_at"], dep["lifecycle_note"]) == (
        "deprecated", "TENT-3P-01", "2027-02-14T23:59:59.000Z", "Replaced by the 3-person model")
    react = (await h.admin("POST", "/admin/products/TENT-2P-01/reactivate", json={})).json()
    assert react["status"] == "active" and react["replaced_by"] is None
    disc = (await h.admin("POST", "/admin/products/TARP-01/discontinue", json={"replaced_by": None, "note": "gone"}))
    assert disc.json()["status"] == "discontinued"
    tomb = await h.admin("POST", "/admin/products/TARP-01/reactivate", json={})
    assert tomb.status_code == 409 and tomb.json()["error"]["code"] == "conflict"


# ----------------------------------------------------------------- orders, policies


async def test_orders_listing_hides_order_tokens_and_status_change_reports_callback_block(h):
    order = await h.buy({"STOVE-01": 1})
    listing = (await h.admin("GET", "/admin/orders")).json()
    assert {"total", "page", "page_size", "items"} <= set(listing)
    assert listing["items"][0]["order_id"] == order["order_id"] and "order_token" not in listing["items"][0]
    out = (await h.admin("POST", f"/admin/orders/{order['order_id']}/status",
                         json={"status": "shipped", "tracking_number": "JJFI6012345678", "note": None})).json()
    assert out["order"]["status"] == "shipped" and out["order"]["status_sequence"] == 2
    assert "order_token" not in out["order"]
    assert out["callback"] == {"attempted": False, "delivered": False, "http_status": None, "sequence": None,
                               "error": None}


async def test_policies_can_be_changed_at_runtime_and_shrinking_retention_prunes_the_feed(h):
    assert (await h.admin("GET", "/admin/policies")).json() == Policies().model_dump(mode="json")
    for i in range(30):
        h.catalog.update_product("STOVE-01", {"price": f"{40 + i}.00"})
    version = h.catalog.version()
    resp = await h.admin("PATCH", "/admin/policies", json={"feed_retention_events": 10})
    assert resp.status_code == 200 and resp.json()["feed_retention_events"] == 10
    assert h.service.manifest().policies.feed_retention_events == 10
    assert h.service.catalog_info().policies.feed_retention_events == 10
    assert h.catalog.oldest_retained_version() == version - 9
    assert h.catalog.changes(0).resync_required is True
    assert (await h.admin("PATCH", "/admin/policies", json={"feed_retention_events": 1})).status_code == 400
    assert (await h.admin("PATCH", "/admin/policies", json={"nope": 1})).status_code == 400
