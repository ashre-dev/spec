"""The buyer agent's event stream: what the shopper (and the console) sees happen.

Every step of a shopping session, from registry discovery to the verified receipt, is published
as an ``AgentEvent`` on the session's ``EventBus``. The console renders the stream as a live
timeline and wire inspector (one SSE stream per session)::

    bus = EventBus("ses_...", clock=clock)
    bus.publish(AgentEventType.SESSION_STARTED, actor=ACTOR_SHOPPER, summary="Shopper asked for a jacket.")
    async for event in bus.subscribe():      # replays history, then streams live
        ...                                   # ends after session.completed / .failed / .cancelled / close()

The event type list is shared with the console UX spec; it is exact on purpose.
"""

from __future__ import annotations

import asyncio
import json
from enum import StrEnum
from typing import Any, AsyncIterator, Callable

from pydantic import BaseModel, Field, field_validator

from ..mcp.client import WireRecord
from ..protocol.canonical import canonical_json
from ..protocol.clock import Clock, SystemClock, utc_iso
from ..protocol.models import VENDOR_ID_RE


class AgentEventType(StrEnum):
    """Every event a buyer session can publish (shared with the console UX spec)."""

    SESSION_STARTED = "session.started"
    REGISTRY_DISCOVERED = "registry.discovered"
    VENDOR_CONNECTED = "vendor.connected"
    VENDOR_PAYMENT_REQUIRED = "vendor.payment_required"
    PAYMENT_ACCESS_PAID = "payment.access_paid"
    VENDOR_ACCESS_GRANTED = "vendor.access_granted"
    VENDOR_SEARCH_RESULTS = "vendor.search_results"
    VENDOR_SKIPPED = "vendor.skipped"
    QUOTE_RECEIVED = "quote.received"
    QUOTE_VERIFIED = "quote.verified"
    QUOTE_REJECTED = "quote.rejected"
    APPROVAL_REQUIRED = "approval.required"
    APPROVAL_GRANTED = "approval.granted"
    APPROVAL_DECLINED = "approval.declined"
    RESERVATION_HELD = "reservation.held"
    PAYMENT_ORDER_PAID = "payment.order_paid"
    ORDER_PLACED = "order.placed"
    RECEIPT_VERIFIED = "receipt.verified"
    SESSION_COMPLETED = "session.completed"
    SESSION_FAILED = "session.failed"
    SESSION_CANCELLED = "session.cancelled"
    WIRE = "wire"


TERMINAL_EVENT_TYPES: frozenset[AgentEventType] = frozenset(
    {AgentEventType.SESSION_COMPLETED, AgentEventType.SESSION_FAILED, AgentEventType.SESSION_CANCELLED}
)
"""Publishing one of these ends the stream for every subscriber.

``session.cancelled`` ends a session the shopper declined or cancelled (state ``cancelled``);
nothing is paid for a purchase after it."""


class SessionState(StrEnum):
    """States of the buyer session state machine (``BuyerAgent``, wave 2)."""

    DISCOVERING = "discovering"
    CONNECTING = "connecting"
    PAYING_ACCESS = "paying_access"
    SEARCHING = "searching"
    QUOTING = "quoting"
    AWAITING_APPROVAL = "awaiting_approval"
    PURCHASING = "purchasing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATES: frozenset[SessionState] = frozenset(
    {SessionState.COMPLETED, SessionState.FAILED, SessionState.CANCELLED}
)

ACTOR_SHOPPER = "shopper"
ACTOR_BUYER = "buyer-agent"
ACTOR_REGISTRY = "registry"
ACTOR_PSP = "psp"
"""Fixed actors. Any other actor is a vendor id (the vendor agent that acted)."""


class AgentEvent(BaseModel):
    """One step of a session, as shown on the console timeline."""

    seq: int = Field(ge=1)
    ts: str
    session_id: str
    type: AgentEventType
    actor: str
    summary: str
    data: dict[str, Any] = Field(default_factory=dict)
    wire: dict[str, Any] | None = None

    @field_validator("actor")
    @classmethod
    def _actor(cls, v: str) -> str:
        if not VENDOR_ID_RE.fullmatch(v) or len(v) > 64:
            raise ValueError("actor must be 'shopper', 'buyer-agent', 'registry', 'psp' or a vendor id")
        return v

    @property
    def terminal(self) -> bool:
        return self.type in TERMINAL_EVENT_TYPES

    def sse(self) -> str:
        """Format as one Server-Sent Events frame (``id`` = seq, ``event`` = type)."""
        payload = json.dumps(self.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":"))
        return f"id: {self.seq}\nevent: {self.type.value}\ndata: {payload}\n\n"


