"""The console with the **real** ``BuyerAgent`` (M5) over the real in-process network: every Shop step
is genuine agent-to-agent traffic (registry discovery, HTTP 402, PSP payments, signed quotes,
reserve → pay → checkout, signed receipts and callbacks), driven only through the console API."""

from __future__ import annotations

import re

import pytest

from ashre.buyer.agent import BuyerAgent
from ashre.stack import PSP_ADMIN_KEY, VENDOR_ADMIN_KEY

from .conftest import CONSOLE, Api, make_console, parse_sse

OLD, NEW = "VLT-PB-20000-PD45", "VLT-PB-20000-PD45-G2"
JACKET = {"intent": "waterproof jacket under 200 EUR, size M", "ships_to": "FI", "query_budget": "0.50"}
POWER_BANK = {"intent": "USB-C power bank 20000mAh", "ships_to": "FI", "query_budget": "0.50"}
ACCESS_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_\-])at_[A-Za-z0-9_\-]{40,}")


@pytest.fixture
async def real(stack):
    app = make_console(stack)  # no buyer_agent: the console builds the real BuyerAgent
    yield app
    await app.state.host.aclose()
    app.state.order_book.close()


@pytest.fixture
def agent(real) -> BuyerAgent:
    assert isinstance(real.state.host.agent, BuyerAgent)
    return real.state.host.agent


@pytest.fixture
def capi(stack, real) -> Api:
    return Api(stack.http)


def assert_no_secrets(text: str, stack, app) -> None:
    """Secrets rule (console-ux §12.1, ASHRE-SEC-004) over one serialized response."""
    assert VENDOR_ADMIN_KEY not in text and PSP_ADMIN_KEY not in text
    for secret in stack.psp_secrets.values():
        assert secret not in text
    assert not ACCESS_TOKEN_RE.search(text), ACCESS_TOKEN_RE.search(text).group(0)
    assert "Bearer at_" not in text
    for record in app.state.order_book.list():
        token = app.state.order_book.order_token(record.order_id)
        assert token and token not in text


async def shop(capi, agent, body):
    resp = await capi.post("/api/sessions", json=body)
    assert resp.status_code == 201, resp.text
    sid = resp.json()["session_id"]
    await agent.wait(sid, timeout=30)
    return sid, (await capi.get(f"/api/sessions/{sid}")).json()


async def buy(capi, agent, body, pick=lambda offers: offers[0]):
    sid, s = await shop(capi, agent, body)
    assert s["state"] == "awaiting_approval", s["error"]
    offer = pick(s["offers"])
    resp = await capi.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": offer["offer_id"]})
    assert resp.status_code == 200, resp.text
    await agent.wait(sid, timeout=30)
    s = (await capi.get(f"/api/sessions/{sid}")).json()
    assert s["state"] == "completed", s["error"]
    return sid, s


