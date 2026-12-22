"""Console API §12.4, §12.5, §12.8: orders, refresh (real ``order_status``), reorder, and the signed
vendor callback receiver — with genuine orders placed at the real in-process vendors."""

from __future__ import annotations

from ashre.protocol.crypto import KeyPair
from ashre.protocol.ids import new_id

from .conftest import CALLBACK_URL, place_order

KESTREL_SKU = "KST-PB-RV20K-BLK"


async def test_orders_list_and_detail_hide_the_order_token(stack, api, console):
    placed, _ = await place_order(stack, console, "kestrel-outdoor", KESTREL_SKU)
    token = placed.order_token
    assert token
    resp = await api.get("/api/orders")
    assert resp.status_code == 200 and token not in resp.text
    body = resp.json()
    assert body["count"] == 1
    order = body["orders"][0]
    assert order["vendor_name"] == "Kestrel Outdoor Co." and order["status"] == "confirmed"
    assert "order_token" not in order["order"] and order["order_token_hint"] and "…" in order["order_token_hint"]
    assert order["receipt_verified"] is True and order["receipt_kid"].startswith("kestrel-outdoor#")
    assert order["order"]["payment_reference"].startswith("pi_")  # order records keep the full reference
    assert order["history"][0]["source"] == "checkout"
    detail = await api.get(f"/api/orders/{placed.order.order_id}")
    assert detail.status_code == 200 and token not in detail.text
    assert detail.json()["order"]["order_id"] == placed.order.order_id


async def test_orders_filters_and_404(stack, api, console):
    await place_order(stack, console, "kestrel-outdoor", KESTREL_SKU)
    await place_order(stack, console, "voltline-components", "VLT-PB-20000-PD45")
    assert (await api.get("/api/orders", params={"vendor_id": "voltline-components"})).json()["count"] == 1
    assert (await api.get("/api/orders", params={"status": "confirmed"})).json()["count"] == 2
    assert (await api.get("/api/orders", params={"status": "active"})).json()["count"] == 2
    assert (await api.get("/api/orders", params={"status": "delivered"})).json()["count"] == 0
    assert (await api.get("/api/orders/ord_nope")).status_code == 404


async def test_callback_from_the_vendor_is_verified_and_applied(stack, api, console):
    placed, _ = await place_order(stack, console, "kestrel-outdoor", KESTREL_SKU)
    oid = placed.order.order_id
    # the merchant ships through the console's merchant proxy; the vendor posts a signed callback
    resp = await api.post(f"/api/merchants/kestrel-outdoor/orders/{oid}/status",
                          json={"status": "shipped", "tracking_number": "JJFI6012345678"})
    assert resp.status_code == 200, resp.text
    delivery = resp.json()["callback"]
    assert delivery["delivered"] is True and delivery["http_status"] == 200 and delivery["url"] == CALLBACK_URL
    order = (await api.get(f"/api/orders/{oid}")).json()
    assert order["status"] == "shipped" and order["tracking_number"] == "JJFI6012345678"
    entry = order["history"][-1]
    assert entry["source"] == "callback" and entry["verified"] is True and entry["applied"] is True


async def test_callback_receiver_answers_per_contract(stack, api, console):
    placed, _ = await place_order(stack, console, "kestrel-outdoor", KESTREL_SKU)
    oid = placed.order.order_id
    key = KeyPair.deterministic("kestrel-outdoor")  # the vendor's dev signing key (registry-verified)
    callback = key.sign({"object": "order_callback", "event": "order.status_changed", "event_id": new_id("evt"),
                         "sequence": 2, "order_id": oid, "vendor_id": "kestrel-outdoor", "status": "packed",
                         "at": "2027-01-15T11:00:00.000Z", "tracking_number": None})
    resp = await api.post("/api/callbacks/orders", json=callback)
    assert resp.status_code == 200
    assert resp.json() == {"applied": True, "reason": "applied", "order_id": oid, "status": "packed", "sequence": 2}

    # replay → 200, not applied
    resp = await api.post("/api/callbacks/orders", json=callback)
    assert resp.status_code == 200 and resp.json()["applied"] is False
    assert "replayed or out of order" in resp.json()["reason"]

    # tampered → 401, not applied, kept in history
    tampered = dict(callback, sequence=3, status="delivered")
    resp = await api.post("/api/callbacks/orders", json=tampered)
    assert resp.status_code == 401
    assert resp.json()["error"] == {"code": "unauthorized", "message": "callback signature does not verify",
                                    "details": resp.json()["error"]["details"]}
    order = (await api.get(f"/api/orders/{oid}")).json()
    assert order["status"] == "packed"
    assert order["history"][-1]["applied"] is False and order["history"][-1]["verified"] is False

    # signed by another vendor's key → 401
    forged = KeyPair.deterministic("voltline-components").sign(dict(callback, sequence=4))
    assert (await api.post("/api/callbacks/orders", json=forged)).status_code == 401

    # missing signature → 401
    unsigned = {k: v for k, v in callback.items() if k != "signature"} | {"sequence": 5}
    assert (await api.post("/api/callbacks/orders", json=unsigned)).status_code == 401


