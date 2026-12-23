"""Event bus: exact event vocabulary, replay + live streaming, termination, multiple subscribers."""

import asyncio
import json

import pytest

from ashre.buyer.events import (
    ACTOR_BUYER,
    ACTOR_SHOPPER,
    AgentEvent,
    AgentEventType,
    EventBus,
    EventBusClosed,
    SessionState,
)
from ashre.mcp.client import WireRecord

EXPECTED_TYPES = [
    "session.started", "registry.discovered", "vendor.connected", "vendor.payment_required", "payment.access_paid",
    "vendor.access_granted", "vendor.search_results", "vendor.skipped", "quote.received", "quote.verified",
    "quote.rejected", "approval.required", "approval.granted", "approval.declined", "reservation.held",
    "payment.order_paid", "order.placed", "receipt.verified", "session.completed", "session.failed",
    "session.cancelled", "wire",
]


async def collect(bus: EventBus, **kw) -> list[AgentEvent]:
    return [e async for e in bus.subscribe(**kw)]


def test_event_types_match_the_console_ux_vocabulary_exactly():
    assert [t.value for t in AgentEventType] == EXPECTED_TYPES


def test_session_cancelled_is_terminal_and_ends_every_stream(clock):
    bus = EventBus("ses_c", clock=clock)
    bus.publish(AgentEventType.SESSION_STARTED, actor=ACTOR_SHOPPER, summary="start")
    end = bus.publish(AgentEventType.SESSION_CANCELLED, actor=ACTOR_SHOPPER, summary="Shopper declined every offer.")
    assert end.terminal and bus.closed
    with pytest.raises(EventBusClosed):
        bus.publish(AgentEventType.WIRE, actor=ACTOR_BUYER, summary="late")


def test_session_states_cover_the_state_machine():
    assert [s.value for s in SessionState] == [
        "discovering", "connecting", "paying_access", "searching", "quoting", "awaiting_approval", "purchasing",
        "completed", "failed", "cancelled"]


def test_publish_assigns_sequence_timestamp_and_json_clean_data(clock):
    from decimal import Decimal
    bus = EventBus("ses_1", clock=clock)
    e1 = bus.publish(AgentEventType.SESSION_STARTED, actor=ACTOR_SHOPPER, summary="Shopper started a session.",
                     data={"budget": Decimal("0.50"), "state": SessionState.DISCOVERING})
    clock.advance(2)
    e2 = bus.publish("registry.discovered", actor="registry", summary="Found 2 vendors.")
    assert (e1.seq, e2.seq) == (1, 2)
    assert e1.ts == "2027-01-15T10:00:00.000Z" and e2.ts == "2027-01-15T10:00:02.000Z"
    assert e1.data == {"budget": "0.50", "state": "discovering"}
    assert bus.history == [e1, e2] and bus.last_seq == 2


def test_actor_must_be_a_known_actor_or_vendor_id(clock):
    bus = EventBus("ses_1", clock=clock)
    bus.publish(AgentEventType.VENDOR_CONNECTED, actor="kestrel-outdoor", summary="Connected.")
    with pytest.raises(ValueError):
        bus.publish(AgentEventType.VENDOR_CONNECTED, actor="Kestrel Outdoor!", summary="x")


async def test_subscribe_replays_history_then_streams_live_and_ends_on_terminal(clock):
    bus = EventBus("ses_1", clock=clock)
    bus.publish(AgentEventType.SESSION_STARTED, actor=ACTOR_SHOPPER, summary="start")
    task = asyncio.create_task(collect(bus))
    await asyncio.sleep(0)
    bus.publish(AgentEventType.REGISTRY_DISCOVERED, actor="registry", summary="found")
    await asyncio.sleep(0)
    bus.publish(AgentEventType.SESSION_COMPLETED, actor=ACTOR_BUYER, summary="done")
    events = await asyncio.wait_for(task, 1)
    assert [e.type.value for e in events] == ["session.started", "registry.discovered", "session.completed"]
    assert bus.closed


