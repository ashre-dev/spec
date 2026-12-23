"""Console API §12.2–12.3: config, sessions, decisions — against the real in-process network with a
scripted buyer agent."""

from __future__ import annotations

import pytest

from ashre.console.views import session_view

from .conftest import make_console
from .fake_agent import FakeBuyerAgent

START = {"intent": "USB-C power bank 20000mAh", "ships_to": "FI", "query_budget": "0.50"}


async def start(api, agent, body=None):
    resp = await api.post("/api/sessions", json=body or START)
    assert resp.status_code == 201, resp.text
    sid = resp.json()["session_id"]
    return resp, sid


# ----------------------------------------------------------------------------- config


async def test_config_lists_defaults_limits_and_the_verified_vendors_countries(api):
    resp = await api.get("/api/config")
    assert resp.status_code == 200
    cfg = resp.json()
    assert cfg["protocol_version"] == "0.2.0" and cfg["console_version"] == "0.2.0"
    assert cfg["registry_url"] == "http://registry.test" and cfg["psp_url"] == "http://psp.test"
    assert cfg["defaults"] == {"ships_to": "FI", "query_budget": "0.50"}
    assert cfg["budget_limits"] == {"min": "0.01", "max": "5.00"}
    codes = [c["code"] for c in cfg["countries"]]
    # union of Kestrel (10) and Voltline (15) ships_to, sorted by name
    assert {"FI", "SE", "DE", "EE", "LV", "LT", "GB", "ES"} <= set(codes)
    names = [c["name"] for c in cfg["countries"]]
    assert names == sorted(names) and {"code": "FI", "name": "Finland"} in cfg["countries"]
    assert cfg["merchants_enabled"] is True and cfg["llm_enabled"] is False
    assert cfg["payer_hint"] != "buyer-console" and "…" in cfg["payer_hint"]


async def test_config_falls_back_to_voltline_countries_when_registry_is_down(stack, api):
    stack.transport.unmount(stack.registry_url)
    cfg = (await api.get("/api/config")).json()
    assert len(cfg["countries"]) == 15 and {"code": "GB", "name": "United Kingdom"} in cfg["countries"]


# ----------------------------------------------------------------------------- start


async def test_start_session_returns_201_with_location_and_session_shape(api, agent):
    resp, sid = await start(api, agent)
    assert resp.headers["location"] == f"/api/sessions/{sid}"
    body = resp.json()
    assert sid.startswith("ses_")
    assert body["intent"] == START["intent"] and body["ships_to"] == "FI" and body["mode"] == "shop"
    assert body["query_budget"] == {"limit": "0.50", "currency": "EUR"}
    assert body["spent"] == {"access": "0.00", "currency": "EUR"}
    assert body["events_url"] == f"/api/sessions/{sid}/events"
    assert body["last_seq"] >= 1 and body["state"] == "discovering"
    for key in ("created_at", "updated_at", "vendors", "offers", "decision", "order_id", "error", "reorder_of"):
        assert key in body
    (call,) = [c for c in agent.calls if c[0] == "start"]
    request = call[1]
    assert request.text == START["intent"] and request.ships_to == "FI"
    shipping = request.shipping if isinstance(request.shipping, dict) else request.shipping.model_dump()
    assert shipping["country"] == "FI"


async def test_session_runs_to_awaiting_approval_with_offers_vendors_and_spend(api, agent):
    _, sid = await start(api, agent)
    await agent.wait_state(sid, "awaiting_approval")
    s = (await api.get(f"/api/sessions/{sid}")).json()
    assert s["state"] == "awaiting_approval"
    assert s["spent"]["access"] == "0.07"
    assert [v["vendor_id"] for v in s["vendors"]] == ["kestrel-outdoor", "voltline-components"]
    assert all(v["status"] == "quoted" and v["verified"] for v in s["vendors"])
    assert s["vendors"][0]["access_paid"] == "0.05" and s["vendors"][0]["results"] == 3
    offers = s["offers"]
    assert len(offers) == 2 and [o["rank"] for o in offers] == [1, 2]
    best = offers[0]
    assert best["recommended"] is True and offers[1]["recommended"] is False
    assert best["vendor_id"] == "voltline-components" and best["total"] == "49.80"
    assert best["offer_id"] == best["quote"]["quote_id"]
    assert best["signature"]["verified"] is True and best["signature"]["kid"].startswith("voltline-components#")
    assert best["lines"][0]["sku"] == "VLT-PB-20000-PD45" and best["lines"][0]["unit_price"] == "44.90"
    assert best["shipping"] == "4.90" and best["subtotal"] == "44.90" and best["currency"] == "EUR"
    assert best["score"]["reasons"] and best["vendor_verified"] is True and best["expires_at"]


