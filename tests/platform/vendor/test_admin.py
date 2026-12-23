"""Merchant admin API: auth, product CRUD, lifecycle, stock, import, feed, orders, stats, plans."""

from __future__ import annotations

import pytest

from ashre.seed.models import LifecycleOp, PriceChange, RefreshPlan

from .conftest import product


def new_product(sku: str = "NEW-TENT-01", **kw) -> dict:
    body = {"sku": sku, "name": "Lynx 1-Person Tent", "category": "camping", "price": "199.00", "currency": "EUR",
            "stock": 4, "tags": ["Tent", "ultralight"], "description": "Solo shelter."}
    body.update(kw)
    return body


# ----------------------------------------------------------------- auth & error shape


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Key": "wrong-key-123"}, {"X-Admin-Key": ""}])
async def test_admin_requires_the_admin_key(h, headers):
    for method, path in [("GET", "/admin/products"), ("GET", "/admin/stats"), ("POST", "/admin/import"),
                         ("GET", "/admin/orders"), ("POST", "/admin/products/STOVE-01/discontinue")]:
        resp = await h.http.request(method, f"{h.config.base_url}{path}", headers=headers)
        assert resp.status_code == 401, path
        assert resp.json()["error"]["code"] == "unauthorized"
    assert h.catalog.get_product("STOVE-01").status == "active"


async def test_admin_validation_errors_use_the_rest_error_shape(h):
    resp = await h.admin("POST", "/admin/products", json={"sku": "bad sku", "name": ""})
    assert resp.status_code == 400
    err = resp.json()["error"]
    assert err["code"] == "invalid_request" and err["details"]["errors"]
    resp = await h.admin("GET", "/admin/products/NOPE-0001")
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"


# ----------------------------------------------------------------- products


async def test_admin_create_get_and_patch_a_product(h):
    v0 = h.catalog.version()
    resp = await h.admin("POST", "/admin/products", json=new_product())
    assert resp.status_code == 201
    created = resp.json()
    assert created["status"] == "active" and created["version"] == 1 and created["tags"] == ["tent", "ultralight"]
    assert created["ships_to"] == h.config.ships_to and created["available"] == 4
    got = (await h.admin("GET", "/admin/products/new-tent-01")).json()
    assert got["sku"] == "NEW-TENT-01"
    resp = await h.admin("PATCH", "/admin/products/NEW-TENT-01", json={"price": "189", "brand": "Kestrel", "stock": 9})
    patched = resp.json()
    assert resp.status_code == 200 and patched["price"] == "189.00" and patched["brand"] == "Kestrel"
    assert patched["stock"] == 9 and patched["version"] == 2
    resp = await h.admin("PATCH", "/admin/products/NEW-TENT-01", json={"brand": None})
    assert resp.json()["brand"] is None and resp.json()["version"] == 3
    assert h.catalog.version() == v0 + 3


async def test_admin_create_existing_sku_is_a_conflict(h):
    resp = await h.admin("POST", "/admin/products", json=new_product("STOVE-01"))
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"


async def test_admin_create_rejects_a_foreign_currency(h):
    resp = await h.admin("POST", "/admin/products", json=new_product(currency="USD"))
    assert resp.status_code == 400


async def test_admin_patch_rejects_unknown_or_non_editable_fields(h):
    for body in ({"currency": "USD"}, {"sku": "OTHER-01"}, {"status": "discontinued"}, {"name": None},
                 {"stock": -1}):
        resp = await h.admin("PATCH", "/admin/products/STOVE-01", json=body)
        assert resp.status_code == 400, body


async def test_admin_lifecycle_endpoints(h):
    resp = await h.admin("POST", "/admin/products/JKT-SHELL-01/deprecate",
                         json={"replaced_by": "JKT-SHELL-02", "reason": "v2 is out"})
    assert resp.status_code == 200 and resp.json()["status"] == "deprecated"
    assert resp.json()["sunset_at"] == "2027-02-14T10:00:00.000Z"
    resp = await h.admin("POST", "/admin/products/JKT-SHELL-02/deprecate", json={"replaced_by": "JKT-SHELL-01"})
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"  # cycle (console-ux §12.7)
    resp = await h.admin("POST", "/admin/products/JKT-SHELL-01/reactivate")
    assert resp.status_code == 200 and resp.json()["status"] == "active"
    resp = await h.admin("POST", "/admin/products/JKT-SHELL-01/discontinue", json={"replaced_by": None, "note": "gone"})
    assert resp.json()["status"] == "discontinued" and resp.json()["lifecycle_note"] == "gone"
    resp = await h.admin("POST", "/admin/products/JKT-SHELL-01/reactivate")
    assert resp.status_code == 409
    resp = await h.admin("POST", "/admin/products/JKT-SHELL-02/deprecate",
                         json={"sunset_at": "2027-03-01T00:00:00+02:00"})
    assert resp.status_code == 400  # timestamps must be UTC with Z
    resp = await h.admin("POST", "/admin/products/JKT-SHELL-02/deprecate", json={"sunset_at": "2027-03-01T00:00:00Z"})
    assert resp.json()["sunset_at"] == "2027-03-01T00:00:00.000Z"


