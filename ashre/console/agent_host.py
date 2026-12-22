"""The console's single point of contact with the buyer agent (``ashre.buyer.agent.BuyerAgent``).

Everything the console asks of the agent goes through ``AgentHost``: starting a shopping session,
reading sessions, the shopper's decision, cancelling, reordering, refreshing an order and order
callbacks. Keeping it in one module means adapting to changes in the agent's API touches one file.

The agent API this host codes against::

    BuyerAgent(*, registry_url, http, payment_wallet, payer_id, clock=None, order_book=None,
               mirror=None, advisor=None, callback_url=None, default_method="card", max_offers=3)
    await agent.start(ShoppingRequest(text, ships_to, query_budget, shipping, method, max_offers)) -> BuyerSession
    agent.session(id) / agent.sessions()
    await agent.decide(session_id, approve=..., offer_id=...)
    await agent.cancel(session_id)
    await agent.reorder(order_id, query_budget=..., method=None) -> BuyerSession
    await agent.refresh_order(order_id)

Errors from the agent are translated into ``HostError`` (an ASHRE error code + HTTP status) so the
API layer can answer with the standard envelope.
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from ..buyer.orders import OrderBook
from ..buyer.trust import TrustStore
from ..protocol.clock import Clock, SystemClock, is_past
from ..protocol.errors import AshreError, HTTP_STATUS, ErrorCode
from .config import ConsoleConfig
from .errors import HostError
from .views import TERMINAL_STATES, TERMINAL_TYPES, pick, state_value


@dataclass
class ShoppingRequestFallback:
    """Used only when ``ashre.buyer.agent.ShoppingRequest`` is not importable (fake agents in tests)."""

    text: str
    ships_to: str
    query_budget: Any
    shipping: Any = None
    method: str = "card"
    max_offers: int = 3
    reorder_of: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _agent_module() -> Any | None:
    try:
        from ..buyer import agent as module  # noqa: PLC0415 — built in parallel; may be absent
    except ImportError:
        return None
    return module


def build_request(*, text: str, ships_to: str, query_budget: str, currency: str, shipping: dict[str, Any],
                  method: str, max_offers: int) -> Any:
    """A ``ShoppingRequest`` for the agent, tolerant of how its fields are typed."""
    module = _agent_module()
    cls = getattr(module, "ShoppingRequest", None) if module is not None else None
    if cls is None:
        return ShoppingRequestFallback(text=text, ships_to=ships_to, query_budget=query_budget,
                                       shipping=shipping, method=method, max_offers=max_offers)
    from ..buyer.wallet import QueryBudget
    from ..protocol.models import ShippingAddress

    budgets: list[Any] = [query_budget, QueryBudget(limit=query_budget, currency=currency)]
    addresses: list[Any] = [ShippingAddress.model_validate(shipping), shipping]
    last: Exception | None = None
    for budget in budgets:
        for address in addresses:
            try:
                return cls(text=text, ships_to=ships_to, query_budget=budget, shipping=address, method=method,
                           max_offers=max_offers)
            except (TypeError, ValueError) as exc:  # pydantic ValidationError is a ValueError
                last = exc
    raise HostError("internal_error", f"could not build a shopping request for the agent: {last}", status=500)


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


def _translate(exc: BaseException, *, default_code: str = "internal_error") -> HostError:
    """Map an exception raised by the agent (or its building blocks) to a ``HostError``."""
    if isinstance(exc, HostError):
        return exc
    name = type(exc).__name__
    message = getattr(exc, "message", None) or str(exc) or name
    details = dict(getattr(exc, "details", {}) or {}) if isinstance(getattr(exc, "details", None), dict) else {}
    if name in ("QuoteExpired", "QuoteExpiredError") or _exception_code(exc) == "quote_expired":
        return HostError("quote_expired", message, details, status=409)
    if name in ("VendorUnavailable", "RegistryUnavailable", "McpTransportError", "ConnectError", "TimeoutException") \
            or isinstance(exc, (httpx.TransportError, asyncio.TimeoutError)):
        return HostError("unavailable", message, details, status=503)
    code = _exception_code(exc)
    if isinstance(exc, AshreError) or code:
        code = code or default_code
        status = HTTP_STATUS.get(ErrorCode(code), 400)
        return HostError(code, message, details, status=status)
    if isinstance(exc, KeyError):
        return HostError("not_found", str(exc.args[0]) if exc.args else "not found", status=404)
    if isinstance(exc, (ValueError, TypeError)):
        return HostError("invalid_request", message, details, status=400)
    return HostError(default_code, f"{name}: {message}", details,
                     status=HTTP_STATUS.get(ErrorCode(default_code), 500) if default_code in ErrorCode._value2member_map_ else 500)


class AgentHost:
    """Wraps a ``BuyerAgent`` (real or injected) for the console API."""

    def __init__(self, agent: Any | None, *, config: ConsoleConfig, order_book: OrderBook, trust: TrustStore,
                 clock: Clock | None = None, unavailable_reason: str | None = None) -> None:
        self.agent = agent
        self.config = config
        self.order_book = order_book
        self.trust = trust
        self.clock = clock or SystemClock()
        self.unavailable_reason = unavailable_reason

    # ----------------------------------------------------------------- construction

    @classmethod
    def build(cls, config: ConsoleConfig, *, http: httpx.AsyncClient, clock: Clock, order_book: OrderBook,
              trust: TrustStore, buyer_agent: Any | None = None) -> "AgentHost":
        """Use ``buyer_agent`` if given, else construct the real ``BuyerAgent`` (if it is installed)."""
        if buyer_agent is not None:
            return cls(buyer_agent, config=config, order_book=order_book, trust=trust, clock=clock)
        module = _agent_module()
        agent_cls = getattr(module, "BuyerAgent", None) if module is not None else None
        if agent_cls is None:
            return cls(None, config=config, order_book=order_book, trust=trust, clock=clock,
                       unavailable_reason="the buyer agent (ashre.buyer.agent) is not installed")
        from ..payments.psp import PspWallet

        mirror = None
        if config.mirror_db_path:
            from ..buyer.mirror import CatalogMirror

            mirror = CatalogMirror(config.mirror_db_path, clock=clock)
        agent = agent_cls(
            registry_url=config.registry_url, http=http, payment_wallet=PspWallet(config.psp_url, http),
            payer_id=config.payer_id, clock=clock, order_book=order_book, mirror=mirror, advisor=None,
            callback_url=config.callback_url, default_method=config.default_method, max_offers=config.max_offers,
        )
        return cls(agent, config=config, order_book=order_book, trust=trust, clock=clock)

    @property
    def available(self) -> bool:
        return self.agent is not None

    def _require(self) -> Any:
        if self.agent is None:
            raise HostError("unavailable", self.unavailable_reason or "the buyer agent is not available", status=503)
        return self.agent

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
            raise _translate(exc) from exc

    def get(self, session_id: str) -> Any | None:
        """The session, or ``None`` when unknown."""
        if self.agent is None:
            return None
        try:
            return self.agent.session(session_id)
        except (KeyError, LookupError, ValueError):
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
        from .views import derive_state

        state = state_value(pick(session, "state"))
        bus = pick(session, "bus")
        history = list(bus.history) if bus is not None else []
        if any(str(getattr(e.type, "value", e.type)) in TERMINAL_TYPES for e in history):
            return derive_state(history)
        return state or derive_state(history)

    @staticmethod
    def offers_of(session: Any) -> list[dict[str, Any]]:
        from .views import session_view

        return session_view(session)["offers"]

    async def decide(self, session_id: str, *, approve: bool, offer_id: str | None) -> Any:
        """The shopper's decision. Validates state and offer first (console-ux §12.3)."""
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
            offers = {o["offer_id"]: o for o in self.offers_of(session)}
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
                err = _translate(exc, default_code="conflict")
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
            err = _translate(exc, default_code="conflict")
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
        agent = self._require()
        if self.order_book.get(order_id) is None:
            raise HostError("not_found", f"no order {order_id}", {"order_id": order_id}, status=404)
        budget: Any = query_budget
        try:
            annotation = str(inspect.signature(agent.reorder).parameters["query_budget"].annotation)
        except (KeyError, TypeError, ValueError):
            annotation = ""
        if "QueryBudget" in annotation and "str" not in annotation:
            from ..buyer.wallet import QueryBudget

            budget = QueryBudget(limit=query_budget, currency=self.config.currency)
        try:
            return await _call(agent.reorder, order_id, query_budget=budget)
        except Exception as exc:  # noqa: BLE001
            raise _translate(exc) from exc

    async def submit_reorder_choices(self, session_id: str, choices: dict[str, str | None]) -> Any:
        """Forward substitution choices if the agent supports them (else ``409 conflict``)."""
        agent = self._require()
        session = self.require(session_id)
        for name in ("reorder_choices", "choose_substitutions", "choose"):
            fn = getattr(agent, name, None)
            if callable(fn):
                try:
                    await _call(fn, session_id, choices)
                except Exception as exc:  # noqa: BLE001
                    raise _translate(exc, default_code="conflict") from exc
                return session
        raise HostError("conflict", "this session is not waiting for substitution choices",
                        {"state": self.state_of(session)}, status=409)

    async def refresh_order(self, order_id: str) -> None:
        """Ask the vendor (free ``order_status``) and save the result in the order book."""
        agent = self._require()
        if self.order_book.get(order_id) is None:
            raise HostError("not_found", f"no order {order_id}", {"order_id": order_id}, status=404)
        try:
            await _call(agent.refresh_order, order_id)
        except Exception as exc:  # noqa: BLE001
            raise _translate(exc, default_code="unavailable") from exc

    # ----------------------------------------------------------------- callbacks

    async def handle_callback(self, raw: dict[str, Any]) -> dict[str, Any]:
        """Verify a vendor ``OrderCallback`` with the registry key and apply it (console-ux §12.8).

        The signature is checked on the raw object as received; only verified callbacks with a
        sequence above the last applied one change the order. Returns the response body.
        """
        vendor_id = raw.get("vendor_id")
        order_id = raw.get("order_id")
        if not isinstance(vendor_id, str) or not isinstance(order_id, str) or not isinstance(raw.get("sequence"), int):
            raise HostError("invalid_request", "callback must carry vendor_id, order_id and an integer sequence")
        from ..protocol.models import OrderCallback

        try:
            OrderCallback.model_validate(raw)
        except ValueError as exc:
            raise HostError("invalid_request", f"malformed callback: {exc}") from exc
        if self.order_book.get(order_id) is None:
            raise HostError("not_found", f"no order {order_id}", {"order_id": order_id}, status=404)
        verified = await self.trust.verify_callback(raw, vendor_id)
        if not verified.ok:
            self.order_book.apply_callback(raw, verified=False)  # kept in history, never applied
            raise HostError("unauthorized", "callback signature does not verify",
                            {"reason": verified.result.reason}, status=401)
        outcome = self.order_book.apply_callback(raw, verified=True)
        body: dict[str, Any] = {"applied": outcome.applied, "reason": outcome.reason, "order_id": order_id}
        if outcome.applied and outcome.record is not None:
            body.update(status=outcome.record.status.value, sequence=outcome.record.callback_sequence)
        return body

    # ----------------------------------------------------------------- helpers

    def offer_expired(self, offer: dict[str, Any]) -> bool:
        expires = offer.get("expires_at")
        try:
            return bool(expires) and is_past(str(expires), self.clock)
        except ValueError:
            return False