class EventBusClosed(RuntimeError):
    """Raised when publishing to a bus whose session already ended."""


def _jsonable(value: Any) -> Any:
    """Make ``value`` plain JSON (models, Decimals, enums, sets become JSON types)."""
    return json.loads(canonical_json(value))


class EventBus:
    """Per-session event log with replaying, multi-subscriber async streaming.

    ``publish`` is synchronous and must be called from the event loop thread (as everything in
    the buyer agent is). Subscribers get the full history first, then live events, and their
    iterator ends after a terminal event or ``close()``.
    """

    def __init__(self, session_id: str, *, clock: Clock | None = None) -> None:
        self.session_id = session_id
        self.clock = clock or SystemClock()
        self._history: list[AgentEvent] = []
        self._closed = False
        self._changed = asyncio.Event()

    # ----------------------------------------------------------------- state

    @property
    def history(self) -> list[AgentEvent]:
        """All events published so far, oldest first (a copy)."""
        return list(self._history)

    @property
    def closed(self) -> bool:
        """True after a terminal event or ``close()``; no more events will arrive."""
        return self._closed

    @property
    def last_seq(self) -> int:
        return self._history[-1].seq if self._history else 0

    # ----------------------------------------------------------------- publishing

    def publish(
        self,
        type: AgentEventType | str,
        *,
        actor: str,
        summary: str,
        data: dict[str, Any] | None = None,
        wire: dict[str, Any] | None = None,
    ) -> AgentEvent:
        """Append an event and wake every subscriber. Raises ``EventBusClosed`` after the end."""
        if self._closed:
            raise EventBusClosed(f"session {self.session_id} has ended; cannot publish {type}")
        event = AgentEvent(
            seq=self.last_seq + 1,
            ts=utc_iso(self.clock.now()),
            session_id=self.session_id,
            type=AgentEventType(type),
            actor=actor,
            summary=summary,
            data=_jsonable(data or {}),
            wire=_jsonable(wire) if wire is not None else None,
        )
        self._history.append(event)
        if event.terminal:
            self._closed = True
        self._pulse()
        return event

    def publish_wire(self, record: WireRecord | dict[str, Any], *, actor: str) -> AgentEvent:
        """Publish one raw MCP exchange as a ``wire`` event (for the wire inspector)."""
        raw = record.to_dict() if isinstance(record, WireRecord) else dict(record)
        tool = raw.get("tool")
        status = raw.get("http_status")
        target = f"{raw.get('method')} {tool}" if tool else str(raw.get("method"))
        outcome = f"HTTP {status}" if status is not None else f"failed ({raw.get('error') or 'no response'})"
        data = {k: raw.get(k) for k in ("endpoint", "method", "tool", "http_status", "elapsed_ms", "error")}
        return self.publish(AgentEventType.WIRE, actor=actor, summary=f"{target} → {outcome}", data=data, wire=raw)

    def wire_callback(self, actor: str) -> Callable[[WireRecord], None]:
        """An ``on_wire`` callback for ``McpClient`` / ``VendorSession`` that publishes wire events.

        Records that arrive after the session ended are dropped rather than raising inside the
        transport.
        """

        def _on_wire(record: WireRecord) -> None:
            if not self._closed:
                self.publish_wire(record, actor=actor)

        return _on_wire

    def close(self) -> None:
        """End the stream without a terminal event (e.g. a cancelled session). Idempotent."""
        if not self._closed:
            self._closed = True
            self._pulse()

    def _pulse(self) -> None:
        changed, self._changed = self._changed, asyncio.Event()
        changed.set()

    # ----------------------------------------------------------------- subscribing

    async def subscribe(self, *, since: int = 0) -> AsyncIterator[AgentEvent]:
        """Yield events with ``seq > since``: history first, then live, until the session ends.

        ``since`` lets a reconnecting SSE client resume from its ``Last-Event-ID``.
        """
        index = 0
        while index < len(self._history) and self._history[index].seq <= since:
            index += 1
        while True:
            waiter = self._changed
            while index < len(self._history):
                event = self._history[index]
                index += 1
                yield event
                if event.terminal:
                    return
            if self._closed:
                return
            await waiter.wait()
