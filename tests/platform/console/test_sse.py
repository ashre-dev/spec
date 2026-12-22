"""SSE event stream (console-ux §12.3): replays history, streams live, closes on a terminal state,
resumes from ``Last-Event-ID`` / ``since``, sends heartbeats, and masks secrets in every frame."""

from __future__ import annotations

import asyncio

from ashre.console.app import create_console_app

from .conftest import CONSOLE, console_config, make_console, parse_sse
from .fake_agent import ACCESS_TOKEN, ORDER_TOKEN, SESSION_CANCELLED, FakeBuyerAgent

START = {"intent": "USB-C power bank 20000mAh", "ships_to": "FI", "query_budget": "0.50"}


async def _approve_first(stack, agent, sid):
    await agent.wait_state(sid, "awaiting_approval")
    offer = agent.session(sid).offers[0]
    resp = await stack.http.post(f"{CONSOLE}/api/sessions/{sid}/decision",
                                 json={"approve": True, "offer_id": offer.offer_id})
    assert resp.status_code == 200


async def test_stream_of_a_completed_session_replays_history_and_closes(stack, api, agent):
    sid = (await api.post("/api/sessions", json=START)).json()["session_id"]
    await _approve_first(stack, agent, sid)
    await agent.wait(sid)
    resp = await api.get(f"/api/sessions/{sid}/events")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"] == "no-cache" and resp.headers["x-accel-buffering"] == "no"
    frames = parse_sse(resp.text)
    history = agent.session(sid).bus.history
    assert [int(f["id"]) for f in frames] == [e.seq for e in history] == list(range(1, len(history) + 1))
    assert [f["event"] for f in frames] == [e.type.value for e in history]
    assert frames[-1]["event"] == "session.completed"
    first = frames[0]["data"]
    assert set(first) == {"seq", "ts", "session_id", "type", "actor", "summary", "data", "wire"}
    assert first["type"] == "session.started" and first["actor"] == "shopper" and first["session_id"] == sid
    types = {f["event"] for f in frames}
    assert {"registry.discovered", "vendor.payment_required", "payment.access_paid", "vendor.access_granted",
            "quote.verified", "approval.required", "approval.granted", "order.placed", "receipt.verified",
            "wire"} <= types
    statuses = [f["data"]["wire"]["http_status"] for f in frames if f["event"] == "wire"]
    assert 402 in statuses


async def test_stream_replays_then_streams_live_until_terminal(stack, api, agent):
    sid = (await api.post("/api/sessions", json=START)).json()["session_id"]
    await agent.wait_state(sid, "awaiting_approval")
    replayed = agent.session(sid).bus.last_seq

    async def approve_later():
        await asyncio.sleep(0)  # yield once so the stream request is in flight
        await _approve_first(stack, agent, sid)

    resp, _ = await asyncio.gather(api.get(f"/api/sessions/{sid}/events"), approve_later())
    frames = parse_sse(resp.text)
    seqs = [int(f["id"]) for f in frames]
    assert seqs == list(range(1, len(seqs) + 1)) and len(seqs) > replayed  # no gaps, no duplicates
    assert frames[-1]["event"] == "session.completed"


async def test_stream_resumes_after_last_event_id_or_since(stack, api, agent):
    sid = (await api.post("/api/sessions", json=START)).json()["session_id"]
    await _approve_first(stack, agent, sid)
    await agent.wait(sid)
    total = agent.session(sid).bus.last_seq
    resp = await api.get(f"/api/sessions/{sid}/events", headers={"Last-Event-ID": "5"})
    assert [int(f["id"]) for f in parse_sse(resp.text)] == list(range(6, total + 1))
    resp = await api.get(f"/api/sessions/{sid}/events", params={"since": total - 2})
    assert [int(f["id"]) for f in parse_sse(resp.text)] == [total - 1, total]


async def test_declined_session_stream_ends_with_session_cancelled(stack, api, agent):
    sid = (await api.post("/api/sessions", json=START)).json()["session_id"]
    await agent.wait_state(sid, "awaiting_approval")
    await api.post(f"/api/sessions/{sid}/decision", json={"approve": False})
    frames = parse_sse((await api.get(f"/api/sessions/{sid}/events")).text)
    assert [f["event"] for f in frames][-2:] == ["approval.declined", "session.cancelled"]
    if SESSION_CANCELLED is None:  # agent closed the bus; the console synthesises the terminal frame
        assert frames[-1]["data"]["data"]["synthetic"] is True


async def test_failed_session_stream_closes(stack):
    agent = FakeBuyerAgent(clock=stack.clock, script="fail")
    app = make_console(stack, agent)
    sid = (await stack.http.post(f"{CONSOLE}/api/sessions", json=START)).json()["session_id"]
    frames = parse_sse((await stack.http.get(f"{CONSOLE}/api/sessions/{sid}/events")).text)
    assert frames[-1]["event"] == "session.failed"
    assert frames[-1]["data"]["data"]["error"]["code"] == "registry_unavailable"
    app.state.order_book.close()


async def test_sse_frames_never_carry_secrets(stack, api, agent, console):
    sid = (await api.post("/api/sessions", json=START)).json()["session_id"]
    await _approve_first(stack, agent, sid)
    await agent.wait(sid)
    text = (await api.get(f"/api/sessions/{sid}/events")).text
    # the fake agent put full secrets into its wire frames; none may reach the browser
    assert ACCESS_TOKEN not in text and ORDER_TOKEN not in text
    assert "at_…9fQx" in text  # hint survives
    for h in stack.vendors.values():
        assert h.admin_key not in text
    frames = parse_sse(text)
    for f in frames:
        wire = f["data"]["wire"]
        if wire:
            assert wire["headers"].get("Authorization") in (None, "[redacted]")
            for part in (wire["request"], wire["response"] or {}):
                assert "pi_" not in str(part.get("payment_reference", "")).replace("pi_…", "")
    refs = [f["data"]["wire"]["response"].get("payment_reference") for f in frames
            if f["event"] == "wire" and (f["data"]["wire"]["response"] or {}).get("payment_reference")]
    assert refs and all(r.startswith("pi_…") and len(r) == 8 for r in refs)


async def test_heartbeat_comment_while_idle(stack):
    agent = FakeBuyerAgent(clock=stack.clock, hold_after_start=True)
    app = create_console_app(console_config(stack, sse_heartbeat_seconds=0), clock=stack.clock,
                             http_client=stack.http, buyer_agent=agent)
    stack.mount(CONSOLE, app)
    agent.order_book = app.state.order_book
    sid = (await stack.http.post(f"{CONSOLE}/api/sessions", json=START)).json()["session_id"]
    session = agent.session(sid)
    # drive the stream generator directly: history, then a keep-alive while nothing happens
    route = next(r for r in app.routes if getattr(r, "path", "") == "/api/sessions/{session_id}/events")
    from starlette.requests import Request

    scope = {"type": "http", "method": "GET", "path": f"/api/sessions/{sid}/events", "headers": [],
             "query_string": b"", "path_params": {"session_id": sid}}
    response = await route.endpoint(sid, Request(scope), None)
    gen = response.body_iterator
    first = await gen.__anext__()
    assert first.startswith("id: 1\nevent: session.started\n")
    assert await gen.__anext__() == ": keep-alive\n\n"
    agent.release(sid)
    await agent.cancel(sid)
    rest = [chunk async for chunk in gen if not chunk.startswith(":")]
    assert rest[-1].split("\n")[1] == "event: session.cancelled"
    assert session.state == "cancelled"
    app.state.order_book.close()
