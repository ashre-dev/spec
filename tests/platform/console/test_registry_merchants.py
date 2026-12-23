"""Console API §12.6 (registry proxy) and §12.7 (merchant admin proxy) against the real registry and
the real vendor admin APIs (Voltline's 606-SKU catalog)."""

from __future__ import annotations

import pytest

from ashre.console.merchants import allowed
from ashre.console.registry_view import freshness, key_fingerprint

from .conftest import CONSOLE, make_console, place_order

VOLT = "/api/merchants/voltline-components"


# ----------------------------------------------------------------------------- registry


async def test_registry_vendors_have_fingerprints_live_catalog_and_freshness(api):
    resp = await api.get("/api/registry/vendors")
    assert resp.status_code == 200
    body = resp.json()
    assert body["registry_url"] == "http://registry.test" and body["count"] == 2
    by_id = {v["record"]["vendor_id"]: v for v in body["vendors"]}
    volt = by_id["voltline-components"]
    assert volt["record"]["status"] == "verified" and volt["record"]["verified"] is True
    assert volt["live"]["reachable"] is True and volt["live"]["catalog"]["product_count"] == 606
    assert volt["freshness"] == "in_sync"
    kid = volt["record"]["manifest"]["public_key"]["kid"]
    assert volt["key_fingerprint"] == " ".join(kid.split("#")[1][i:i + 4] for i in range(0, 16, 4))


async def test_registry_freshness_turns_stale_after_a_catalog_change_and_refresh_fixes_it(stack, api):
    await api.patch(f"{VOLT}/products/VLT-PB-20000-PD45", json={"price": "47.90"})
    volt = next(v for v in (await api.get("/api/registry/vendors")).json()["vendors"]
                if v["record"]["vendor_id"] == "voltline-components")
    assert volt["freshness"] == "stale"
    assert volt["live"]["catalog"]["version"] == volt["record"]["catalog"]["version"] + 1
    resp = await api.post("/api/registry/vendors/voltline-components/refresh")
    assert resp.status_code == 200 and resp.json()["record"]["vendor_id"] == "voltline-components"
    volt = next(v for v in (await api.get("/api/registry/vendors")).json()["vendors"]
                if v["record"]["vendor_id"] == "voltline-components")
    assert volt["freshness"] == "in_sync"


async def test_registry_live_read_unreachable_vendor_is_unknown(stack, api):
    stack.transport.unmount("http://kestrel.test")
    kestrel = next(v for v in (await api.get("/api/registry/vendors")).json()["vendors"]
                   if v["record"]["vendor_id"] == "kestrel-outdoor")
    assert kestrel["live"] is None and kestrel["freshness"] == "unknown"


async def test_registry_verify_passes_through_and_failures_are_422(stack, api):
    resp = await api.post("/api/registry/vendors/kestrel-outdoor/verify")
    assert resp.status_code == 200 and resp.json()["record"]["status"] == "verified"
    assert (await api.post("/api/registry/vendors/nobody/verify")).status_code == 404
    assert (await api.post("/api/registry/vendors/nobody/refresh")).status_code == 404
    # the vendor's origin now serves another manifest → identity mismatch → 422 verification_failed
    from fastapi import FastAPI

    impostor = FastAPI()

    @impostor.get("/.well-known/ashre.json")
    async def manifest():
        return {"vendor_id": "someone-else"}

    stack.transport.mount("http://kestrel.test", impostor)
    resp = await api.post("/api/registry/vendors/kestrel-outdoor/verify")
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "verification_failed" and err["details"]["verification_error"]


async def test_registry_unreachable_is_503(stack, api):
    stack.transport.unmount(stack.registry_url)
    for method, path in (("GET", "/api/registry/vendors"), ("POST", "/api/registry/vendors/x/verify"),
                         ("POST", "/api/registry/vendors/x/refresh")):
        resp = await api.request(method, path)
        assert resp.status_code == 503 and resp.json()["error"]["code"] == "unavailable"


def test_fingerprint_and_freshness_helpers():
    assert key_fingerprint("kestrel-outdoor#3fa9c2e17b04d5e6") == "3fa9 c2e1 7b04 d5e6"
    assert key_fingerprint(None) is None
    assert freshness({"digest": "a"}, {"digest": "a"}) == "in_sync"
    assert freshness({"digest": "a"}, {"digest": "b"}) == "stale"
    assert freshness(None, {"digest": "b"}) == "unknown"


