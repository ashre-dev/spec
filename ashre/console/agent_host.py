"""The console's single point of contact with the buyer agent (``ashre.buyer.agent.BuyerAgent``).

Everything the console asks of the agent goes through ``AgentHost``: starting a shopping session,
reading sessions, the shopper's decision, cancelling, reordering, refreshing an order and vendor
order callbacks. Keeping it in one module means a change to the agent's API touches one file.

The agent API (M5)::

    BuyerAgent(registry_url=, http=, payment_wallet=, payer_id=, clock=, order_book=, mirror=, advisor=,
               callback_url=, default_method=, max_offers=)
    await agent.start(ShoppingRequest(text, shipping, query_budget, ships_to, method, max_offers))
    agent.session(id)              # SessionNotFound
    await agent.decide(id, approve=True, offer_id=...)   # returns at once (purchasing)
    await agent.decide(id, approve=False) / agent.cancel(id)   # return once the session ended
    await agent.reorder(order_id, query_budget=...)     # OrderNotFound; plan in snapshot()["plan"]
    await agent.refresh_order(order_id)
    await agent.process_callback(raw) -> CallbackResult(applied, reason, verified, known_order, order)

Agent errors map to the ASHRE envelope: ``SessionNotFound``/``OrderNotFound`` → 404 ``not_found``,
``OfferNotFound`` → 400 ``invalid_request``, ``SessionStateError`` → 409 ``conflict``,
``OfferExpired`` → 409 ``quote_expired`` (nothing paid; the agent re-quotes).
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Callable

import httpx

from ..buyer.orders import OrderBook
from ..buyer.trust import TrustStore
from ..protocol.clock import Clock, SystemClock
from ..protocol.errors import HTTP_STATUS, ErrorCode
from .config import ConsoleConfig
from .errors import HostError
from .views import TERMINAL_STATES, TERMINAL_TYPES, derive_state, pick, session_view, state_value


def _agent_module() -> Any | None:
    try:
        from ..buyer import agent as module  # noqa: PLC0415
    except ImportError:  # pragma: no cover - the agent ships with the package since M5
        return None
    return module


def build_request(*, text: str, ships_to: str, query_budget: str, currency: str, shipping: dict[str, Any],
                  method: str, max_offers: int) -> Any:
    """A ``ShoppingRequest`` for the agent (``shipping.country`` equals ``ships_to``)."""
    module = _agent_module()
    from ..buyer.wallet import QueryBudget

    budget = QueryBudget(limit=query_budget, currency=currency)
    if module is None:
        return {"text": text, "shipping": shipping, "query_budget": budget, "ships_to": ships_to, "method": method,
                "max_offers": max_offers}
    try:
        return module.ShoppingRequest(text=text, shipping=shipping, query_budget=budget, ships_to=ships_to,
                                      method=method, max_offers=max_offers)
    except ValueError as exc:  # pydantic ValidationError
        raise HostError("invalid_request", f"invalid shopping request: {exc}") from exc


async def _call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    out = fn(*args, **kwargs)
    if inspect.isawaitable(out):
        out = await out
    return out


def _exception_code(exc: BaseException) -> str | None:
    code = getattr(exc, "code", None)
    if code is None:
        return None
    code = str(getattr(code, "value", code))
    return code if code in ErrorCode._value2member_map_ else None


def translate(exc: BaseException, *, default_code: str = "internal_error") -> HostError:
    """Map an exception raised by the agent (or its building blocks) to a ``HostError``."""
    if isinstance(exc, HostError):
        return exc
    name = type(exc).__name__
    message = getattr(exc, "message", None) or str(exc) or name
    details = dict(exc.details) if isinstance(getattr(exc, "details", None), dict) else {}
    if name in ("OfferExpired", "QuoteExpired") or _exception_code(exc) == "quote_expired":
        for attr in ("offer_id", "expires_at"):
            if getattr(exc, attr, None) is not None:
                details.setdefault(attr, getattr(exc, attr))
        return HostError("quote_expired", message, details, status=409)
    if name == "SessionStateError":
        state = getattr(exc, "state", None)
        details.setdefault("state", state_value(state))
        return HostError("conflict", message, details, status=409)
    if name in ("VendorUnavailable", "RegistryUnavailable", "McpTransportError") \
            or isinstance(exc, (httpx.TransportError, asyncio.TimeoutError)):
        return HostError("unavailable", message, details, status=503)
    if name == "UntrustedVendor":
        return HostError("unavailable", message, details, status=503)
    code = _exception_code(exc)
    if code:
        return HostError(code, message, details, status=HTTP_STATUS.get(ErrorCode(code), 400))
    if isinstance(exc, LookupError):
        return HostError("not_found", message, details, status=404)
    if isinstance(exc, (ValueError, TypeError)):
        return HostError("invalid_request", message, details, status=400)
    status = HTTP_STATUS.get(ErrorCode(default_code), 500) if default_code in ErrorCode._value2member_map_ else 500
    return HostError(default_code, f"{name}: {message}", details, status=status)


class AgentHost:
    """Wraps a ``BuyerAgent`` (real, or a test double with the same API) for the console API."""

    def __init__(self, agent: Any | None, *, config: ConsoleConfig, order_book: OrderBook, trust: TrustStore,
                 clock: Clock | None = None, unavailable_reason: str | None = None, owns_agent: bool = False) -> None:
        self.agent = agent
        self.config = config
        self.order_book = order_book
        self.trust = trust
        self.clock = clock or SystemClock()
        self.unavailable_reason = unavailable_reason
        self.owns_agent = owns_agent

    # ----------------------------------------------------------------- construction

    @classmethod
    def build(cls, config: ConsoleConfig, *, http: httpx.AsyncClient, clock: Clock, order_book: OrderBook,
              trust: TrustStore, buyer_agent: Any | None = None) -> "AgentHost":
        """Use ``buyer_agent`` if given, else construct the real ``BuyerAgent`` sharing the order book."""
        if buyer_agent is not None:
            return cls(buyer_agent, config=config, order_book=order_book, trust=trust, clock=clock)
        module = _agent_module()
        if module is None:
            return cls(None, config=config, order_book=order_book, trust=trust, clock=clock,
                       unavailable_reason="the buyer agent (ashre.buyer.agent) is not installed")
        from ..payments.psp import PspWallet

        mirror = None
        if config.mirror_db_path:
            from ..buyer.mirror import CatalogMirror

            mirror = CatalogMirror(config.mirror_db_path, clock=clock)
        agent = module.BuyerAgent(
            registry_url=config.registry_url, http=http, payment_wallet=PspWallet(config.psp_url, http),
            payer_id=config.payer_id, clock=clock, order_book=order_book, mirror=mirror, advisor=None,
            callback_url=config.callback_url, default_method=config.default_method, max_offers=config.max_offers,
        )
        return cls(agent, config=config, order_book=order_book, trust=trust, clock=clock, owns_agent=True)

    @property
    def available(self) -> bool:
        return self.agent is not None

    def _require(self) -> Any:
        if self.agent is None:
            raise HostError("unavailable", self.unavailable_reason or "the buyer agent is not available", status=503)
        return self.agent

    async def aclose(self) -> None:
        """Stop the agent's running sessions (server shutdown)."""
        if self.agent is not None and self.owns_agent and callable(getattr(self.agent, "aclose", None)):
            await self.agent.aclose()

    # ----------------------------------------------------------------- sessions

    async def start(self, *, text: str, ships_to: str, query_budget: str) -> Any:
        """Start a shopping session; it keeps running in the agent's background task."""
        agent = self._require()
        request = build_request(text=text, ships_to=ships_to, query_budget=query_budget,
                                currency=self.config.currency, shipping=self.config.shipping_for(ships_to),
                                method=self.config.default_method, max_offers=self.config.max_offers)
        try:
            return await _call(agent.start, request)
        except Exception as exc:  # noqa: BLE001 — every agent failure becomes an envelope
            raise translate(exc) from exc

    def get(self, session_id: str) -> Any | None:
        """The session, or ``None`` when unknown."""
        if self.agent is None:
            return None
        try:
            return self.agent.session(session_id)
        except LookupError:  # SessionNotFound is a LookupError
            return None

    def require(self, session_id: str) -> Any:
        self._require()
        session = self.get(session_id)
        if session is None:
            raise HostError("not_found", f"no session {session_id}", {"session_id": session_id}, status=404)
        return session

    def sessions(self) -> list[Any]:
        if self.agent is None:
            return []
        out = self.agent.sessions()
        return list(out.values()) if isinstance(out, dict) else list(out)

    @staticmethod
    def state_of(session: Any) -> str:
        state = state_value(pick(session, "state"))
        bus = pick(session, "bus")
        history = list(bus.history) if bus is not None else []
        if any(str(getattr(e.type, "value", e.type)) in TERMINAL_TYPES for e in history):
            return derive_state(history)
        return state or derive_state(history)

    async def resume_checkout(self, session_id: str) -> Any:
        """Finish a paid-but-incomplete checkout (PLAN §4.13 rule 19, R2-03) with the same idempotency
        keys, so nothing is charged twice. 409 when the session has nothing to resume."""
        agent = self._require()
        session = self.require(session_id)
        fn = getattr(agent, "resume_checkout", None)
        if fn is None:
            raise HostError("conflict", "this buyer agent cannot resume checkouts", {"state": self.state_of(session)},
                            status=409)
        try:
            await _call(fn, session_id)
        except Exception as exc:  # noqa: BLE001
            err = translate(exc, default_code="conflict")
            if err.code == "conflict":
                err.details.setdefault("state", self.state_of(session))
            raise err from exc
        return session

    async def decide(self, session_id: str, *, approve: bool, offer_id: str | None) -> Any:
        """The shopper's decision (console-ux §12.3). The console validates first so the errors are exact."""
        agent = self._require()
        session = self.require(session_id)
        state = self.state_of(session)
        if approve:
            if not offer_id:
                raise HostError("invalid_request", "offer_id is required to approve",
                                {"fields": {"offer_id": "required when approving"}})
            if state != "awaiting_approval":
                raise HostError("conflict", f"the session is not waiting for approval (state {state})",
                                {"state": state}, status=409)
            offers = {o["offer_id"]: o for o in session_view(session)["offers"]}
            if offer_id not in offers:
                raise HostError("invalid_request", f"unknown offer_id {offer_id}",
                                {"fields": {"offer_id": "not one of the session's offers"}})
            offer = offers[offer_id]
            if not offer["vendor_verified"] or not offer["signature"]["verified"]:
                raise HostError("conflict", "this offer cannot be approved: vendor or signature not verified",
                                {"state": state, "offer_id": offer_id}, status=409)
            try:
                await _call(agent.decide, session_id, approve=True, offer_id=offer_id)
            except Exception as exc:  # noqa: BLE001
                err = translate(exc, default_code="conflict")
                if err.code == "conflict":
                    err.details.setdefault("state", self.state_of(session))
                raise err from exc
            return session
        # decline / cancel: any non-terminal state before purchasing
        if state in TERMINAL_STATES or state == "purchasing":
            raise HostError("conflict", f"the session can no longer be cancelled (state {state})",
                            {"state": state}, status=409)
        try:
            if state == "awaiting_approval":
                await _call(agent.decide, session_id, approve=False, offer_id=offer_id)
            else:
                await _call(agent.cancel, session_id)
        except Exception as exc:  # noqa: BLE001
            err = translate(exc, default_code="conflict")
            if err.code == "conflict":
                err.details.setdefault("state", self.state_of(session))
            raise err from exc
        return session

    async def wait_for(self, session: Any, states: frozenset[str], timeout: float) -> None:
        """Wait (without sleeping) until the session reaches one of ``states`` or a terminal state."""
        bus = pick(session, "bus")
        if bus is None or self.state_of(session) in states | TERMINAL_STATES:
            return

        async def _watch() -> None:
            async for _event in bus.subscribe(since=bus.last_seq):
                if self.state_of(session) in states | TERMINAL_STATES:
                    return

        try:
            await asyncio.wait_for(_watch(), timeout=timeout)
        except asyncio.TimeoutError:
            return

    # ----------------------------------------------------------------- orders

    async def reorder(self, order_id: str, *, query_budget: str) -> Any:
        """Start a reorder session for a stored order (same vendor, quantities and address)."""
        agent = self._require()
        if self.order_book.get(order_id) is None:
            raise HostError("not_found", f"no order {order_id}", {"order_id": order_id}, status=404)
        from ..buyer.wallet import QueryBudget

        try:
            return await _call(agent.reorder, order_id,
                               query_budget=QueryBudget(limit=query_budget, currency=self.config.currency))
        except Exception as exc:  # noqa: BLE001
            raise translate(exc) from exc

    async def refresh_order(self, order_id: str) -> None:
        """Ask the vendor (free ``order_status``) and save the result in the order book."""
        agent = self._require()
        if self.order_book.get(order_id) is None:
            raise HostError("not_found", f"no order {order_id}", {"order_id": order_id}, status=404)
        try:
            await _call(agent.refresh_order, order_id)
        except Exception as exc:  # noqa: BLE001
            raise translate(exc, default_code="unavailable") from exc

    # ----------------------------------------------------------------- callbacks

    async def handle_callback(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Verify a vendor ``OrderCallback`` with the registry key and apply it (console-ux §12.8).

        The agent's ``process_callback`` verifies the raw object as received; only verified callbacks
        with a sequence above the last applied one change the order. Returns the response body.
        """
        vendor_id = raw.get("vendor_id")
        order_id = raw.get("order_id")
        if not isinstance(vendor_id, str) or not isinstance(order_id, str) or not isinstance(raw.get("sequence"), int):
            raise HostError("invalid_request", "callback must carry vendor_id, order_id and an integer sequence")
        from ..protocol.models import OrderCallback

        try:
            OrderCallback.model_validate(raw)
        except ValueError as exc:
            raise HostError("invalid_request", "malformed callback", {"errors": str(exc)[:500]}) from exc

        process = getattr(self.agent, "process_callback", None) if self.agent is not None else None
        if callable(process):
            res = await process(raw)
            if not res.known_order:
                raise HostError("not_found", f"no order {order_id}", {"order_id": order_id}, status=404)
            if not res.verified:
                raise HostError("unauthorized", "callback signature does not verify", {"reason": res.reason},
                                status=401)
            record = res.order
        else:  # no agent (or a double without process_callback): the same rule with the building blocks
            if self.order_book.get(order_id) is None:
                raise HostError("not_found", f"no order {order_id}", {"order_id": order_id}, status=404)
            owner = self.order_book.get(order_id).vendor_id
            verified = await self.trust.verify_callback(raw, owner)
            if not verified.ok:
                self.order_book.apply_callback(raw, verified=False)  # kept in history, never applied
                raise HostError("unauthorized", "callback signature does not verify",
                                {"reason": verified.result.reason}, status=401)
            outcome = self.order_book.apply_callback(raw, verified=True)
            res = outcome
            record = outcome.record
        body: dict[str, Any] = {"applied": res.applied, "reason": res.reason, "order_id": order_id}
        if res.applied and record is not None:
            body.update(status=record.status.value, sequence=record.callback_sequence)
        return body