async def test_admin_stock_set_and_delta_bump_no_versions(h):
    v0 = h.catalog.version()
    resp = await h.admin("POST", "/admin/products/STOVE-01/stock", json={"set": 5})
    assert resp.json()["stock"] == 5
    resp = await h.admin("POST", "/admin/products/STOVE-01/stock", json={"delta": -2})
    assert resp.json()["stock"] == 3 and resp.json()["version"] == 1
    for body in ({"delta": -10}, {"set": 1, "delta": 1}, {}, {"set": -1}):
        assert (await h.admin("POST", "/admin/products/STOVE-01/stock", json=body)).status_code == 400, body
    assert h.catalog.version() == v0


async def test_admin_list_products_filters_and_pages(h):
    h.catalog.discontinue("JKT-DOWN-01")
    page = (await h.admin("GET", "/admin/products", params={"page_size": 5})).json()
    assert page["total"] == 14 and len(page["items"]) == 5 and page["items"][0]["sku"] == "BOOT-HIKE-01"
    page3 = (await h.admin("GET", "/admin/products", params={"page_size": 5, "page": 3})).json()
    assert len(page3["items"]) == 4
    gone = (await h.admin("GET", "/admin/products", params={"status": "discontinued"})).json()
    assert [p["sku"] for p in gone["items"]] == ["JKT-DOWN-01"]
    camping = (await h.admin("GET", "/admin/products", params={"category": "camping"})).json()
    assert camping["total"] == 3
    found = (await h.admin("GET", "/admin/products", params={"q": "down jacket"})).json()
    assert found["items"][0]["sku"] == "JKT-DOWN-01"  # admin search includes tombstones
    assert (await h.admin("GET", "/admin/products", params={"page_size": 201})).status_code == 400


# ----------------------------------------------------------------- import


async def test_admin_import_upserts_and_reports_a_summary(h):
    v0 = h.catalog.version()
    items = [
        new_product("IMPORT-01"),                                    # created
        {**product("STOVE-01", "Ember Camp Stove", "camping", "52.00", 20, tags=["stove", "cooking"]).model_dump()},
        product("LAMP-01", "Nordlys Headlamp", "accessories", "39.00", 15,
                attributes={"lumens": "400 lumen"}).model_dump(),     # unchanged
        {"sku": "BROKEN", "name": "x"},                              # invalid
        new_product("JKT-DOWN-01"),                                  # discontinued → error
    ]
    h.catalog.discontinue("JKT-DOWN-01")
    v1 = h.catalog.version()
    resp = await h.admin("POST", "/admin/import", json={"products": items})
    assert resp.status_code == 200
    out = resp.json()
    assert (out["created"], out["updated"], out["unchanged"]) == (1, 1, 1)
    assert out["skus"] == {"created": ["IMPORT-01"], "updated": ["STOVE-01"], "unchanged": ["LAMP-01"]}
    assert [(e["index"], e["code"]) for e in out["errors"]] == [(3, "invalid_request"), (4, "conflict")]
    assert out["catalog_version"] == v1 + 2 == v0 + 3
    assert h.catalog.get_product("STOVE-01").price == "52.00"


async def test_admin_import_applies_stock_only_when_given(h):
    without_stock = {k: v for k, v in product("STOVE-01", "Ember Camp Stove", "camping", "49.00",
                                              tags=["stove", "cooking"]).model_dump().items() if k != "stock"}
    out = (await h.admin("POST", "/admin/import", json=[without_stock])).json()
    assert out["unchanged"] == 1 and out["stock_updated"] == 0 and h.catalog.get_product("STOVE-01").stock == 20
    out = (await h.admin("POST", "/admin/import", json=[{**without_stock, "stock": 3}])).json()
    assert out["unchanged"] == 1 and out["stock_updated"] == 1 and h.catalog.get_product("STOVE-01").stock == 3


async def test_admin_import_rejects_a_non_list_body(h):
    assert (await h.admin("POST", "/admin/import", json={"nope": 1})).status_code == 400
    assert (await h.admin("POST", "/admin/import", content=b"not json")).status_code == 400


# ----------------------------------------------------------------- feed, plans, maintenance


async def test_admin_changes_feed(h):
    v0 = h.catalog.version()
    h.catalog.update_product("STOVE-01", {"price": "45.00"})
    feed = (await h.admin("GET", "/admin/changes", params={"since": v0})).json()
    assert [e["type"] for e in feed["events"]] == ["product.price_changed"]
    assert feed["current_version"] == v0 + 1 and feed["oldest_retained_version"] == 1
    assert (await h.admin("GET", "/admin/changes", params={"since": v0 + 5})).status_code == 400