# ----------------------------------------------------------------------------- merchants


async def test_merchants_list(stack, api):
    body = (await api.get("/api/merchants")).json()
    by_id = {m["vendor_id"]: m for m in body["merchants"]}
    assert by_id["voltline-components"] == {
        "vendor_id": "voltline-components", "name": "Voltline Components", "origin": "http://voltline.test",
        "available": True, "policies": by_id["voltline-components"]["policies"], "currency": "EUR"}
    assert by_id["kestrel-outdoor"]["policies"]["deprecation_notice_days"] >= 0
    stack.transport.unmount("http://kestrel.test")
    by_id = {m["vendor_id"]: m for m in (await api.get("/api/merchants")).json()["merchants"]}
    assert by_id["kestrel-outdoor"]["available"] is False


async def test_search_the_real_606_sku_catalog_with_paging(api):
    resp = await api.get(f"{VOLT}/products", params={"page": 1, "page_size": 50})
    assert resp.status_code == 200
    page = resp.json()
    assert page["total"] == 606 and len(page["items"]) == 50 and page["page_size"] == 50
    skus = [p["sku"] for p in page["items"]]
    assert skus == sorted(skus)
    page13 = (await api.get(f"{VOLT}/products", params={"page": 13, "page_size": 50})).json()
    assert len(page13["items"]) == 6
    hits = (await api.get(f"{VOLT}/products", params={"q": "10k ohm resistor"})).json()
    assert hits["total"] >= 1 and hits["items"][0]["attributes"].get("resistance_ohm") == 10000
    pbs = (await api.get(f"{VOLT}/products", params={"category": "power-banks", "status": "active"})).json()
    assert pbs["total"] >= 3 and all(p["category"] == "power-banks" for p in pbs["items"])


async def test_edit_price_and_stock_then_deprecate_with_successor_and_see_it_in_the_change_feed(api):
    stats = (await api.get(f"{VOLT}/stats")).json()
    v0 = stats["catalog"]["version"]
    resp = await api.patch(f"{VOLT}/products/VLT-PB-20000-PD45", json={"price": "47.90"})
    assert resp.status_code == 200 and resp.json()["price"] == "47.90" and resp.json()["version"] == 2
    resp = await api.post(f"{VOLT}/products/VLT-PB-20000-PD45/stock", json={"set": 40})
    assert resp.status_code == 200 and resp.json()["stock"] == 40
    resp = await api.post(f"{VOLT}/products/VLT-PB-20000-PD45/deprecate",
                          json={"replaced_by": "VLT-PB-20000-PD65", "sunset_at": "2027-02-14T23:59:59.000Z",
                                "reason": "Replaced by the 65 W model."})
    assert resp.status_code == 200, resp.text
    product = resp.json()
    assert product["status"] == "deprecated" and product["replaced_by"] == "VLT-PB-20000-PD65"
    feed = (await api.get(f"{VOLT}/changes", params={"since": v0, "limit": 50})).json()
    types = [(e["type"], e["sku"]) for e in feed["events"]]
    assert ("product.price_changed", "VLT-PB-20000-PD45") in types or any(t[1] == "VLT-PB-20000-PD45" for t in types)
    dep = next(e for e in feed["events"] if e["type"].endswith("deprecated"))
    assert dep["replaced_by"] == "VLT-PB-20000-PD65" and feed["current_version"] == v0 + 2
    # reactivate, then conflict on an invalid lifecycle move
    assert (await api.post(f"{VOLT}/products/VLT-PB-20000-PD45/reactivate", json={})).json()["status"] == "active"
    resp = await api.post(f"{VOLT}/products/VLT-PB-20000-PD45/discontinue", json={"reason": "gone"})
    assert resp.status_code == 200 and resp.json()["status"] == "discontinued"
    resp = await api.post(f"{VOLT}/products/VLT-PB-20000-PD45/reactivate", json={})
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"
    stats = (await api.get(f"{VOLT}/stats")).json()
    assert stats["catalog"]["discontinued_count"] >= 1 and stats["revenue"]["currency"] == "EUR"


async def test_vendor_errors_pass_through_unchanged(api):
    resp = await api.patch(f"{VOLT}/products/VLT-PB-20000-PD45", json={"price": "-1"})
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "invalid_request"
    resp = await api.patch(f"{VOLT}/products/NOPE-123", json={"price": "1.00"})
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"