async def test_multiple_concurrent_subscribers_each_get_every_event(clock):
    bus = EventBus("ses_1", clock=clock)
    tasks = [asyncio.create_task(collect(bus)) for _ in range(3)]
    await asyncio.sleep(0)
    for i in range(5):
        bus.publish(AgentEventType.WIRE, actor="kestrel-outdoor", summary=f"call {i}")
        if i % 2:
            await asyncio.sleep(0)
    bus.publish(AgentEventType.SESSION_FAILED, actor=ACTOR_BUYER, summary="no offers", data={"reason": "none"})
    results = await asyncio.wait_for(asyncio.gather(*tasks), 1)
    for events in results:
        assert [e.seq for e in events] == [1, 2, 3, 4, 5, 6]
        assert events[-1].type == AgentEventType.SESSION_FAILED


async def test_late_subscriber_after_terminal_gets_full_history_and_ends(clock):
    bus = EventBus("ses_1", clock=clock)
    bus.publish(AgentEventType.SESSION_STARTED, actor=ACTOR_SHOPPER, summary="start")
    bus.publish(AgentEventType.SESSION_COMPLETED, actor=ACTOR_BUYER, summary="done")
    events = await asyncio.wait_for(collect(bus), 1)
    assert len(events) == 2


async def test_since_resumes_after_last_event_id(clock):
    bus = EventBus("ses_1", clock=clock)
    for i in range(4):
        bus.publish(AgentEventType.WIRE, actor="kestrel-outdoor", summary=str(i))
    bus.publish(AgentEventType.SESSION_COMPLETED, actor=ACTOR_BUYER, summary="done")
    events = await collect(bus, since=3)
    assert [e.seq for e in events] == [4, 5]


async def test_close_ends_subscribers_without_terminal_event(clock):
    bus = EventBus("ses_1", clock=clock)
    bus.publish(AgentEventType.APPROVAL_DECLINED, actor=ACTOR_SHOPPER, summary="Shopper declined.")
    task = asyncio.create_task(collect(bus))
    await asyncio.sleep(0)
    bus.close()
    bus.close()  # idempotent
    events = await asyncio.wait_for(task, 1)
    assert [e.type for e in events] == [AgentEventType.APPROVAL_DECLINED]


def test_publishing_after_the_session_ended_raises(clock):
    bus = EventBus("ses_1", clock=clock)
    bus.publish(AgentEventType.SESSION_COMPLETED, actor=ACTOR_BUYER, summary="done")
    with pytest.raises(EventBusClosed):
        bus.publish(AgentEventType.WIRE, actor="kestrel-outdoor", summary="late")


def test_wire_callback_publishes_wire_events_and_drops_late_records(clock):
    bus = EventBus("ses_1", clock=clock)
    cb = bus.wire_callback("kestrel-outdoor")
    record = WireRecord(at="2027-01-15T10:00:00.000Z", endpoint="http://kestrel.test/mcp", method="tools/call",
                        tool="search_products", request={"jsonrpc": "2.0"}, http_status=402,
                        response={"error": {"code": -32040}}, elapsed_ms=1.5)
    cb(record)
    event = bus.history[-1]
    assert event.type == AgentEventType.WIRE and event.actor == "kestrel-outdoor"
    assert event.summary == "tools/call search_products → HTTP 402"
    assert event.data["http_status"] == 402 and event.wire["response"]["error"]["code"] == -32040
    failed = WireRecord(at="t", endpoint="e", method="initialize", tool=None, request={}, http_status=None,
                        response=None, elapsed_ms=0, error="ConnectError")
    assert "failed (ConnectError)" in bus.publish_wire(failed, actor="kestrel-outdoor").summary
    bus.close()
    cb(record)  # after the end: silently dropped
    assert len(bus.history) == 2


def test_sse_frame_format(clock):
    bus = EventBus("ses_1", clock=clock)
    e = bus.publish(AgentEventType.SESSION_STARTED, actor=ACTOR_SHOPPER, summary="start")
    frame = e.sse()
    assert frame.startswith("id: 1\nevent: session.started\ndata: ") and frame.endswith("\n\n")
    assert json.loads(frame.split("data: ", 1)[1])["summary"] == "start"