async def test_callback_receiver_rejects_malformed_and_unknown_orders(api):
    resp = await api.post("/api/callbacks/orders", json={"hello": "world"})
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "invalid_request"
    resp = await api.request("POST", "/api/callbacks/orders", content=b"{", headers={"content-type": "application/json"})
    assert resp.status_code == 400
    key = KeyPair.deterministic("kestrel-outdoor")
    callback = key.sign({"object": "order_callback", "event": "order.status_changed", "event_id": new_id("evt"),
                         "sequence": 2, "order_id": "ord_unknown", "vendor_id": "kestrel-outdoor",
                         "status": "packed", "at": "2027-01-15T11:00:00.000Z"})
    resp = await api.post("/api/callbacks/orders", json=callback)
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"


async def test_refresh_calls_order_status_and_saves_a_poll(stack, api, console, agent):
    placed, _ = await place_order(stack, console, "kestrel-outdoor", KESTREL_SKU, callback_url=None)
    oid = placed.order.order_id
    resp = await api.post(f"/api/orders/{oid}/refresh")
    assert resp.status_code == 200 and resp.json()["changed"] is False and agent.refreshed == [oid]
    # merchant packs it (no callback URL) → only a poll can tell
    await stack.admin("kestrel-outdoor", "POST", f"/admin/orders/{oid}/status", json={"status": "packed"})
    resp = await api.post(f"/api/orders/{oid}/refresh")
    body = resp.json()
    assert resp.status_code == 200 and body["changed"] is True and body["status"] == "packed"
    assert body["history"][-1]["source"] == "poll"
    assert placed.order_token not in resp.text


async def test_refresh_errors(stack, api, console):
    assert (await api.post("/api/orders/ord_nope/refresh")).status_code == 404
    placed, _ = await place_order(stack, console, "kestrel-outdoor", KESTREL_SKU, callback_url=None)
    stack.transport.unmount("http://kestrel.test")
    resp = await api.post(f"/api/orders/{placed.order.order_id}/refresh")
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "unavailable"


async def test_reorder_returns_the_new_session_and_its_substitution_plan(stack, api, console, agent):
    placed, _ = await place_order(stack, console, "kestrel-outdoor", KESTREL_SKU)
    resp = await api.post(f"/api/orders/{placed.order.order_id}/reorder", json={"query_budget": "0.20"})
    assert resp.status_code == 201, resp.text
    body = resp.json()
    session = body["session"]
    assert session["mode"] == "reorder" and session["reorder_of"] == placed.order.order_id
    assert session["state"] == "awaiting_approval"
    assert resp.headers["location"] == f"/api/sessions/{session['session_id']}"
    (sub,) = body["substitutions"]
    assert sub["kind"] == "successor" and sub["sku"] == KESTREL_SKU
    assert sub["replacement"]["sku"] == KESTREL_SKU + "-G2" and sub["notice"]
    assert body["needs_choice"] is False
    assert session["offers"][0]["substitutions"][0]["kind"] == "successor"
    assert ("reorder", (placed.order.order_id, "0.20")) in agent.calls


async def test_reorder_errors(stack, api, console):
    assert (await api.post("/api/orders/ord_nope/reorder", json={})).status_code == 404
    placed, _ = await place_order(stack, console, "kestrel-outdoor", KESTREL_SKU)
    resp = await api.post(f"/api/orders/{placed.order.order_id}/reorder", json={"query_budget": "99"})
    assert resp.status_code == 400 and "query_budget" in resp.json()["error"]["details"]["fields"]