@pytest.mark.parametrize("body,field", [
    ({"ships_to": "FI", "query_budget": "0.50"}, "intent"),
    ({"intent": "  a ", "ships_to": "FI", "query_budget": "0.50"}, "intent"),
    ({"intent": "x" * 301, "ships_to": "FI", "query_budget": "0.50"}, "intent"),
    ({"intent": "jacket", "ships_to": "Finland", "query_budget": "0.50"}, "ships_to"),
    ({"intent": "jacket", "ships_to": "US", "query_budget": "0.50"}, "ships_to"),
    ({"intent": "jacket", "ships_to": "FI", "query_budget": "abc"}, "query_budget"),
    ({"intent": "jacket", "ships_to": "FI", "query_budget": "0.505"}, "query_budget"),
    ({"intent": "jacket", "ships_to": "FI", "query_budget": "9.00"}, "query_budget"),
    ({"intent": "jacket", "ships_to": "FI", "query_budget": "0.00"}, "query_budget"),
])
async def test_start_session_rejects_invalid_fields_with_details(api, agent, body, field):
    resp = await api.post("/api/sessions", json=body)
    assert resp.status_code == 400
    err = resp.json()["error"]
    assert err["code"] == "invalid_request" and field in err["details"]["fields"]
    assert not [c for c in agent.calls if c[0] == "start"]


async def test_start_session_rejects_non_json_bodies(api):
    resp = await api.request("POST", "/api/sessions", content=b"not json", headers={"content-type": "application/json"})
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "invalid_request"
    resp = await api.post("/api/sessions", json=["a list"])
    assert resp.status_code == 400


async def test_sessions_need_a_buyer_agent(stack):
    app = make_console(stack, None)
    app.state.host.agent = None  # as if ashre.buyer.agent were not installed
    resp = await stack.http.post("http://console.test/api/sessions", json=START)
    assert resp.status_code == 503 and resp.json()["error"]["code"] == "unavailable"
    app.state.order_book.close()


async def test_unknown_session_is_404(api):
    for path in ("/api/sessions/ses_nope", "/api/sessions/ses_nope/events"):
        resp = await api.get(path)
        assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"


async def test_list_sessions(api, agent):
    _, sid = await start(api, agent)
    body = (await api.get("/api/sessions")).json()
    assert body["count"] == 1 and body["sessions"][0]["session_id"] == sid


# ----------------------------------------------------------------------------- decisions


async def test_approve_moves_to_purchasing_then_completes_with_an_order(api, agent):
    _, sid = await start(api, agent)
    await agent.wait_state(sid, "awaiting_approval")
    offer = (await api.get(f"/api/sessions/{sid}")).json()["offers"][0]
    resp = await api.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": offer["offer_id"]})
    assert resp.status_code == 200
    assert resp.json()["state"] in ("purchasing", "completed")
    assert resp.json()["decision"]["approve"] is True
    await agent.wait(sid)
    s = (await api.get(f"/api/sessions/{sid}")).json()
    assert s["state"] == "completed" and s["order_id"].startswith("ord_")
    assert s["decision"] == {"approve": True, "offer_id": offer["offer_id"], "vendor_id": offer["vendor_id"],
                             "total": offer["total"], "currency": "EUR", "at": s["decision"]["at"]}
    order = (await api.get(f"/api/orders/{s['order_id']}")).json()
    assert order["session_id"] == sid and order["receipt_verified"] is True


async def test_decline_cancels_the_session(api, agent):
    _, sid = await start(api, agent)
    await agent.wait_state(sid, "awaiting_approval")
    resp = await api.post(f"/api/sessions/{sid}/decision", json={"approve": False, "offer_id": None})
    assert resp.status_code == 200 and resp.json()["state"] == "cancelled"
    assert resp.json()["decision"]["approve"] is False
    types = [e.type.value for e in agent.session(sid).bus.history]
    assert "approval.declined" in types


async def test_cancel_before_approval_uses_the_decision_endpoint(stack):
    agent = FakeBuyerAgent(clock=stack.clock, hold_after_start=True)
    app = make_console(stack, agent)
    resp = await stack.http.post("http://console.test/api/sessions", json=START)
    sid = resp.json()["session_id"]
    resp = await stack.http.post(f"http://console.test/api/sessions/{sid}/decision", json={"approve": False})
    assert resp.status_code == 200 and resp.json()["state"] == "cancelled"
    assert ("cancel", sid) in agent.calls
    app.state.order_book.close()