async def test_merchant_orders_and_mark_shipped_with_callback_result(stack, api, console):
    placed, _ = await place_order(stack, console, "voltline-components", "VLT-PB-20000-PD45")
    orders = (await api.get(f"{VOLT}/orders")).json()
    assert orders["total"] == 1 and orders["items"][0]["order_id"] == placed.order.order_id
    assert placed.order_token not in str(orders)
    oid = placed.order.order_id
    resp = await api.post(f"{VOLT}/orders/{oid}/status", json={"status": "packed"})
    assert resp.status_code == 200 and resp.json()["callback"]["delivered"] is True
    resp = await api.post(f"{VOLT}/orders/{oid}/status", json={"status": "shipped", "tracking_number": "JJFI1"})
    body = resp.json()
    assert body["order"]["status"] == "shipped" and body["callback"]["callback"]["sequence"] == 3
    assert (await api.get(f"/api/orders/{oid}")).json()["status"] == "shipped"
    resp = await api.post(f"{VOLT}/orders/{oid}/status", json={"status": "confirmed"})
    assert resp.status_code == 409


async def test_seasonal_refresh_dry_run_then_apply(api):
    resp = await api.post(f"{VOLT}/scenarios/seasonal-refresh", json={"dry_run": True})
    assert resp.status_code == 200, resp.text
    dry = resp.json()
    assert dry["dry_run"] is True and dry["name"] == "2027-Q1 range refresh"
    counts = dry["counts"]
    assert counts["additions"] >= 30 and counts["price_changes"] >= 40 and counts["deprecations"] >= 20
    v0 = (await api.get(f"{VOLT}/stats")).json()["catalog"]["version"]
    assert (await api.get(f"{VOLT}/stats")).json()["catalog"]["version"] == v0  # dry run changed nothing
    resp = await api.post(f"{VOLT}/scenarios/seasonal-refresh", json={"dry_run": False})
    assert resp.status_code == 200, resp.text
    applied = resp.json()
    assert applied["dry_run"] is False
    assert applied["catalog"]["version"] > applied["catalog_before"]["version"] == v0
    total = (await api.get(f"{VOLT}/products", params={"page_size": 1})).json()["total"]
    assert total == 606 + counts["additions"]


async def test_proxy_allow_list_unknown_vendor_and_offline_vendor(stack, api):
    assert (await api.get("/api/merchants/nobody/stats")).status_code == 404
    assert (await api.get(f"{VOLT}/import")).status_code == 404
    assert (await api.post(f"{VOLT}/plans", json={})).status_code == 404
    assert (await api.post(f"{VOLT}/maintenance/sunset", json={})).status_code == 404
    assert (await api.request("DELETE", f"{VOLT}/products/VLT-PB-20000-PD45")).status_code == 404
    stack.transport.unmount("http://voltline.test")
    resp = await api.get(f"{VOLT}/stats")
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "unavailable"


async def test_wrong_admin_key_becomes_502_without_leaking_it(stack):
    from ashre.console import MerchantConfig

    app = make_console(stack, None)
    app.state.config.merchants["voltline-components"] = MerchantConfig(
        vendor_id="voltline-components", origin="http://voltline.test", admin_key="wrong-key-123456")
    resp = await stack.http.get(f"{CONSOLE}{VOLT}/stats")
    assert resp.status_code == 502
    assert resp.json()["error"] == {"code": "internal_error", "message": "Console admin key rejected by voltline-components",
                                    "details": {"vendor_id": "voltline-components"}}
    assert "wrong-key-123456" not in resp.text
    app.state.order_book.close()


@pytest.mark.parametrize("method,path,ok", [
    ("GET", "products", True), ("POST", "products", True), ("PATCH", "products/VLT-A", True),
    ("POST", "products/VLT-A/stock", True), ("POST", "products/VLT-A/deprecate", True),
    ("POST", "products/VLT-A/discontinue", True), ("POST", "products/VLT-A/reactivate", True),
    ("GET", "changes", True), ("GET", "orders", True), ("POST", "orders/ord_1/status", True),
    ("GET", "stats", True), ("POST", "scenarios/seasonal-refresh", True),
    ("DELETE", "products/VLT-A", False), ("POST", "import", False), ("POST", "plans", False),
    ("GET", "../healthz", False), ("POST", "products/VLT-A/stock/../../plans", False),
])
def test_allow_list(method, path, ok):
    assert allowed(method, path) is ok
