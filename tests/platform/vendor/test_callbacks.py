"""Merchant order status changes and signed order callbacks to the buyer's callback_url."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ashre.protocol.crypto import verify_or_raise
from ashre.protocol.models import OrderCallback

from .conftest import ADMIN

BUYER = "http://buyer.test"


def receiver_app(received: list[dict], status_code: int = 200) -> FastAPI:
    app = FastAPI()

    @app.post("/callbacks")
    async def callbacks(request: Request):
        received.append({"body": await request.json(), "headers": dict(request.headers)})
        return JSONResponse({"ok": status_code < 300}, status_code=status_code)

    return app


async def test_status_change_posts_a_signed_callback_that_verifies_with_the_manifest_key(h):
    received: list[dict] = []
    h.transport.mount(BUYER, receiver_app(received))
    order = await h.buy({"STOVE-01": 1}, callback_url=f"{BUYER}/callbacks")
    h.clock.advance(hours=1)
    resp = await h.admin("POST", f"/admin/orders/{order['order_id']}/status",
                         json={"status": "shipped", "tracking_number": "JJFI123", "note": "posti"})
    assert resp.status_code == 200
    out = resp.json()
    assert out["order"]["status"] == "shipped" and out["order"]["tracking_number"] == "JJFI123"
    assert out["callback"]["delivered"] is True and out["callback"]["http_status"] == 200
    (delivery,) = received
    body = delivery["body"]
    OrderCallback.model_validate(body)
    assert body["event"] == "order.status_changed" and body["order_id"] == order["order_id"]
    assert body["status"] == "shipped" and body["tracking_number"] == "JJFI123"
    assert body["at"] == "2027-01-15T11:00:00.000Z" and body["vendor_id"] == h.config.vendor_id
    manifest = (await h.http.get(f"{h.config.base_url}/.well-known/ashre.json")).json()
    assert verify_or_raise(body, manifest["public_key"], expected_owner=h.config.vendor_id)
    assert delivery["headers"]["x-ashre-vendor"] == h.config.vendor_id
    view = (await h.admin("GET", f"/admin/orders/{order['order_id']}")).json()
    assert view["callbacks"][0]["delivered"] is True and view["callbacks"][0]["status"] == "shipped"


async def test_unreachable_callback_is_recorded_and_never_raises(h):
    order = await h.buy({"STOVE-01": 1}, callback_url="http://nobody-home.test/cb")
    resp = await h.admin("POST", f"/admin/orders/{order['order_id']}/status", json={"status": "packed"})
    assert resp.status_code == 200 and resp.json()["order"]["status"] == "packed"
    callback = resp.json()["callback"]
    assert callback["delivered"] is False and callback["http_status"] is None and "ConnectError" in callback["error"]
    assert h.service.admin_order(order["order_id"])["callbacks"][0]["delivered"] is False


async def test_non_2xx_callback_response_is_recorded_as_not_delivered(h):
    h.transport.mount(BUYER, receiver_app([], status_code=500))
    order = await h.buy({"STOVE-01": 1}, callback_url=f"{BUYER}/callbacks")
    resp = await h.admin("POST", f"/admin/orders/{order['order_id']}/status", json={"status": "packed"})
    assert resp.json()["callback"] | {"callback": None, "at": None, "event_id": None} == {
        "attempted": True, "delivered": False, "http_status": 500, "sequence": 2, "error": "HTTP 500",
        "event_id": None, "url": f"{BUYER}/callbacks", "status": "packed", "at": None, "callback": None,
    }


async def test_order_without_callback_url_changes_status_without_delivery(h):
    order = await h.buy({"STOVE-01": 1})
    resp = await h.admin("POST", f"/admin/orders/{order['order_id']}/status", json={"status": "delivered"})
    assert resp.json()["order"]["status"] == "delivered"
    assert resp.json()["callback"] == {"attempted": False, "delivered": False, "http_status": None, "sequence": None,
                                       "error": None}


async def test_invalid_order_transitions_are_conflicts(h):
    order = await h.buy({"STOVE-01": 1})
    oid = order["order_id"]
    assert (await h.admin("POST", f"/admin/orders/{oid}/status", json={"status": "shipped"})).status_code == 200
    for target in ("packed", "confirmed", "cancelled", "shipped"):
        resp = await h.admin("POST", f"/admin/orders/{oid}/status", json={"status": target})
        assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"
    pending = await h.buy({"LAMP-01": 1}, method="bank_transfer")
    resp = await h.admin("POST", f"/admin/orders/{pending['order_id']}/status", json={"status": "shipped"})
    assert resp.status_code == 409
    resp = await h.admin("POST", "/admin/orders/ord_missing/status", json={"status": "shipped"}, headers=ADMIN)
    assert resp.status_code == 404


async def test_cancelling_an_order_restores_stock_and_notifies_the_buyer(h):
    received: list[dict] = []
    h.transport.mount(BUYER, receiver_app(received))
    order = await h.buy({"STOVE-01": 3}, callback_url=f"{BUYER}/callbacks")
    assert h.catalog.get_product("STOVE-01").stock == 17
    resp = await h.admin("POST", f"/admin/orders/{order['order_id']}/status",
                         json={"status": "cancelled", "note": "out of gas canisters"})
    assert resp.json()["order"]["status"] == "cancelled"
    assert h.catalog.get_product("STOVE-01").stock == 20
    assert received[0]["body"]["status"] == "cancelled"
    history = resp.json()["order"]["status_history"]
    assert [s["status"] for s in history] == ["confirmed", "cancelled"] and history[-1]["note"] == "out of gas canisters"