async def test_s1_jacket_purchase_through_the_console_api_and_sse(stack, real, agent, capi):
    sid, s = await shop(capi, agent, JACKET)
    assert s["state"] == "awaiting_approval", s["error"]
    assert any(v["vendor_id"] == "kestrel-outdoor" for v in s["vendors"])
    offer = s["offers"][0]
    assert offer["offer_id"] == offer["quote"]["quote_id"]
    assert offer["vendor_id"] == "kestrel-outdoor" and offer["vendor_verified"] is True
    assert offer["signature"]["verified"] is True and offer["signature"]["kid"].startswith("kestrel-outdoor#")
    assert float(offer["lines"][0]["unit_price"]) <= 200 and offer["expires_at"] and offer["recommended"]
    assert float(s["spent"]["access"]) > 0 and s["query_budget"]["limit"] == "0.50"

    resp = await capi.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": offer["offer_id"]})
    assert resp.status_code == 200 and resp.json()["state"] in ("purchasing", "completed")
    await agent.wait(sid, timeout=30)
    s = (await capi.get(f"/api/sessions/{sid}")).json()
    assert s["state"] == "completed" and s["order_id"].startswith("ord_")
    assert s["decision"]["approve"] is True and s["decision"]["offer_id"] == offer["offer_id"]

    order = (await capi.get(f"/api/orders/{s['order_id']}")).json()
    assert order["vendor_name"] == "Kestrel Outdoor Co." and order["receipt_verified"] is True
    assert order["status"] == "confirmed" and order["order"]["total"] == offer["total"]

    sse = await capi.get(f"/api/sessions/{sid}/events")
    frames = parse_sse(sse.text)
    seqs = [int(f["id"]) for f in frames]
    assert seqs == list(range(1, len(seqs) + 1))
    types = [f["event"] for f in frames]
    assert types[0] == "session.started" and types[-1] == "session.completed"
    for expected in ("registry.discovered", "vendor.connected", "vendor.payment_required", "payment.access_paid",
                     "vendor.access_granted", "vendor.search_results", "quote.received", "quote.verified",
                     "approval.required", "approval.granted", "reservation.held", "payment.order_paid",
                     "order.placed", "receipt.verified"):
        assert expected in types, expected
    assert 402 in [f["data"]["wire"]["http_status"] for f in frames if f["event"] == "wire"]
    assert all("state" in f["data"]["data"] for f in frames if f["event"] != "wire")

    # secrets: nothing in the stream, the session, the orders or the registry view
    full_ref = order["order"]["payment_reference"]
    assert full_ref.startswith("pi_") and full_ref not in sse.text  # SSE masks payment references
    for text in (sse.text, (await capi.get(f"/api/sessions/{sid}")).text, (await capi.get("/api/orders")).text,
                 (await capi.get(f"/api/orders/{s['order_id']}")).text, (await capi.get("/api/registry/vendors")).text,
                 (await capi.get("/api/merchants/kestrel-outdoor/orders")).text, (await capi.get("/api/config")).text):
        assert_no_secrets(text, stack, real)


async def test_two_vendors_compared_and_the_shopper_picks_one(capi, agent):
    sid, s = await shop(capi, agent, POWER_BANK)
    vendors = {o["vendor_id"] for o in s["offers"]}
    assert vendors == {"kestrel-outdoor", "voltline-components"}
    assert [o["rank"] for o in s["offers"]] == sorted(o["rank"] for o in s["offers"])
    assert s["spent"]["access"] == "0.07"  # 0.05 Kestrel + 0.02 Voltline


async def test_decline_ends_cancelled_and_the_stream_closes(capi, agent):
    sid, s = await shop(capi, agent, POWER_BANK)
    resp = await capi.post(f"/api/sessions/{sid}/decision", json={"approve": False, "offer_id": None})
    assert resp.status_code == 200 and resp.json()["state"] == "cancelled"
    frames = parse_sse((await capi.get(f"/api/sessions/{sid}/events")).text)
    assert [f["event"] for f in frames][-2:] == ["approval.declined", "session.cancelled"]
    assert (await capi.post(f"/api/sessions/{sid}/decision", json={"approve": False})).status_code == 409


async def test_expired_offer_is_quote_expired_then_a_fresh_offer_can_be_approved(capi, agent, clock):
    sid, s = await shop(capi, agent, JACKET)
    old = s["offers"][0]["offer_id"]
    clock.advance(seconds=3600)
    resp = await capi.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": old})
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "quote_expired"
    await agent.wait(sid, timeout=30)
    s = (await capi.get(f"/api/sessions/{sid}")).json()
    assert s["state"] == "awaiting_approval" and old not in {o["offer_id"] for o in s["offers"]}
    resp = await capi.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": s["offers"][0]["offer_id"]})
    assert resp.status_code == 200
    await agent.wait(sid, timeout=30)
    assert (await capi.get(f"/api/sessions/{sid}")).json()["state"] == "completed"


async def test_decision_errors_from_the_agent_map_to_the_envelope(capi, agent):
    sid, s = await shop(capi, agent, JACKET)
    resp = await capi.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": "qt_nope"})
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "invalid_request"
    await capi.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": s["offers"][0]["offer_id"]})
    await agent.wait(sid, timeout=30)
    resp = await capi.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": s["offers"][0]["offer_id"]})
    assert resp.status_code == 409 and resp.json()["error"]["details"]["state"] == "completed"