async def test_admin_plans_apply_a_refresh_plan_in_order_and_are_idempotent(h):
    plan = RefreshPlan(
        name="winter-refresh", vendor_id=h.config.vendor_id,
        additions=[product("JKT-SHELL-03", "Fjell Waterproof Shell Jacket III", "jackets", "199.00", 10)],
        price_changes=[PriceChange(sku="STOVE-01", price="44.00"), PriceChange(sku="NOPE-0001", price="1.00")],
        deprecations=[LifecycleOp(sku="JKT-SHELL-02", replaced_by="JKT-SHELL-03", reason="v3"),
                      LifecycleOp(sku="BOOT-TRAIL-01", replaced_by="BOOT-HIKE-01",
                                  sunset_at="2027-02-01T00:00:00Z")],
        discontinuations=[LifecycleOp(sku="JKT-SHELL-01", replaced_by="JKT-SHELL-02", reason="old")],
    )
    v0 = h.catalog.version()
    out = (await h.admin("POST", "/admin/plans", json=plan.model_dump(mode="json"))).json()
    assert out["added"] == ["JKT-SHELL-03"] and out["price_changed"] == ["STOVE-01"]
    assert out["deprecated"] == ["JKT-SHELL-02", "BOOT-TRAIL-01"] and out["discontinued"] == ["JKT-SHELL-01"]
    assert [(e["step"], e["sku"], e["code"]) for e in out["errors"]] == [("price_changes", "NOPE-0001", "not_found")]
    assert out["catalog_version_before"] == v0 and out["catalog_version"] == v0 + 5
    assert h.catalog.get_product("BOOT-TRAIL-01").sunset_at == "2027-02-01T00:00:00.000Z"
    # JKT-SHELL-01 → SHELL-02 (deprecated, purchasable) is the first purchasable successor
    assert h.catalog.successor("JKT-SHELL-01") == "JKT-SHELL-02"
    again = (await h.admin("POST", "/admin/plans", json=plan.model_dump(mode="json"))).json()
    assert again["counts"]["unchanged"] == 5 and h.catalog.version() == v0 + 5


async def test_admin_plan_for_another_vendor_is_rejected(h):
    plan = RefreshPlan(name="x", vendor_id="someone-else")
    resp = await h.admin("POST", "/admin/plans", json=plan.model_dump(mode="json"))
    assert resp.status_code == 400
    assert (await h.admin("POST", "/admin/plans", json={"name": "x"})).status_code == 400


async def test_admin_maintenance_sunset(h):
    h.catalog.deprecate("STOVE-01", sunset_at="2027-01-16T00:00:00Z")
    h.clock.advance(days=1)
    out = (await h.admin("POST", "/admin/maintenance/sunset")).json()
    assert out["discontinued"] == ["STOVE-01"]
    assert h.catalog.get_product("STOVE-01").status == "discontinued"


# ----------------------------------------------------------------- orders & stats


async def test_admin_orders_list_filter_and_detail(h):
    first = await h.buy({"STOVE-01": 1})
    h.clock.advance(60)
    second = await h.buy({"LAMP-01": 1}, method="bank_transfer")
    listing = (await h.admin("GET", "/admin/orders")).json()
    assert listing["total"] == 2 and [o["order_id"] for o in listing["items"]] == [second["order_id"],
                                                                                   first["order_id"]]
    pending = (await h.admin("GET", "/admin/orders", params={"status": "pending_payment"})).json()
    assert [o["order_id"] for o in pending["items"]] == [second["order_id"]]
    detail = (await h.admin("GET", f"/admin/orders/{first['order_id']}")).json()
    assert detail["status"] == "confirmed" and detail["callbacks"] == [] and "order_token" not in detail
    assert (await h.admin("GET", "/admin/orders/ord_missing")).status_code == 404


async def test_admin_stats(h):
    await h.buy({"STOVE-01": 2})  # 98.00 + 6.90 shipping = 104.90
    await h.buy({"LAMP-01": 1}, method="bank_transfer")
    h.service.reserve(h.quote({"TENT-3P-01": 1})["quote_id"], "buyer-1")
    h.catalog.deprecate("BOOT-TRAIL-01")
    h.catalog.discontinue("JKT-DOWN-01")
    stats = (await h.admin("GET", "/admin/stats")).json()
    assert stats["vendor_id"] == h.config.vendor_id
    assert stats["catalog"] == h.catalog.stats().model_dump(mode="json")  # a CatalogStats
    assert stats["catalog"]["product_count"] == 14
    assert (stats["catalog"]["active_count"], stats["catalog"]["deprecated_count"],
            stats["catalog"]["discontinued_count"]) == (12, 1, 1)
    assert stats["catalog"]["version"] == h.catalog.version() and stats["catalog"]["digest"] == h.catalog.digest()
    assert stats["orders"] == {"count": 2, "by_status": {"confirmed": 1, "pending_payment": 1}}
    assert stats["revenue"] == {"total": "104.90", "currency": "EUR"}  # only paid orders count
    assert stats["policies"] == h.config.policies.model_dump(mode="json")
    assert stats["inventory"]["units_held"] == 1 and stats["inventory"]["active_reservations"] == 1
    assert stats["inventory"]["out_of_stock"] == 1  # JKT-RAIN-01
    assert stats["feed"]["oldest_retained_version"] == 1
    assert stats["access"]["active_tokens"] == 0