async def test_decision_validation_errors(api, agent):
    _, sid = await start(api, agent)
    await agent.wait_state(sid, "awaiting_approval")
    resp = await api.post(f"/api/sessions/{sid}/decision", json={"approve": "yes"})
    assert resp.status_code == 400 and "approve" in resp.json()["error"]["details"]["fields"]
    resp = await api.post(f"/api/sessions/{sid}/decision", json={"approve": True})
    assert resp.status_code == 400 and "offer_id" in resp.json()["error"]["details"]["fields"]
    resp = await api.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": "qt_unknown"})
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "invalid_request"
    resp = await api.post("/api/sessions/ses_nope/decision", json={"approve": True, "offer_id": "x"})
    assert resp.status_code == 404


async def test_approve_when_not_awaiting_approval_is_409_conflict_with_state(stack):
    agent = FakeBuyerAgent(clock=stack.clock, hold_after_start=True)
    app = make_console(stack, agent)
    sid = (await stack.http.post("http://console.test/api/sessions", json=START)).json()["session_id"]
    resp = await stack.http.post(f"http://console.test/api/sessions/{sid}/decision",
                                 json={"approve": True, "offer_id": "qt_x"})
    assert resp.status_code == 409
    err = resp.json()["error"]
    assert err["code"] == "conflict" and err["details"]["state"] == "discovering"
    app.state.order_book.close()


async def test_decline_after_completion_is_409(api, agent):
    _, sid = await start(api, agent)
    await agent.wait_state(sid, "awaiting_approval")
    offer = (await api.get(f"/api/sessions/{sid}")).json()["offers"][0]
    await api.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": offer["offer_id"]})
    await agent.wait(sid)
    resp = await api.post(f"/api/sessions/{sid}/decision", json={"approve": False})
    assert resp.status_code == 409 and resp.json()["error"]["details"]["state"] == "completed"


async def test_expired_offer_is_409_quote_expired_and_the_agent_requotes(api, agent, clock):
    _, sid = await start(api, agent)
    await agent.wait_state(sid, "awaiting_approval")
    old = (await api.get(f"/api/sessions/{sid}")).json()["offers"]
    clock.advance(901)
    resp = await api.post(f"/api/sessions/{sid}/decision", json={"approve": True, "offer_id": old[0]["offer_id"]})
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "quote_expired"
    await agent.wait_state(sid, "awaiting_approval")
    session = agent.session(sid)
    if session.task:
        await session.task
    fresh = (await api.get(f"/api/sessions/{sid}")).json()
    assert fresh["state"] == "awaiting_approval"
    assert {o["offer_id"] for o in fresh["offers"]}.isdisjoint({o["offer_id"] for o in old})


async def test_offers_with_bad_signatures_are_reported_and_not_approvable(stack):
    agent = FakeBuyerAgent(clock=stack.clock, script="bad_signature")
    app = make_console(stack, agent)
    sid = (await stack.http.post("http://console.test/api/sessions", json=START)).json()["session_id"]
    await agent.wait_state(sid, "awaiting_approval")
    offers = (await stack.http.get(f"http://console.test/api/sessions/{sid}")).json()["offers"]
    bad = next(o for o in offers if not o["signature"]["verified"])
    assert bad["signature"]["reason"]
    resp = await stack.http.post(f"http://console.test/api/sessions/{sid}/decision",
                                 json={"approve": True, "offer_id": bad["offer_id"]})
    assert resp.status_code == 409
    app.state.order_book.close()


async def test_failed_session_reports_the_error(stack):
    agent = FakeBuyerAgent(clock=stack.clock, script="fail")
    app = make_console(stack, agent)
    sid = (await stack.http.post("http://console.test/api/sessions", json=START)).json()["session_id"]
    await agent.wait(sid)
    s = (await stack.http.get(f"http://console.test/api/sessions/{sid}")).json()
    assert s["state"] == "failed" and s["error"]["code"] == "registry_unavailable"
    app.state.order_book.close()


async def test_reorder_choices_is_409_for_a_shopping_session_and_validates_its_body(api, agent):
    _, sid = await start(api, agent)
    resp = await api.post(f"/api/sessions/{sid}/reorder-choices", json={"choices": {"A": None}})
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "conflict"
    resp = await api.post(f"/api/sessions/{sid}/reorder-choices", json={"choices": ["bad"]})
    assert resp.status_code == 400


def test_session_view_state_derivation_never_moves_backwards_from_later_states():
    from ashre.console.views import derive_state

    evs = [{"type": t, "data": {}} for t in ("session.started", "registry.discovered", "vendor.search_results",
                                              "quote.received", "approval.required", "vendor.skipped")]
    assert derive_state(evs) == "awaiting_approval"
    evs.append({"type": "approval.granted", "data": {}})
    assert derive_state(evs) == "purchasing"
    assert derive_state(evs + [{"type": "x", "data": {"state": "completed"}}]) == "completed"
    assert session_view  # imported for API parity