async def test_vendor_callbacks_reach_the_agent_and_bad_ones_are_rejected(stack, real, capi, agent):
    _, s = await buy(capi, agent, JACKET)
    oid = s["order_id"]
    resp = await capi.post(f"/api/merchants/kestrel-outdoor/orders/{oid}/status", json={"status": "packed"})
    assert resp.status_code == 200 and resp.json()["callback"]["delivered"] is True
    order = (await capi.get(f"/api/orders/{oid}")).json()
    assert order["status"] == "packed" and order["history"][-1]["source"] == "callback"

    callback = resp.json()["callback"]["callback"]  # the signed callback the vendor sent
    replay = await capi.post("/api/callbacks/orders", json=callback)
    assert replay.status_code == 200 and replay.json()["applied"] is False
    tampered = dict(callback, status="delivered", sequence=callback["sequence"] + 1)
    assert (await capi.post("/api/callbacks/orders", json=tampered)).status_code == 401
    unknown = stack.vendors["kestrel-outdoor"].service.keypair.sign(dict(callback, order_id="ord_unknown", sequence=9))
    assert (await capi.post("/api/callbacks/orders", json=unknown)).status_code == 404
    assert (await capi.get(f"/api/orders/{oid}")).json()["status"] == "packed"

    # ship through the proxy, then a status poll agrees
    resp = await capi.post(f"/api/merchants/kestrel-outdoor/orders/{oid}/status",
                           json={"status": "shipped", "tracking_number": "JJFI6012345678"})
    assert resp.json()["callback"]["delivered"] is True
    refreshed = await capi.post(f"/api/orders/{oid}/refresh")
    assert refreshed.status_code == 200
    body = refreshed.json()
    assert body["status"] == "shipped" and body["tracking_number"] == "JJFI6012345678"
    assert body["history"][-1]["source"] == "poll"
    assert_no_secrets(refreshed.text, stack, real)


async def test_reorder_of_a_deprecated_sku_proposes_the_successor(stack, capi, agent):
    _, s = await buy(capi, agent, POWER_BANK,
                     pick=lambda offers: next(o for o in offers if o["lines"][0]["sku"] == OLD))
    oid = s["order_id"]
    # the merchant runs the seasonal refresh from the console (deprecates OLD in favour of NEW)
    resp = await capi.post("/api/merchants/voltline-components/scenarios/seasonal-refresh", json={"dry_run": False})
    assert resp.status_code == 200, resp.text
    product = (await capi.get(f"/api/merchants/voltline-components/products/{OLD}")).json()
    assert product["status"] == "deprecated" and product["replaced_by"] == NEW

    resp = await capi.post(f"/api/orders/{oid}/reorder", json={"query_budget": "0.10"})
    assert resp.status_code == 201, resp.text
    plan = resp.json()
    session = plan["session"]
    assert session["mode"] == "reorder" and session["reorder_of"] == oid and session["state"] == "awaiting_approval"
    (sub,) = plan["substitutions"]
    assert sub["kind"] == "successor" and sub["sku"] == OLD and sub["replacement"]["sku"] == NEW
    assert sub["notice"] and "Gen 2" in sub["notice"] and plan["needs_choice"] is False
    assert session["offers"][0]["lines"][0]["sku"] == NEW
    assert session["offers"][0]["substitutions"][0]["kind"] == "successor"

    again = await capi.post(f"/api/sessions/{session['session_id']}/reorder-choices", json={"choices": {}})
    assert again.status_code == 200 and again.json()["substitutions"][0]["replacement"]["sku"] == NEW

    resp = await capi.post(f"/api/sessions/{session['session_id']}/decision",
                           json={"approve": True, "offer_id": session["offers"][0]["offer_id"]})
    assert resp.status_code == 200
    await agent.wait(session["session_id"], timeout=30)
    done = (await capi.get(f"/api/sessions/{session['session_id']}")).json()
    assert done["state"] == "completed"
    assert (await capi.get(f"/api/orders/{done['order_id']}")).json()["order"]["lines"][0]["sku"] == NEW


async def test_console_builds_the_real_agent_with_its_order_book_and_callback_url(real, agent):
    assert agent.order_book is real.state.order_book
    assert agent.callback_url == f"{CONSOLE}/api/callbacks/orders"
    assert agent.payer_id == "buyer-console"


async def test_r2_03_resume_checkout_endpoint_is_wired_and_refuses_when_nothing_is_pending(capi, agent):
    sid, s = await buy(capi, agent, POWER_BANK)
    resp = await capi.post(f"/api/sessions/{sid}/resume-checkout", json={})
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"
    assert (await capi.post("/api/sessions/ses_000000000000000000000000/resume-checkout", json={})).status_code == 404
