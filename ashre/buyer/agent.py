"""The buyer agent: whole shopping sessions over the ASHRE protocol (M5 wave 2).

``BuyerAgent`` composes the wave-1 building blocks (``TrustStore``, ``VendorSession``,
``BuyerWallet``, ``rank_candidates``, ``OrderBook``, ``CatalogMirror``) into a session state
machine that a host (the console, the CLI, a test) drives::

    agent = BuyerAgent(registry_url="http://registry.test", http=http, payment_wallet=PspWallet(psp, http),
                       payer_id="shopper-aino", clock=clock, callback_url="http://console.test/api/callbacks/orders")
    session = await agent.start(ShoppingRequest(text="waterproof rain jacket under €200", shipping=address,
                                                query_budget="0.50"))
    async for event in session.bus.subscribe(): ...      # live timeline (SSE in the console)
    session = await agent.wait(session.id)                # returns at awaiting_approval or a terminal state
    await agent.decide(session.id, approve=True, offer_id=session.offers[0].offer_id)
    session = await agent.wait(session.id)                # completed: session.order holds the verified receipt

**State machine** (PLAN §6 M5)::

    discovering → connecting → paying_access → searching → quoting → awaiting_approval → purchasing
        → completed | failed | cancelled

A re-quote (the approved quote expired, or the vendor refunded a checkout) goes back through
``quoting`` to ``awaiting_approval``. Every step publishes an ``AgentEvent`` with a one-sentence
``summary``, the acting party as ``actor`` and the ``data`` payload of console-ux §10.3 (plus
``state``, and ``wire_seqs`` naming the ``wire`` events the step caused). Every MCP exchange is a
``wire`` event, with bearer tokens and payment references masked.

**Guarantees** (each has a test):

* no order is paid without an ``Approval`` that the shopper's ``decide`` created for that exact
  signed quote (``Approval.grant(raw_quote)``); a re-quote needs a new decision;
* access fees never exceed the session's query budget (``BuyerWallet`` reserves before paying);
* vendors that are not registry-verified, or whose HTTP 402 challenge differs from their registry
  manifest (§4.13.9), are skipped without paying; the other vendors continue;
* quotes whose signature does not verify with the registry key, that pay another account than the
  manifest, or whose arithmetic is wrong are dropped and never offered;
* an unreachable vendor, or one answering malformed replies, is skipped; an expired quote is
  re-quoted (or the session fails cleanly);
* declining or cancelling ends the session with ``session.cancelled`` and nothing paid.

**A paid purchase always ends in an order, a confirmed refund, or a resumable checkout** (review R2,
PLAN §4.13 rules 18–19): transient processor failures and checkout transport failures are retried
with the same idempotency keys; a refused ``callback_url`` is retried once without it (the order is
then followed by polling, ``OrderRecord.callbacks == "off"``); a vendor's ``refunded: true`` is
confirmed with the payment processor before anyone is told; ``refund_pending`` is its own outcome;
when the checkout still cannot complete the session fails with ``checkout_incomplete``, keeps the
payment, and ``resume_checkout(session_id)`` finishes it later (vendors also refund payments no
order claims after the quote expires). ``aclose`` lets a purchase in flight finish.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal, TypeVar

import httpx
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from ..mcp.client import PaymentRequired, WireRecord
from ..payments.base import PaymentWallet
from ..protocol import money
from ..protocol.canonical import canonical_json
from ..protocol.clock import Clock, SystemClock, is_past, utc_iso
from ..protocol.ids import new_id
from ..protocol.models import (
    PaymentChallenge,
    PaymentIntent,
    PaymentMethod,
    Product,
    ProductStatus,
    ProductSummary,
    Quote,
    QuoteItem,
    Reservation,
    ShippingAddress,
    VendorRecord,
    VendorStatus,
)
from .events import (
    ACTOR_BUYER,
    ACTOR_PSP,
    ACTOR_REGISTRY,
    ACTOR_SHOPPER,
    TERMINAL_STATES,
    AgentEvent,
    AgentEventType,
    EventBus,
    SessionState,
)
from .intent import ShoppingIntent, intent_to_search_args, parse_intent, stem
from .mirror import CatalogMirror
from .orders import CallbackOutcome, OrderBook, OrderRecord, ReorderLine
from .ranking import Candidate, ScoreBreakdown, ScoredCandidate, category_matches, keyword_overlap, rank_candidates
from .trust import RegistryUnavailable, TrustStore, UntrustedVendor, VerificationResult
from .vendor_session import (
    AccessError,
    AccessOutcome,
    ChallengeMismatch,
    PlacedOrder,
    QuoteRejected,
    SignedQuote,
    VendorSession,
    VendorSessionError,
    VendorToolError,
    VendorUnavailable,
)
from .wallet import (
    Approval,
    ApprovalRequired,
    BudgetExceeded,
    BuyerWallet,
    InvalidQuote,
    MethodNotAccepted,
    PaymentFailed,
    PaymentProcessorError,
    QueryBudget,
    QuoteExpired,
    UnverifiedQuote,
    WalletError,
)

log = logging.getLogger("ashre.buyer.agent")

T = TypeVar("T")
E = AgentEventType
S = SessionState

FLOW: tuple[SessionState, ...] = (S.DISCOVERING, S.CONNECTING, S.PAYING_ACCESS, S.SEARCHING, S.QUOTING,
                                  S.AWAITING_APPROVAL, S.PURCHASING)
"""Non-terminal states in order; the session only moves forward except during a re-quote."""

ACCESS_METHOD: PaymentMethod = "card"
"""Access fees (HTTP 402) are always paid by card: they must settle instantly to be redeemed."""

MAX_SUCCESSOR_HOPS = 5


# =================================================================== errors (mapped to HTTP by the console)


class BuyerAgentError(Exception):
    """Base class for errors the agent raises to its host. ``code`` is an ASHRE-style error code."""

    code = "invalid_request"


class SessionNotFound(BuyerAgentError, LookupError):
    """No session with this id (console: 404 ``not_found``)."""

    code = "not_found"


class OrderNotFound(BuyerAgentError, LookupError):
    """No stored order with this id (console: 404 ``not_found``)."""

    code = "not_found"


class OfferNotFound(BuyerAgentError, LookupError):
    """The session has no offer with this id (console: 400 ``invalid_request``)."""

    code = "invalid_request"


class SessionStateError(BuyerAgentError):
    """The session is not in a state that allows this action (console: 409 ``conflict``)."""

    code = "conflict"

    def __init__(self, session: "BuyerSession", action: str) -> None:
        super().__init__(f"cannot {action} session {session.id}: it is {session.state.value}")
        self.session_id = session.id
        self.state = session.state
        self.action = action


class OfferExpired(BuyerAgentError):
    """The approved offer's quote expired before approval (console: 409 ``quote_expired``).

    Nothing was paid. The session stays in the approval loop: the agent asks the vendor for a fresh
    quote and publishes a new ``approval.required`` with a new ``offer_id``.
    """

    code = "quote_expired"

    def __init__(self, session_id: str, offer: "Offer") -> None:
        super().__init__(f"offer {offer.offer_id} expired at {offer.expires_at}; a fresh quote is being requested")
        self.session_id = session_id
        self.offer_id = offer.offer_id
        self.expires_at = offer.expires_at


# =================================================================== public models


def hint(value: str | None) -> str | None:
    """A display-safe hint of a token or reference (``pi_…3f2a``), never the full value."""
    if not value:
        return None
    return f"{value[:3]}…{value[-4:]}" if len(value) > 10 else "…"


class ShoppingRequest(BaseModel):
    """What the shopper asked for, with the limits they approved when starting the session.

    ``ships_to`` defaults to ``shipping.country`` and must equal it: checkout ships to the quote's
    country (PLAN §4.13.2). ``method`` is the payment method for the **order** (the agent's default
    when omitted); access fees are always paid by card. ``query_budget`` accepts ``"0.50"`` or a
    ``QueryBudget``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(min_length=1, max_length=1000)
    shipping: ShippingAddress
    query_budget: QueryBudget
    ships_to: str | None = None
    method: PaymentMethod | None = None
    max_offers: int | None = Field(default=None, ge=1, le=10)

    @field_validator("query_budget", mode="before")
    @classmethod
    def _budget(cls, v: Any) -> Any:
        if isinstance(v, (QueryBudget, Mapping)):
            return v
        return QueryBudget(limit=v)

    @field_validator("ships_to", mode="before")
    @classmethod
    def _ships_to(cls, v: Any) -> Any:
        if v is None:
            return None
        code = str(v).strip().upper()
        if not re.fullmatch(r"[A-Z]{2}", code):
            raise ValueError("ships_to must be an ISO 3166-1 alpha-2 code")
        return code

    @model_validator(mode="after")
    def _destination(self) -> "ShoppingRequest":
        if self.ships_to is not None and self.ships_to != self.shipping.country:
            raise ValueError(f"ships_to {self.ships_to} must equal the shipping address country "
                             f"{self.shipping.country} (checkout ships to the quote's country)")
        return self

    @property
    def destination(self) -> str:
        """The ISO country every quote is requested for."""
        return self.ships_to or self.shipping.country


class ProductRef(BaseModel):
    """A product named in a reorder plan."""

    sku: str
    name: str
    unit_price: str
    currency: str = "EUR"


class Substitution(BaseModel):
    """How one line of a past order is fulfilled in a reorder (shape of console-ux §12.5).

    ``kind``: ``same`` (the SKU is still purchasable), ``successor`` (resolved through
    ``replaced_by``, at most 5 hops), ``alternatives`` (no successor: up to 3 similar products from
    the vendor's search, same category; on an ``Offer`` ``replacement`` is the alternative that
    offer quotes) or ``unavailable`` (nothing to offer). ``notice`` is the vendor's
    ``lifecycle_note`` (or its deprecation notice); ``price_change`` compares the new unit price with
    what the shopper paid last time.
    """

    sku: str
    name: str
    quantity: int
    kind: Literal["same", "successor", "alternatives", "unavailable"]
    status: str
    previous_unit_price: str
    replacement: ProductRef | None = None
    alternatives: list[ProductRef] = Field(default_factory=list)
    notice: str | None = None
    sunset_at: str | None = None
    chain: list[str] = Field(default_factory=list)
    price_change: str | None = None
    summary: str = ""

    @property
    def original_sku(self) -> str:
        return self.sku

    @property
    def successor_sku(self) -> str | None:
        return self.replacement.sku if self.replacement else None


class ShopLink(BaseModel):
    """A product from a catalog-profile shop (listing level 1, v0.3 draft): the shopper buys on the merchant's
    own webshop. The price is indicative (not signed, not price-locked); the agent never pays these."""

    vendor_id: str
    vendor_name: str
    operator: str | None = None
    homepage: str | None = None
    sku: str
    name: str
    price: str
    currency: str
    in_stock: bool
    url: str
    rank: int
    score: float | None = None
    explanation: str = ""

    def public_dict(self) -> dict[str, Any]:
        return {**self.model_dump(mode="json"), "kind": "shop_link", "price_is_indicative": True}


class Offer(BaseModel):
    """One verified, price-locked offer awaiting the shopper's decision.

    ``offer_id`` equals the quote id. ``raw_quote`` is the signed quote exactly as received (what
    the signature covers and what ``Approval.grant`` binds); ``quote`` is its parsed model.
    """

    offer_id: str
    vendor_id: str
    vendor_name: str
    verified: bool
    product: dict[str, Any]
    quantity: int
    quote: Quote
    raw_quote: dict[str, Any]
    signature_verified: bool
    signature_kid: str | None = None
    expires_at: str
    rank: int
    score: float | None = None
    breakdown: ScoreBreakdown | None = None
    explanation: str = ""
    substitution: Substitution | None = None
    substitutions: list[Substitution] = Field(default_factory=list)
    recommended: bool = False
    _verification: Any = PrivateAttr(default=None)

    @property
    def verification(self) -> Any:
        """The ``TrustStore.verify_quote`` result this offer passed (what ``Approval.grant`` requires)."""
        return self._verification

    @property
    def quote_id(self) -> str:
        return self.quote.quote_id

    @property
    def total(self) -> str:
        return self.quote.total

    @property
    def currency(self) -> str:
        return self.quote.currency

    @property
    def title(self) -> str:
        lines = self.quote.lines
        first = lines[0].name if lines else str(self.product.get("name", ""))
        return first if len(lines) <= 1 else f"{first} and {len(lines) - 1} more"

    def public_dict(self) -> dict[str, Any]:
        """JSON-safe view for the console (console-ux §12.3 ``Offer`` plus the brief's fields)."""
        q = self.quote
        return _jsonable({
            "offer_id": self.offer_id, "quote_id": q.quote_id, "vendor_id": self.vendor_id,
            "vendor_name": self.vendor_name, "vendor_verified": self.verified, "verified": self.verified,
            "signature": {"verified": self.signature_verified, "kid": self.signature_kid, "reason": None},
            "signature_verified": self.signature_verified, "quote": self.raw_quote, "title": self.title,
            "product": self.product, "quantity": self.quantity, "lines": q.lines, "subtotal": q.subtotal,
            "discount": q.discount, "shipping": q.shipping, "total": q.total, "currency": q.currency,
            "expires_at": self.expires_at, "rank": self.rank, "recommended": self.recommended,
            "score": None if self.score is None else {
                "total": self.score, "reasons": self.breakdown.reasons if self.breakdown else []},
            "breakdown": self.breakdown, "explanation": self.explanation, "substitution": self.substitution,
            "substitutions": self.substitutions,
        })


@dataclass
class CallbackResult:
    """What ``process_callback`` did with one vendor callback (console-ux §12.8)."""

    applied: bool
    reason: str
    verified: bool
    known_order: bool
    order: OrderRecord | None = None

    @property
    def order_id(self) -> str | None:
        return self.order.order_id if self.order else None


# =================================================================== internals


def _jsonable(value: Any) -> Any:
    import json

    return json.loads(canonical_json(value))


_SECRET_KEYS = frozenset({"access_token", "order_token", "payment_reference"})


def _mask_refs(obj: Any) -> Any:
    """Mask bearer tokens and payment references anywhere in a wire payload (console-ux §12.1).

    ``McpClient`` redacts tokens in ``structuredContent`` but not in the ``content[].text`` copy of
    the same JSON, so embedded JSON strings are parsed and scrubbed too.
    """
    if isinstance(obj, dict):
        return {k: (hint(v) if k in _SECRET_KEYS and isinstance(v, str) and "…" not in v else _mask_refs(v))
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_refs(v) for v in obj]
    if isinstance(obj, str) and obj[:1] in ("{", "[") and any(k in obj for k in _SECRET_KEYS):
        import json

        try:
            return json.dumps(_mask_refs(json.loads(obj)), ensure_ascii=False)
        except ValueError:
            return obj
    return obj


_PAYMENT_REF_RE = re.compile(r"\bpi_[0-9a-f]{24}\b")


def _scrub(value: Any) -> Any:
    """Mask full payment references in human text and event data (R2-17); hints pass unchanged."""
    if isinstance(value, str):
        return _PAYMENT_REF_RE.sub(lambda m: hint(m.group(0)) or "…", value) if "pi_" in value else value
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def _cap(payload: Any, limit: int) -> Any:
    """A wire payload, or a short preview when its JSON exceeds ``limit`` bytes (R2-15)."""
    import json

    if payload is None or limit <= 0:
        return payload
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text) <= limit:
        return payload
    return {"truncated": True, "bytes": len(text), "preview": text[:min(2048, limit)]}


def _fmt(amount: Decimal | str) -> str:
    return money.format_amount(Decimal(str(amount)))


def _signed(diff: Decimal) -> str:
    return f"{'+' if diff >= 0 else '-'}{money.format_amount(abs(diff))}"


def _words(text: str) -> set[str]:
    return {stem(w) for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1}


@dataclass(eq=False)
class _Visit:
    """One vendor the session talks to."""

    record: VendorRecord
    session: VendorSession
    results: list[ProductSummary] = field(default_factory=list)
    announced: bool = False

    @property
    def vendor_id(self) -> str:
        return self.record.vendor_id

    @property
    def name(self) -> str:
        return self.record.manifest.name


@dataclass
class _Decision:
    action: Literal["approve", "declined", "cancelled", "requote"]
    offer: "Offer | None" = None
    approval: Approval | None = None


@dataclass
class _PendingCheckout:
    """A paid (or possibly paid) order whose checkout has not completed yet (R2-03, §4.13.19)."""

    vendor_id: str
    offer: "Offer"
    approval: Approval
    reservation_id: str | None
    idempotency_key: str
    callback_url: str | None
    payment_reference: str | None = None
    method: PaymentMethod = "card"
    callbacks: dict[str, Any] = field(default_factory=lambda: {"status": "on"})


@dataclass
class _LinePlan:
    sub: Substitution
    product: dict[str, Any] | None = None
    alternatives: list[ProductSummary] = field(default_factory=list)


class _Failure(Exception):
    def __init__(self, code: str, message: str, **data: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class _Cancelled(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Skip(Exception):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


def _summary_dict(p: Product | ProductSummary) -> dict[str, Any]:
    """A ``ProductSummary``-shaped dict for an offer's ``product``."""
    if isinstance(p, ProductSummary):
        return p.model_dump(mode="json")
    return {
        "sku": p.sku, "name": p.name, "category": p.category, "brand": p.brand, "price": p.price,
        "currency": p.currency, "status": p.status.value, "in_stock": p.in_stock, "available": p.available,
        "replaced_by": p.replaced_by, "summary": (p.description or "")[:200], "tags": p.tags,
        "attributes": p.attributes,
    }


# =================================================================== session


@dataclass(eq=False)
class BuyerSession:
    """One shopping (or reorder) session. Read it freely; change it only through ``BuyerAgent``.

    ``snapshot()`` is the JSON-safe view for the console; it never contains access tokens or order
    tokens (payment references appear only as hints, except inside the stored order record).
    """

    id: str
    request: ShoppingRequest
    bus: EventBus
    wallet: BuyerWallet
    created_at: str
    updated_at: str
    method: PaymentMethod
    max_offers: int
    state: SessionState = SessionState.DISCOVERING
    intent: ShoppingIntent | None = None
    offers: list[Offer] = field(default_factory=list)
    shop_links: list[ShopLink] = field(default_factory=list)
    """Catalog-profile results: buy on the merchant's webshop (never paid by the agent)."""
    order: OrderRecord | None = None
    error: str | None = None
    error_code: str | None = None
    mode: Literal["shop", "reorder"] = "shop"
    reorder_of: str | None = None
    plan: list[Substitution] = field(default_factory=list)
    """Reorders: how each line of the past order is fulfilled (console-ux §12.5)."""
    explanation: str | None = None
    intent_source: str = "rules"
    decision: dict[str, Any] | None = None
    vendors: dict[str, dict[str, Any]] = field(default_factory=dict)
    """Per vendor: ``{vendor_id, name, verified, status, access_paid, results, skip_reason}``."""
    skipped: list[dict[str, Any]] = field(default_factory=list)
    _visits: dict[str, _Visit] = field(default_factory=dict, init=False, repr=False)
    _task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _decision: asyncio.Future[_Decision] | None = field(default=None, init=False, repr=False)
    _idle: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    _cancel: str | None = field(default=None, init=False, repr=False)
    _requotes: int = field(default=0, init=False, repr=False)
    _wire: dict[str, list[int]] = field(default_factory=dict, init=False, repr=False)
    _pending: _PendingCheckout | None = field(default=None, init=False, repr=False)
    _resuming: bool = field(default=False, init=False, repr=False)
    resumed_at: str | None = None
    """Set when ``BuyerAgent.resume_checkout`` completed a checkout after the session had failed."""

    @property
    def pending_checkout(self) -> dict[str, Any] | None:
        """A payment whose checkout can still be finished with ``resume_checkout`` (no secrets)."""
        p = self._pending
        if p is None:
            return None
        return {"vendor_id": p.vendor_id, "quote_id": p.offer.quote_id, "offer_id": p.offer.offer_id,
                "total": p.offer.total, "currency": p.offer.currency, "method": p.method,
                "payment_reference_hint": hint(p.payment_reference), "payment_confirmed": p.payment_reference is not None,
                "callbacks": p.callbacks}

    @property
    def terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def ships_to(self) -> str:
        return self.request.destination

    @property
    def access_spent(self) -> Decimal:
        return self.wallet.access_spent

    @property
    def events(self) -> list[AgentEvent]:
        return self.bus.history

    def offer(self, offer_id: str) -> Offer:
        """The offer with ``offer_id``; raises ``OfferNotFound``."""
        for o in self.offers:
            if o.offer_id == offer_id:
                return o
        raise OfferNotFound(f"session {self.id} has no offer {offer_id!r}")

    def snapshot(self) -> dict[str, Any]:
        """JSON-safe state for the console (console-ux §12.3 ``Session`` plus extras)."""
        budget = self.wallet.budget
        payments = []
        for entry in self.wallet.ledger.entries:
            e = entry.model_dump(mode="json")
            e["payment_reference_hint"] = hint(e.pop("payment_reference"))
            payments.append(e)
        return _jsonable({
            "session_id": self.id, "id": self.id, "state": self.state.value, "terminal": self.terminal,
            "mode": self.mode, "reorder_of": self.reorder_of, "intent": self.request.text,
            "parsed_intent": self.intent, "intent_source": self.intent_source, "ships_to": self.ships_to,
            "shipping": self.request.shipping, "method": self.method, "max_offers": self.max_offers,
            "query_budget": {"limit": budget.limit, "currency": budget.currency},
            "spent": {"access": _fmt(self.wallet.access_spent), "orders": _fmt(self.wallet.ledger.total("order")),
                      "remaining": _fmt(self.wallet.remaining), "currency": budget.currency},
            "payments": payments, "created_at": self.created_at, "updated_at": self.updated_at,
            "last_seq": self.bus.last_seq, "vendors": list(self.vendors.values()), "skipped": self.skipped,
            "offers": [o.public_dict() for o in self.offers],
            "shop_links": [link.public_dict() for link in self.shop_links],
            "recommended_offer_id": self.offers[0].offer_id if self.offers else None,
            "explanation": self.explanation, "plan": self.plan, "decision": self.decision,
            "order_id": self.order.order_id if self.order else None,
            "order": self.order.public_dict() if self.order else None,
            "error": {"code": self.error_code, "message": self.error} if self.error else None,
            "pending_checkout": self.pending_checkout, "resumed_at": self.resumed_at,
        })


# =================================================================== agent


class BuyerAgent:
    """Runs buyer sessions for one payer. All methods must be called from the same event loop.

    ``payment_wallet`` is the buyer-side ``PaymentWallet`` (``PspWallet``, ``StripeWallet`` or the
    in-memory ledger's wallet). ``order_book`` and ``mirror`` default to in-memory stores.
    ``callback_url`` is sent with every checkout so vendors can push signed status callbacks; route
    them to ``process_callback``. ``advisor`` is an optional ``ClaudeAdvisor`` (intent parsing and
    offer explanation only; it never decides anything that moves money).
    """

    def __init__(
        self,
        *,
        registry_url: str,
        http: httpx.AsyncClient,
        payment_wallet: PaymentWallet,
        payer_id: str,
        clock: Clock | None = None,
        order_book: OrderBook | None = None,
        mirror: CatalogMirror | None = None,
        advisor: Any = None,
        callback_url: str | None = None,
        default_method: PaymentMethod = "card",
        max_offers: int = 3,
        max_vendors: int = 20,
        max_requotes: int = 2,
        max_sessions: int = 200,
        checkout_retries: int = 2,
        access_renew_margin_seconds: float = 120,
        max_wire_bytes: int = 16_384,
    ) -> None:
        """``max_sessions``: finished sessions kept in memory (the order book persists orders).
        ``checkout_retries``: transport/``unavailable`` checkout failures retried with the same
        idempotency key. ``access_renew_margin_seconds``: renew an access token that would expire
        during a purchase. ``max_wire_bytes``: larger wire payloads are stored as a preview."""
        self.max_sessions = max(1, max_sessions)
        self.checkout_retries = max(0, checkout_retries)
        self.access_renew_margin_seconds = access_renew_margin_seconds
        self.max_wire_bytes = max_wire_bytes
        self.clock = clock or SystemClock()
        self.http = http
        self.payment_wallet = payment_wallet
        self.payer_id = payer_id
        self.trust = TrustStore(registry_url, http, clock=self.clock)
        self.order_book = order_book or OrderBook(clock=self.clock)
        self.mirror = mirror
        self.advisor = advisor
        self.callback_url = callback_url
        self.default_method: PaymentMethod = default_method
        self.max_offers = max_offers
        self.max_vendors = max_vendors
        self.max_requotes = max_requotes
        self._sessions: dict[str, BuyerSession] = {}

    # ================================================================= public API

    async def start(self, request: ShoppingRequest | Mapping[str, Any]) -> BuyerSession:
        """Start a shopping session in the background and return it at once (state ``discovering``)."""
        req = request if isinstance(request, ShoppingRequest) else ShoppingRequest.model_validate(request)
        session = self._new_session(req)
        session._task = asyncio.create_task(self._run(session, self._shop), name=f"buyer-{session.id}")
        return session

    def session(self, session_id: str) -> BuyerSession:
        """The session with this id; raises ``SessionNotFound``."""
        try:
            return self._sessions[session_id]
        except KeyError:
            raise SessionNotFound(f"no session {session_id!r}") from None

    def sessions(self) -> list[BuyerSession]:
        """All sessions of this agent, newest first."""
        return sorted(self._sessions.values(), key=lambda s: (s.created_at, s.id), reverse=True)

    async def decide(self, session_id: str, *, approve: bool, offer_id: str | None = None) -> BuyerSession:
        """Record the shopper's decision.

        ``approve=True`` approves ``offer_id`` (the recommended offer when omitted) and returns as
        soon as the purchase starts (state ``purchasing``); this is the **only** place an
        ``Approval`` is created. Raises ``SessionStateError`` unless the session is awaiting
        approval, ``OfferNotFound`` for an unknown offer, and ``OfferExpired`` when the offer's quote
        already expired (nothing is paid; the agent re-quotes and asks again).

        ``approve=False`` declines: allowed in any state before ``purchasing``; returns once the
        session has ended ``cancelled`` (``approval.declined`` then ``session.cancelled``).
        """
        s = self.session(session_id)
        if not approve:
            return await self._stop(s, "declined", offer_id)
        if s.state != S.AWAITING_APPROVAL or s._decision is None or s._decision.done() or s._cancel:
            raise SessionStateError(s, "approve")
        offer = s.offer(offer_id) if offer_id is not None else s.offers[0]
        s._idle.clear()
        if is_past(offer.expires_at, self.clock):
            s._decision.set_result(_Decision("requote", offer))
            raise OfferExpired(s.id, offer)
        approval = Approval.grant(offer.raw_quote, clock=self.clock, verified=offer.verification)
        s.decision = {"approve": True, "offer_id": offer.offer_id, "at": self._now()}
        self._set(s, S.PURCHASING)
        self._emit(s, E.APPROVAL_GRANTED, ACTOR_SHOPPER,
                   f"Shopper approved {offer.title} from {offer.vendor_name} for {offer.total} {offer.currency}.",
                   offer_id=offer.offer_id, vendor_id=offer.vendor_id, quote_id=offer.quote_id, total=offer.total,
                   currency=offer.currency, approved_by=approval.approved_by, quote_digest=approval.quote_digest)
        s._decision.set_result(_Decision("approve", offer, approval))
        return s

    async def cancel(self, session_id: str) -> BuyerSession:
        """Cancel a session before ``purchasing``; returns once it has ended ``cancelled``.

        Raises ``SessionStateError`` once a purchase is in progress or the session already ended.
        """
        return await self._stop(self.session(session_id), "cancelled", None)

    async def wait(self, session_id: str, timeout: float | None = None) -> BuyerSession:
        """Wait until the session needs the shopper (``awaiting_approval``) or has ended.

        ``timeout`` (seconds) raises ``TimeoutError`` when exceeded.
        """
        s = self.session(session_id)
        if timeout is None:
            await s._idle.wait()
        else:
            await asyncio.wait_for(s._idle.wait(), timeout)
        return s

    async def reorder(self, order_id: str, *, query_budget: QueryBudget | str, method: PaymentMethod | None = None
                      ) -> BuyerSession:
        """Start a reorder session for a stored order (same vendor, same quantities, same address).

        Each line is looked up again (mirror delta sync when a mirror is configured, else
        ``get_product``): purchasable SKUs are reordered as they are, deprecated or discontinued ones
        with a successor are replaced by it (``Substitution`` with notice and price change), and
        lines without a successor get up to 3 alternatives from the vendor's search, one offer each.
        Then the normal quote → approval → purchase path follows. Raises ``OrderNotFound``.
        """
        record = self.order_book.get(order_id)
        if record is None:
            raise OrderNotFound(f"no order {order_id!r}")
        req = ShoppingRequest(text=f"Reorder of {order_id}", shipping=record.order.shipping_address,
                              query_budget=query_budget, method=method, max_offers=self.max_offers)
        session = self._new_session(req, mode="reorder", reorder_of=order_id)
        session._task = asyncio.create_task(self._run(session, self._reorder), name=f"buyer-{session.id}")
        return session

    async def resume_checkout(self, session_id: str) -> BuyerSession:
        """Finish a checkout that failed after the order payment (error code ``checkout_incomplete``).

        Re-uses the stored payment reference and the **same** idempotency key, so it can never pay twice
        or create a second order; if the payment outcome was unknown, ``pay_order`` replays the same
        payment key first. On success the session becomes ``completed`` with its verified order (the
        event stream already ended, so no new events are published: read the session or the order
        book). On failure the session stays ``failed`` with an updated ``error``. Raises
        ``SessionStateError`` when there is nothing to resume.
        """
        s = self.session(session_id)
        p = s._pending
        if p is None or s.state != S.FAILED or s._resuming:
            raise SessionStateError(s, "resume the checkout of")
        v = s._visits.get(p.vendor_id)
        if v is None:
            raise SessionStateError(s, "resume the checkout of")
        s._resuming = True
        try:
            if p.payment_reference is None:
                payment = await self._pay(s, v, p)
                status = payment.status.value
            else:
                status = "succeeded"
            s.state, s.error, s.error_code = S.PURCHASING, None, None
            await self._complete_checkout(s, v, p, status, allow_requote=False)
            s.resumed_at = self._now()
        except _Failure as f:
            s.state, s.error, s.error_code = S.FAILED, _scrub(f.message), f.code
        except (WalletError, VendorSessionError, PaymentRequired) as exc:
            s.state, s.error_code = S.FAILED, "checkout_incomplete"
            s.error = _scrub(f"Resuming the checkout failed again ({exc}); the payment stays unclaimed until it "
                             f"completes or the vendor refunds it after the quote expires.")
        finally:
            s._resuming = False
            s.updated_at = self._now()
            s._idle.set()
        return s

    async def refresh_order(self, order_id: str) -> OrderRecord:
        """Poll the vendor's free ``order_status`` with the stored order token and save the result.

        This is how a ``pending_payment`` order (bank transfer) becomes ``confirmed`` with its signed
        receipt once the PSP settles. The receipt is verified with the registry key. Raises
        ``OrderNotFound``, ``UntrustedVendor`` (vendor no longer verified) or ``VendorSessionError``.
        """
        record = self.order_book.get(order_id)
        token = self.order_book.order_token(order_id)
        if record is None or not token:
            raise OrderNotFound(f"no order {order_id!r} with a stored order token")
        vendor = await self.trust.get_vendor(record.vendor_id)
        if not vendor.verified:
            raise UntrustedVendor(record.vendor_id)
        vs = VendorSession(vendor, self.http, clock=self.clock)
        try:
            placed = await vs.order_status(order_id, token)
        finally:
            await vs.close()
        o = record.order
        verification = await self._check_receipt(record.vendor_id, placed, quote_id=o.quote_id, total=o.total,
                                                 currency=o.currency, payment_reference=o.payment_reference)
        updated = self.order_book.save(placed.order, raw=placed.raw, receipt_verification=verification, source="poll")
        self._order_changed(updated)
        return updated

    async def process_callback(self, raw: Mapping[str, Any]) -> CallbackResult:
        """Verify a vendor's signed ``OrderCallback`` with the registry key of the order's vendor and
        apply it if it is new (sequence greater than the last applied one)."""
        if not isinstance(raw, Mapping) or not isinstance(raw.get("order_id"), str):
            return CallbackResult(False, "malformed callback", False, False)
        record = self.order_book.get(raw["order_id"])
        if record is None:
            return CallbackResult(False, "unknown order", False, False)
        verified = await self.trust.verify_callback(raw, record.vendor_id)
        outcome: CallbackOutcome = self.order_book.apply_callback(dict(raw), verified=verified.ok)
        if outcome.applied and outcome.record is not None:
            self._order_changed(outcome.record)
        reason = outcome.reason if verified.ok else f"signature not verified ({verified.result.code})"
        return CallbackResult(outcome.applied, reason, verified.ok, True, outcome.record)

    async def handle_callback(self, raw: Mapping[str, Any]) -> bool:
        """``process_callback`` reduced to "was it applied"."""
        return (await self.process_callback(raw)).applied

    def orders(self) -> list[OrderRecord]:
        """Stored orders, newest first."""
        return self.order_book.list()

    async def aclose(self) -> None:
        """Stop running sessions (they end ``failed``). A session that is **purchasing** is allowed to
        finish first, so a payment is never left without its checkout (R2-03)."""
        running = [s for s in self._sessions.values() if s._task is not None and not s._task.done()]
        purchasing = [s._task for s in running if s.state == S.PURCHASING and s._task is not None]
        for task in purchasing:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        tasks = [s._task for s in running if s._task is not None and not s._task.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        for s in self._sessions.values():
            if not s.terminal:  # cancelled before its task ever ran
                self._fail(s, _Failure("shutdown", "The buyer agent shut down before the session finished."))

    # ================================================================= session plumbing

    def _now(self) -> str:
        return utc_iso(self.clock.now())

    def _new_session(self, req: ShoppingRequest, *, mode: Literal["shop", "reorder"] = "shop",
                     reorder_of: str | None = None) -> BuyerSession:
        sid = new_id("ses")
        now = self._now()
        wallet = BuyerWallet(self.payment_wallet, req.query_budget, self.payer_id, ACCESS_METHOD, clock=self.clock,
                             trust=self.trust)
        s = BuyerSession(id=sid, request=req, bus=EventBus(sid, clock=self.clock), wallet=wallet, created_at=now,
                         updated_at=now, method=req.method or self.default_method,
                         max_offers=req.max_offers or self.max_offers, mode=mode, reorder_of=reorder_of)
        self._sessions[sid] = s
        self._evict()
        return s

    def _evict(self) -> None:
        """Forget the oldest finished sessions beyond ``max_sessions`` (R2-15). Running sessions and
        sessions waiting for a resumable checkout are kept; orders live on in the order book."""
        finished = [x for x in self._sessions.values() if x.terminal and x._pending is None]
        excess = len(self._sessions) - self.max_sessions
        for old in sorted(finished, key=lambda x: (x.updated_at, x.id))[:max(0, excess)]:
            self._sessions.pop(old.id, None)

    def _set(self, s: BuyerSession, state: SessionState) -> None:
        if not s.terminal:
            s.state = state
            s.updated_at = self._now()

    def _advance(self, s: BuyerSession, state: SessionState) -> None:
        if s.state in FLOW and FLOW.index(state) > FLOW.index(s.state):
            self._set(s, state)

    def _emit(self, s: BuyerSession, type_: AgentEventType, actor: str, summary: str, *, vendor: str | None = None,
              **data: Any) -> AgentEvent | None:
        """Publish one step. ``vendor`` attaches the wire events that vendor produced since its last step."""
        s.updated_at = self._now()
        if s.bus.closed:
            return None
        data.setdefault("state", s.state.value)
        if vendor is not None and (seqs := s._wire.pop(vendor, None)):
            data["wire_seqs"] = seqs
        return s.bus.publish(type_, actor=actor, summary=_scrub(summary), data=_scrub(data))

    def _wire_callback(self, s: BuyerSession, vendor_id: str) -> Callable[[WireRecord], None]:
        def on_wire(record: WireRecord) -> None:
            if s.bus.closed:
                return
            raw = record.to_dict()
            raw["request"] = _cap(_mask_refs(raw.get("request")), self.max_wire_bytes)
            raw["response"] = _cap(_mask_refs(raw.get("response")), self.max_wire_bytes)
            event = s.bus.publish_wire(raw, actor=vendor_id)
            s._wire.setdefault(vendor_id, []).append(event.seq)

        return on_wire

    def _checkpoint(self, s: BuyerSession) -> None:
        if s._cancel:
            raise _Cancelled(s._cancel)

    async def _stop(self, s: BuyerSession, reason: str, offer_id: str | None) -> BuyerSession:
        if s.terminal or s.state == S.PURCHASING or s._cancel:
            raise SessionStateError(s, "decline" if reason == "declined" else "cancel")
        s._cancel = reason
        s.decision = {"approve": False, "offer_id": offer_id, "reason": reason, "at": self._now()}
        s._idle.clear()
        self._emit(s, E.APPROVAL_DECLINED, ACTOR_SHOPPER,
                   "Shopper declined the offers." if reason == "declined" else "Shopper cancelled the session.",
                   offer_id=offer_id, reason=reason)
        if s._decision is not None and not s._decision.done():
            s._decision.set_result(_Decision(reason))  # type: ignore[arg-type]
        await self.wait(s.id)
        return s

    def _end(self, s: BuyerSession, state: SessionState, type_: AgentEventType, summary: str, **data: Any) -> None:
        data.setdefault("access_spent", _fmt(s.wallet.access_spent))
        s.state = state
        self._emit(s, type_, ACTOR_BUYER, summary, **data)
        s._idle.set()

    async def _run(self, s: BuyerSession, body: Callable[[BuyerSession], Awaitable[None]]) -> None:
        shutdown = False
        try:
            await body(s)
            if not s.terminal:  # a body may end the session itself (only shop links: nothing to approve)
                await self._approve_and_buy(s)
        except _Cancelled as c:
            summary = ("Session ended: the shopper declined the offers; nothing was bought." if c.reason == "declined"
                       else "Session cancelled by the shopper; nothing was bought.")
            self._end(s, S.CANCELLED, E.SESSION_CANCELLED, summary, reason=c.reason)
        except _Failure as f:
            self._fail(s, f)
        except asyncio.CancelledError:
            shutdown = True
            if not s.terminal:
                self._fail(s, _Failure("shutdown", "The buyer agent shut down before the session finished."))
            raise
        except Exception as exc:  # a bug must still end the session visibly
            log.exception("buyer session %s crashed", s.id)
            self._fail(s, _Failure("internal_error", f"Internal error in the buyer agent: {type(exc).__name__}: {exc}"))
        finally:
            s._idle.set()
            if not shutdown:
                for v in list(s._visits.values()):
                    try:
                        await v.session.close()
                    except Exception:  # best effort
                        pass

    def _fail(self, s: BuyerSession, f: _Failure) -> None:
        message = _scrub(f.message)
        s.error, s.error_code = message, f.code
        self._end(s, S.FAILED, E.SESSION_FAILED, message, error={"code": f.code, "message": message},
                  state_at_failure=s.state.value, **f.data)

    def _order_changed(self, record: OrderRecord) -> None:
        if record.session_id and (s := self._sessions.get(record.session_id)) is not None:
            s.order = record
            s.updated_at = self._now()

    # ================================================================= shop flow

    async def _parse_intent(self, s: BuyerSession) -> ShoppingIntent:
        intent: ShoppingIntent | None = None
        if self.advisor is not None:
            try:
                intent = await self.advisor.parse_intent(s.request.text)
            except Exception:  # the advisor is optional; the rules always work
                log.warning("advisor intent parsing failed", exc_info=True)
                intent = None
            if intent is not None:
                s.intent_source = "claude"
        if intent is None:
            intent = parse_intent(s.request.text, default_country=s.ships_to)
        if intent.ships_to is None:
            intent = intent.model_copy(update={"ships_to": s.ships_to})
        return intent

    def _started(self, s: BuyerSession, summary: str) -> None:
        budget = s.wallet.budget
        self._emit(s, E.SESSION_STARTED, ACTOR_SHOPPER, summary, intent=s.intent, intent_source=s.intent_source,
                   text=s.request.text, ships_to=s.ships_to, query_budget={"limit": budget.limit,
                                                                            "currency": budget.currency},
                   mode=s.mode, reorder_of=s.reorder_of, method=s.method, max_offers=s.max_offers)

    async def _shop(self, s: BuyerSession) -> None:
        s.intent = intent = await self._parse_intent(s)
        budget = s.wallet.budget
        self._started(s, f"Shopper asked for {intent.describe()} with a query budget of {budget.limit} "
                         f"{budget.currency}.")
        if intent.ships_to != s.ships_to:
            raise _Failure("destination_mismatch", f"The request asks to ship to {intent.ships_to} but the shipping "
                                                   f"address is in {s.ships_to}; nothing was searched.")
        records = await self._discover(s)
        self._checkpoint(s)
        self._advance(s, S.CONNECTING)
        outcomes = await asyncio.gather(*(self._visit(s, r) for r in records), return_exceptions=True)
        visits: list[_Visit] = []
        for record, out in zip(records, outcomes):
            if isinstance(out, _Visit):
                visits.append(out)
            elif isinstance(out, asyncio.CancelledError):
                raise out
            elif isinstance(out, Exception) and not isinstance(out, _Cancelled):
                # Only that vendor is affected: skip it and keep shopping with the others (R2-04).
                if record.vendor_id not in {x["vendor_id"] for x in s.skipped}:
                    self._skip(s, record, "error", f"{record.manifest.name} failed unexpectedly "
                                                   f"({type(out).__name__}).")
        self._checkpoint(s)
        if not visits:
            raise _Failure("no_vendors", f"None of the {len(records)} verified vendor(s) could be searched; "
                                         f"nothing was bought.", skipped=s.skipped)
        await self._shop_offers(s, visits)

    async def _discover(self, s: BuyerSession) -> list[VendorRecord]:
        try:
            records = await self.trust.discover(ships_to=s.ships_to, verified=True, limit=self.max_vendors)
        except RegistryUnavailable as exc:
            raise _Failure("registry_unavailable", f"The registry could not be reached ({exc}); nothing was searched.")
        hint_words = set(_words((s.intent.category_hint or "").replace("-", " "))) if s.intent else set()

        def relevant(r: VendorRecord) -> bool:
            return bool(hint_words & _words(" ".join(r.manifest.categories).replace("-", " ")))

        records.sort(key=lambda r: not relevant(r))  # stable: vendors carrying the category first
        names = ", ".join(r.manifest.name for r in records) or "none"
        self._emit(s, E.REGISTRY_DISCOVERED, ACTOR_REGISTRY,
                   f"Registry returned {len(records)} verified vendor(s) shipping to {s.ships_to}: {names}"
                   + ("" if names.endswith(".") else "."),
                   query={"q": None, "category": None, "ships_to": s.ships_to, "verified": True}, count=len(records),
                   vendors=[self._vendor_brief(r) for r in records])
        if not records:
            raise _Failure("no_vendors", f"No verified vendor ships to {s.ships_to}; nothing was searched.")
        return records

    @staticmethod
    def _vendor_brief(r: VendorRecord) -> dict[str, Any]:
        m = r.manifest
        return {"vendor_id": r.vendor_id, "name": m.name, "verified": r.verified, "status": r.status.value,
                "health": r.health.status if r.health else None, "mcp_endpoint": m.mcp_endpoint,
                "profile": m.profile, "operator": m.operator,
                "access": {"price": m.access.price, "currency": m.access.currency} if m.access else None,
                "categories": m.categories}

    async def _open(self, s: BuyerSession, record: VendorRecord) -> _Visit:
        """Trust-check and connect to one vendor. Raises ``_Skip`` with a console reason code."""
        vid, name = record.vendor_id, record.manifest.name
        s.vendors[vid] = {"vendor_id": vid, "name": name, "verified": record.verified, "status": "discovered",
                          "access_paid": "0.00", "results": None, "skip_reason": None}
        if not record.verified or record.status != VendorStatus.VERIFIED:
            raise _Skip("not_verified", f"{name} is not verified by the registry, so it was not contacted.")
        try:
            keys = await self.trust.keys_for(vid)
        except UntrustedVendor:
            keys = []
        except RegistryUnavailable as exc:
            raise _Skip("error", f"the registry could not confirm {name}'s key ({exc}).")
        if not keys:
            raise _Skip("not_verified", f"the registry serves no verified key for {name}, so it was not contacted.")
        accepted = record.manifest.payment.methods if record.manifest.payment else None
        if accepted is not None and s.method not in accepted:  # R1-06: never pay for access we could not use
            raise _Skip("error", f"{name} does not accept {s.method} payments for orders (it accepts "
                                 f"{', '.join(accepted)}), so it was not contacted.")
        visit = _Visit(record, VendorSession(record, self.http, on_wire=self._wire_callback(s, vid), clock=self.clock))
        visit.session.on_access = lambda outcome: self._on_access(s, visit, outcome)
        s._visits[vid] = visit
        try:
            info = await visit.session.connect()
        except VendorUnavailable as exc:
            raise _Skip("unreachable", f"{name} did not answer ({exc.message}).")
        except VendorSessionError as exc:
            raise _Skip("error", f"{name} did not complete the MCP handshake ({exc.message}).")
        s.vendors[vid]["status"] = "connected"
        server = visit.session.client.server_info
        if info.access is None:  # catalog profile
            cost = "catalog access is free; shoppers buy on the merchant's own webshop"
            access = None
        else:
            cost = f"catalog access costs {info.access.price} {info.access.currency}"
            access = {"price": info.access.price, "currency": info.access.currency}
        self._emit(s, E.VENDOR_CONNECTED, vid,
                   f"Connected to {name}: {info.catalog.product_count} products at catalog version "
                   f"{info.catalog.version}; {cost}.",
                   vendor=vid, vendor_id=vid, name=name, protocol_version=info.protocol_version,
                   server_info={"name": server.get("name"), "version": server.get("version")},
                   catalog=info.catalog, access=access, profile=info.profile, operator=info.operator)
        return visit

    def _skip(self, s: BuyerSession, record: VendorRecord, reason: str, message: str) -> None:
        vid, name = record.vendor_id, record.manifest.name
        entry = s.vendors.setdefault(vid, {"vendor_id": vid, "name": name, "verified": record.verified,
                                           "access_paid": "0.00", "results": None})
        entry.update(status="skipped", skip_reason=reason)
        s.skipped.append({"vendor_id": vid, "name": name, "reason": reason, "message": message})
        self._emit(s, E.VENDOR_SKIPPED, ACTOR_BUYER, f"Skipped {name}: {message}", vendor=vid, vendor_id=vid,
                   reason=reason, message=message)

    @staticmethod
    def _skip_reason(exc: BaseException, name: str) -> tuple[str, str]:
        if isinstance(exc, ChallengeMismatch):
            return "challenge_mismatch", (f"its HTTP 402 challenge does not match its registry manifest "
                                          f"({exc.reason}); nothing was paid.")
        if isinstance(exc, BudgetExceeded):
            return "budget_exhausted", f"its access fee does not fit the query budget ({exc}); nothing was paid."
        if isinstance(exc, PaymentFailed):
            return "error", f"the access payment failed ({exc.intent.failure_reason or exc.intent.status.value})."
        if isinstance(exc, AccessError):
            ref = hint(exc.payment.id) if exc.payment else None
            return "error", f"access was paid ({ref}) but {name} did not grant it ({exc.cause})."
        if isinstance(exc, WalletError):
            return "error", f"access could not be paid ({exc})."
        if isinstance(exc, VendorUnavailable):
            return "unreachable", f"{name} stopped answering ({exc.message})."
        if isinstance(exc, PaymentRequired):
            return "error", f"{name} still asked for payment after access was paid."
        if isinstance(exc, VendorSessionError):
            return "error", exc.message
        return "error", str(exc)

    async def _gated(self, s: BuyerSession, v: _Visit, call: Callable[[], Awaitable[T]]) -> T:
        """Run a gated call; on the first HTTP 402 announce the challenge, pay it within budget, retry.

        Later 402s (an expired token) are re-acquired inside ``VendorSession`` with the same wallet.
        """
        try:
            result = await call()
        except PaymentRequired as pr:
            if v.session.wallet is not None:
                raise
            self._checkpoint(s)
            self._announce(s, v, pr.challenge)
            await v.session.ensure_access(s.wallet, challenge=pr.challenge)
            result = await call()
        if v.session.wallet is None:
            v.session.wallet = s.wallet  # free vendor: still re-acquire through this budget if it starts charging
        return result

    def _announce(self, s: BuyerSession, v: _Visit, challenge: PaymentChallenge) -> None:
        mismatch = v.session.challenge_mismatch(challenge)
        m = v.record.manifest
        fields = [name for name, bad in (
            ("vendor_id", challenge.vendor_id != v.vendor_id),
            ("price", Decimal(challenge.price) != Decimal(m.access.price)),
            ("currency", challenge.currency != m.access.currency),
            ("pay_to.account_id", challenge.pay_to.account_id != m.payment.account_id)) if bad]
        self._advance(s, S.PAYING_ACCESS)
        s.vendors[v.vendor_id]["status"] = "paying"
        tail = "." if mismatch is None else f", which does not match its registry terms ({mismatch})."
        self._emit(s, E.VENDOR_PAYMENT_REQUIRED, v.vendor_id,
                   f"{v.name} asks {challenge.price} {challenge.currency} for catalog access (HTTP 402){tail}",
                   vendor=v.vendor_id, vendor_id=v.vendor_id, challenge=challenge, matches_registry=mismatch is None,
                   mismatched=fields, budget_remaining=_fmt(s.wallet.remaining))
        v.announced = True

    def _on_access(self, s: BuyerSession, v: _Visit, outcome: AccessOutcome) -> None:
        if s.bus.closed:
            return
        if not v.announced and outcome.challenge is not None:
            self._announce(s, v, outcome.challenge)
        v.announced = False
        if outcome.status != "paid" or outcome.payment is None or outcome.grant is None:
            return
        pay, grant = outcome.payment, outcome.grant
        amount = money.from_minor(pay.amount_minor, pay.currency)
        entry = s.vendors[v.vendor_id]
        entry["access_paid"] = _fmt(Decimal(entry.get("access_paid") or "0") + amount)
        self._emit(s, E.PAYMENT_ACCESS_PAID, ACTOR_PSP,
                   f"Paid {_fmt(amount)} {pay.currency} by {pay.method} for {v.name} catalog access; "
                   f"{_fmt(s.wallet.remaining)} {s.wallet.budget.currency} of the query budget is left.",
                   vendor_id=v.vendor_id, amount=_fmt(amount), currency=pay.currency, method=pay.method,
                   status=pay.status.value, payment_reference_hint=hint(pay.id),
                   budget_spent=_fmt(s.wallet.access_spent), budget_remaining=_fmt(s.wallet.remaining),
                   reacquired=outcome.reacquired)
        self._emit(s, E.VENDOR_ACCESS_GRANTED, v.vendor_id,
                   f"{v.name} granted catalog access until {grant.expires_at}.", vendor=v.vendor_id,
                   vendor_id=v.vendor_id, payer_id=grant.payer_id, expires_at=grant.expires_at,
                   token_hint=hint(grant.access_token))

    @staticmethod
    def search_query(intent: ShoppingIntent) -> str:
        """The vendor search text: the intent's keywords plus unit terms the parser lifted into
        attributes (``10k ohm``, ``20000mah``), so vendor full-text search can rank on them."""
        extra: list[str] = []
        attrs = intent.attributes
        try:
            if "resistance_ohm" in attrs:
                ohm = Decimal(str(attrs["resistance_ohm"]))
                for scale, suffix in ((Decimal(1_000_000), "m"), (Decimal(1000), "k"), (Decimal(1), "")):
                    if ohm >= scale:
                        extra.append(f"{format((ohm / scale).normalize(), 'f')}{suffix} ohm")
                        break
            if "capacity_mah" in attrs:
                extra.append(f"{int(Decimal(str(attrs['capacity_mah'])))}mah")
            if "capacitance_uf" in attrs:
                extra.append(f"{format(Decimal(str(attrs['capacitance_uf'])).normalize(), 'f')}uf")
        except (ArithmeticError, ValueError):
            pass
        terms = [intent.query] + [t for t in extra if t not in intent.query]
        return " ".join(t for t in terms if t).strip()[:200]

    async def _visit(self, s: BuyerSession, record: VendorRecord) -> _Visit | None:
        """Connect, pay access (402) and search one vendor. Any failure skips only this vendor."""
        assert s.intent is not None
        visit: _Visit | None = None
        try:
            visit = await self._open(s, record)
            args = intent_to_search_args(s.intent, currency=visit.session.currency)
            query = self.search_query(s.intent)
            if query:
                args["query"] = query
            result = await self._gated(s, visit, lambda: visit.session.search(args))
        except _Skip as sk:
            self._skip(s, record, sk.reason, sk.message)
            return None
        except _Cancelled:
            return None
        except (VendorSessionError, WalletError, PaymentRequired) as exc:
            self._skip(s, record, *self._skip_reason(exc, record.manifest.name))
            return None
        except Exception as exc:  # one vendor's malformed reply never ends the session (R2-04)
            log.warning("vendor %s misbehaved: %s", record.vendor_id, exc, exc_info=True)
            self._skip(s, record, "error", f"{record.manifest.name} sent a reply that does not follow the protocol "
                                           f"({type(exc).__name__}).")
            return None
        vid, name = visit.vendor_id, visit.name
        s.vendors[vid].update(status="searching", results=result.total)
        self._advance(s, S.SEARCHING)
        shown = result.results[:10]
        self._emit(s, E.VENDOR_SEARCH_RESULTS, vid,
                   f"{name} returned {result.total} match(es) for “{args.get('query', '')}”"
                   + (f"; best: {result.results[0].name} at {result.results[0].price} {result.results[0].currency}."
                      if result.results else "."),
                   vendor=vid, vendor_id=vid, query=args, total=result.total, catalog_version=result.catalog_version,
                   results=shown)
        if not result.results:
            self._skip(s, record, "no_results", f"{name} has nothing matching “{args.get('query', '')}”.")
            return None
        visit.results = result.results
        return visit

    async def _explain(self, intent: ShoppingIntent, ranked: list[ScoredCandidate]) -> str | None:
        if self.advisor is None:
            return None
        try:
            return await self.advisor.explain(intent, ranked)
        except Exception:
            log.warning("advisor explanation failed", exc_info=True)
            return None

    async def _shop_offers(self, s: BuyerSession, visits: list[_Visit]) -> None:
        intent = s.intent
        assert intent is not None
        self._set(s, S.QUOTING)
        candidates = [Candidate(vendor_id=v.vendor_id, vendor_name=v.name, verified=v.record.verified, product=p,
                                quantity=intent.quantity)
                      for v in visits for p in v.results if p.available >= intent.quantity]
        # A vendor's best hit is not necessarily relevant (a "waterproof" temperature probe for a rain
        # jacket): keep hits in the asked category or matching at least half the keywords, if any do.
        relevant = [c for c in candidates
                    if category_matches(intent, c.product) or keyword_overlap(intent, c.product) >= 0.5]
        candidates = relevant or candidates
        visits = [v for v in visits if any(c.vendor_id == v.vendor_id for c in candidates)] or visits
        per_vendor = max(1, -(-s.max_offers // len(visits))) if len(visits) > 1 else None
        ranked = rank_candidates(intent, candidates, limit=s.max_offers + 3, per_vendor=per_vendor)
        if not ranked:
            raise _Failure("no_offers", f"No product in stock from the {len(visits)} searched vendor(s) fits "
                                        f"{intent.describe()}; nothing was bought.")
        s.explanation = await self._explain(intent, ranked)
        offers: list[Offer] = []
        links: list[ShopLink] = []
        for sc in ranked:
            record = s._visits[sc.vendor_id].record
            if record.manifest.profile == "catalog":  # listing level 1: link to the shop, never quote or pay
                p = sc.candidate.product
                url = p.get("url") if isinstance(p, dict) else getattr(p, "url", None)
                if url and len(links) < s.max_offers:
                    get = (p.get if isinstance(p, dict) else lambda k, d=None: getattr(p, k, d))
                    links.append(ShopLink(
                        vendor_id=sc.vendor_id, vendor_name=record.manifest.name, operator=record.manifest.operator,
                        homepage=record.manifest.homepage, sku=sc.sku, name=str(get("name", "")),
                        price=str(get("price", "")), currency=str(get("currency", "")),
                        in_stock=bool(get("in_stock", True)), url=url, rank=len(links) + 1, score=sc.score,
                        explanation="; ".join(sc.breakdown.reasons)))
                continue
            if len(offers) >= s.max_offers:
                continue
            self._checkpoint(s)
            offer = await self._quote_offer(
                s, s._visits[sc.vendor_id], [QuoteItem(sku=sc.sku, quantity=sc.candidate.quantity)],
                product=sc.candidate.product, rank=len(offers) + 1, score=sc.score, breakdown=sc.breakdown,
                explanation="; ".join(sc.breakdown.reasons))
            if offer is not None:
                offers.append(offer)
        s.shop_links = links
        if links:
            best = links[0]
            self._emit(s, E.VENDOR_SEARCH_RESULTS, best.vendor_id,
                       f"{len(links)} product(s) are sold on the merchants' own webshops; the best is {best.name} from "
                       f"{best.vendor_name} at {best.price} {best.currency} (indicative price; buy at {best.url}).",
                       vendor=best.vendor_id, vendor_id=best.vendor_id, shop_links=[x.public_dict() for x in links])
        if not offers and links:
            self._end(s, S.COMPLETED, E.SESSION_COMPLETED,
                      f"Found {len(links)} product(s) on the merchants' own webshops; nothing was bought by the agent. "
                      f"Best: {links[0].name} from {links[0].vendor_name} at {links[0].price} {links[0].currency}, "
                      f"buy at {links[0].url}.", shop_links=[x.public_dict() for x in links], order_id=None)
            return
        if not offers:
            raise _Failure("no_offers", "No vendor returned a quote that verified; nothing was bought.")
        s.offers = offers

    # ================================================================= quotes

    async def _quote_offer(self, s: BuyerSession, v: _Visit, items: list[QuoteItem], *, product: dict[str, Any],
                           rank: int, score: float | None, breakdown: ScoreBreakdown | None, explanation: str,
                           substitutions: list[Substitution] | None = None) -> Offer | None:
        """Ask ``v`` for a signed quote and verify it. Returns an ``Offer``, or None (``quote.rejected``)."""
        vid, name = v.vendor_id, v.name
        skus = ", ".join(f"{i.quantity} × {i.sku}" for i in items)
        try:
            signed: SignedQuote = await self._gated(
                s, v, lambda: v.session.quote(items, s.ships_to, buyer_ref=s.id))
        except QuoteRejected as exc:
            why = "; ".join(f"{i.sku}: {i.message}" for i in exc.rejection.lines) if exc.rejection else exc.message
            self._emit(s, E.QUOTE_REJECTED, vid, f"{name} could not quote {skus} ({why}).", vendor=vid,
                       vendor_id=vid, quote_id=None, reason="quote_rejected", message=why,
                       rejection=exc.rejection)
            return None
        except (VendorSessionError, WalletError, PaymentRequired) as exc:
            _, message = self._skip_reason(exc, name)
            self._emit(s, E.QUOTE_REJECTED, ACTOR_BUYER, f"No quote from {name} for {skus}: {message}", vendor=vid,
                       vendor_id=vid, quote_id=None, reason="error", message=message, rejection=None)
            return None
        except Exception as exc:  # a malformed quote reply drops only this quote (R2-04)
            log.warning("vendor %s sent a malformed quote reply: %s", vid, exc, exc_info=True)
            message = f"{name} sent a quote reply that does not follow the protocol ({type(exc).__name__})."
            self._emit(s, E.QUOTE_REJECTED, ACTOR_BUYER, f"No quote from {name} for {skus}: {message}", vendor=vid,
                       vendor_id=vid, quote_id=None, reason="error", message=message, rejection=None)
            return None
        q = signed.quote
        self._emit(s, E.QUOTE_RECEIVED, vid,
                   f"{name} quoted {skus} for {q.total} {q.currency} (shipping {q.shipping}), price-locked until "
                   f"{q.expires_at}.", vendor=vid, vendor_id=vid, quote_id=q.quote_id, total=q.total,
                   currency=q.currency, expires_at=q.expires_at, lines=q.lines, discount=q.discount,
                   shipping=q.shipping, subtotal=q.subtotal)
        checked = await self.trust.verify_quote(signed.raw, vid)
        if not checked.ok:
            message = f"its signature does not verify with {name}'s registry key ({checked.result.reason})"
            self._emit(s, E.QUOTE_REJECTED, ACTOR_BUYER, f"Dropped quote {q.quote_id}: {message}.",
                       vendor_id=vid, quote_id=q.quote_id, reason="signature_invalid", message=message,
                       rejection=None, verification=checked.result.to_dict())
            return None
        problem = self._quote_problem(s, v, q, items)
        if problem is not None:
            reason, message = problem
            self._emit(s, E.QUOTE_REJECTED, ACTOR_BUYER, f"Dropped quote {q.quote_id} from {name}: {message}.",
                       vendor_id=vid, quote_id=q.quote_id, reason=reason, message=message, rejection=None)
            return None
        s.vendors[vid]["status"] = "quoted"
        self._emit(s, E.QUOTE_VERIFIED, ACTOR_BUYER,
                   f"Quote {q.quote_id} from {name} is signed by its registry key ({checked.result.kid}).",
                   vendor_id=vid, quote_id=q.quote_id, kid=checked.result.kid, offer_id=q.quote_id)
        subs = list(substitutions or [])
        offer = Offer(offer_id=q.quote_id, vendor_id=vid, vendor_name=name, verified=v.record.verified,
                      product=product, quantity=items[0].quantity,
                      quote=q, raw_quote=signed.raw, signature_verified=True, signature_kid=checked.result.kid,
                      expires_at=q.expires_at, rank=rank, score=score, breakdown=breakdown, explanation=explanation,
                      substitution=subs[0] if subs else None, substitutions=subs)
        offer._verification = checked
        return offer

    def _quote_problem(self, s: BuyerSession, v: _Visit, q: Quote, items: list[QuoteItem]) -> tuple[str, str] | None:
        """Why a signed quote must still not be offered (it is the vendor's word, checked against ours)."""
        want: dict[str, int] = {}
        for i in items:
            want[i.sku] = want.get(i.sku, 0) + i.quantity
        got: dict[str, int] = {}
        for line in q.lines:
            got[line.sku] = got.get(line.sku, 0) + line.quantity
        if want != got:
            return "error", f"it covers {got} instead of the requested {want}"
        m = v.record.manifest
        if q.pay_to.account_id != m.payment.account_id:
            return "pay_to_mismatch", (f"it asks for payment to {q.pay_to.account_id}, but the registry lists "
                                       f"{m.payment.account_id} for {v.name}")
        if q.ships_to != s.ships_to:
            return "error", f"it ships to {q.ships_to}, not {s.ships_to}"
        if q.currency != m.currency:
            return "error", f"it is priced in {q.currency}, not the vendor's {m.currency}"
        if is_past(q.expires_at, self.clock):
            return "expired", f"it already expired at {q.expires_at}"
        dec = Decimal
        if any(dec(line.line_total) != dec(line.unit_price) * line.quantity for line in q.lines) or \
                sum((dec(line.line_total) for line in q.lines), dec(0)) != dec(q.subtotal) or \
                sum((dec(line.line_discount) for line in q.lines), dec(0)) != dec(q.discount) or \
                dec(q.subtotal) - dec(q.discount) + dec(q.shipping) != dec(q.total):
            return "error", "its totals do not add up"
        intent = s.intent
        has_budget = intent is not None and (intent.max_price is not None or intent.min_price is not None)
        if s.mode == "shop" and has_budget and q.currency != intent.currency:
            return "error", f"it is priced in {q.currency} and the budget is in {intent.currency} (no conversion)"
        if s.mode == "shop" and intent is not None and intent.max_price is not None and q.currency == intent.currency:
            for line in q.lines:
                if dec(line.unit_price) > dec(intent.max_price):
                    return "error", (f"{line.sku} now costs {line.unit_price} {q.currency}, over the "
                                     f"{intent.max_price} budget")
        return None

    # ================================================================= approval and purchase

    def _present(self, s: BuyerSession) -> None:
        self._checkpoint(s)
        s.offers.sort(key=lambda o: o.rank)
        for i, o in enumerate(s.offers):
            o.recommended = i == 0
        s._decision = asyncio.get_running_loop().create_future()
        self._set(s, S.AWAITING_APPROVAL)
        best = s.offers[0]
        self._emit(s, E.APPROVAL_REQUIRED, ACTOR_BUYER,
                   f"{len(s.offers)} verified offer(s) ready; the best is {best.title} from {best.vendor_name} for "
                   f"{best.total} {best.currency}. Waiting for the shopper's decision.",
                   offers=[o.public_dict() for o in s.offers], recommended_offer_id=best.offer_id,
                   shop_links=[x.public_dict() for x in s.shop_links],
                   expires_at=min(o.expires_at for o in s.offers), explanation=s.explanation,
                   requote=s._requotes > 0, plan=s.plan or None)
        s._idle.set()

    async def _approve_and_buy(self, s: BuyerSession) -> None:
        while True:
            self._present(s)
            assert s._decision is not None
            decision = await s._decision
            if decision.action in ("declined", "cancelled"):
                raise _Cancelled(decision.action)
            assert decision.offer is not None
            if decision.action == "requote":
                offer = decision.offer
                await self._requote(s, offer, "expired",
                                    f"Quote {offer.quote_id} from {offer.vendor_name} expired at {offer.expires_at} "
                                    f"before it was approved; asking for a fresh quote.")
                continue
            assert decision.approval is not None
            if await self._purchase(s, decision.offer, decision.approval):
                return

    async def _requote(self, s: BuyerSession, offer: Offer, reason: str, message: str, *, actor: str = ACTOR_BUYER,
                       **extra: Any) -> None:
        """Replace ``offer`` with a fresh verified quote (same lines); the shopper must decide again."""
        s._requotes += 1
        self._set(s, S.QUOTING)
        self._emit(s, E.QUOTE_REJECTED, actor, message, vendor=offer.vendor_id, vendor_id=offer.vendor_id,
                   quote_id=offer.quote_id, reason=reason, message=message, rejection=None, **extra)
        if s._requotes > self.max_requotes:
            raise _Failure("requote_failed", f"Gave up after {self.max_requotes} fresh quotes from "
                                             f"{offer.vendor_name}; nothing more was paid.")
        v = s._visits[offer.vendor_id]
        items = [QuoteItem(sku=line.sku, quantity=line.quantity) for line in offer.quote.lines]
        fresh = await self._quote_offer(s, v, items, product=offer.product, rank=offer.rank, score=offer.score,
                                        breakdown=offer.breakdown, explanation=offer.explanation,
                                        substitutions=offer.substitutions)
        if fresh is None:
            raise _Failure("requote_failed", f"{offer.vendor_name} could not give a fresh verified quote for "
                                             f"{offer.title}; nothing more was paid.")
        fresh = self._reprice(fresh)
        if fresh.total != offer.total:
            fresh.explanation = (f"Fresh quote: total {fresh.total} {fresh.currency} (was {offer.total}). "
                                 + fresh.explanation).strip()
        s.offers = [fresh if o.offer_id == offer.offer_id else o for o in s.offers]

    async def _purchase(self, s: BuyerSession, offer: Offer, approval: Approval) -> bool:
        """Reserve → pay (with the shopper's approval) → check out → verify the receipt.

        Returns False when a fresh quote was requested instead (the approval loop continues).
        """
        v = s._visits[offer.vendor_id]
        vs, vid, name, q = v.session, v.vendor_id, v.name, offer.quote
        payment_terms = v.record.manifest.payment
        try:
            # Renew a token that is expired or about to expire *before* reserving: quotes are bound to
            # the token that created them (§4.13.12), so a renewed token means a fresh quote, never a
            # failed checkout after paying (R2-03).
            await vs.ensure_access(s.wallet, renew_margin_seconds=self.access_renew_margin_seconds)
            rsv: Reservation = await vs.reserve(q.quote_id)
        except VendorToolError as exc:
            if exc.code in ("quote_expired", "access_denied"):
                why = ("expired" if exc.code == "quote_expired"
                       else "belongs to an earlier access token (access was renewed)")
                await self._requote(s, offer, "expired" if exc.code == "quote_expired" else "error",
                                    f"{name} says quote {q.quote_id} {why}; asking for a fresh quote.", actor=vid,
                                    code=exc.code)
                return False
            raise _Failure("reservation_failed", f"{name} could not hold stock for quote {q.quote_id} "
                                                 f"({exc.code}: {exc.message}); nothing was paid.")
        except (VendorSessionError, WalletError, PaymentRequired) as exc:
            raise _Failure("reservation_failed", f"Could not reserve at {name}: {self._skip_reason(exc, name)[1]} "
                                                 f"Nothing was paid.")
        self._emit(s, E.RESERVATION_HELD, vid, f"{name} is holding stock for quote {q.quote_id} until "
                                               f"{rsv.expires_at}.", vendor=vid, vendor_id=vid,
                   reservation_id=rsv.reservation_id, quote_id=q.quote_id, expires_at=rsv.expires_at)
        pending = _PendingCheckout(vendor_id=vid, offer=offer, approval=approval, reservation_id=rsv.reservation_id,
                                   idempotency_key=f"checkout-{q.quote_id}", callback_url=self.callback_url,
                                   method=s.method)
        try:
            payment = await self._pay(s, v, pending)
        except QuoteExpired:
            await self._requote(s, offer, "expired", f"Quote {q.quote_id} expired before payment; asking for a "
                                                     f"fresh quote.")
            return False
        except ApprovalRequired as exc:
            raise _Failure("approval_mismatch", f"Refused to pay: {exc}.")
        except MethodNotAccepted as exc:
            raise _Failure("method_not_accepted", f"Refused to pay {name}: {exc}; nothing was charged.")
        except (InvalidQuote, UnverifiedQuote) as exc:
            raise _Failure("quote_invalid", f"Refused to pay {name}: {exc}; nothing was charged.")
        except PaymentFailed as exc:
            raise _Failure("payment_failed", f"The {s.method} payment of {q.total} {q.currency} to {name} was "
                                             f"{exc.intent.status.value} ({exc.intent.failure_reason or 'no reason'});"
                                             f" nothing was charged.")
        except PaymentProcessorError as exc:
            if exc.transient:  # the processor may have charged: keep everything needed to finish later
                s._pending = pending
                raise _Failure("checkout_incomplete", (
                    f"The payment processor did not confirm the {q.total} {q.currency} payment to {name} ({exc.code});"
                    f" it may have gone through. Retry with resume_checkout: it re-uses the same payment (same "
                    f"idempotency key) and never charges twice. A payment that no order claims is refunded by the "
                    f"vendor after the quote expires."), resumable=True, quote_id=q.quote_id)
            raise _Failure("payment_failed", f"Could not pay {name}: {exc}; nothing was charged.")
        except (WalletError, VendorSessionError, PaymentRequired) as exc:
            raise _Failure("payment_failed", f"Could not pay {name}: {exc}.")
        return await self._complete_checkout(s, v, pending, payment.status.value)

    async def _pay(self, s: BuyerSession, v: _Visit, pending: _PendingCheckout) -> PaymentIntent:
        """Pay the approved quote (the wallet retries transient processor failures with the same key)."""
        terms = v.record.manifest.payment
        offer = pending.offer
        payment = await s.wallet.pay_order(offer.raw_quote, pending.approval, method=pending.method,
                                           accepted_methods=terms.methods, pay_to_account=terms.account_id)
        pending.payment_reference = payment.id
        self._emit(s, E.PAYMENT_ORDER_PAID, ACTOR_PSP,
                   f"Paid {offer.total} {offer.currency} by {payment.method} to {v.name} ({payment.status.value}).",
                   vendor_id=v.vendor_id, quote_id=offer.quote_id, amount=offer.total, currency=offer.currency,
                   method=payment.method, status=payment.status.value, payment_reference_hint=hint(payment.id))
        return payment

    async def _complete_checkout(self, s: BuyerSession, v: _Visit, pending: _PendingCheckout,
                                 payment_status: str = "succeeded", *, allow_requote: bool = True) -> bool:
        """Check out a paid quote and record the order; on an incomplete checkout keep ``pending`` so
        ``resume_checkout`` can finish it. Returns False when the shopper must approve a fresh quote."""
        offer, vid, name = pending.offer, v.vendor_id, v.name
        q = offer.quote
        ref = pending.payment_reference
        assert ref is not None
        try:
            placed = await self._checkout(s, v, pending)
        except VendorToolError as exc:
            if exc.refunded:
                outcome = await s.wallet.confirm_refund(ref)  # never believe an unsigned "refunded" (R2-08)
                if outcome == "refunded":
                    s._pending = None
                    if not allow_requote:
                        raise _Failure("refunded", f"{name} refused the order ({exc.code}); the payment processor "
                                                   f"confirms payment {hint(ref)} was refunded. Start a new session "
                                                   f"to buy again.", vendor_code=exc.code)
                    await self._requote(s, offer, "expired" if exc.code == "quote_expired" else "error",
                                        f"{name} refused the order ({exc.code}) and the payment processor confirms "
                                        f"the {q.total} {q.currency} payment was refunded; asking for a fresh quote.",
                                        actor=vid, refunded=True, refund_confirmed=True,
                                        payment_reference_hint=hint(ref), code=exc.code)
                    return False
                s._pending = pending
                raise _Failure("refund_unconfirmed", (
                    f"{name} refused the order ({exc.code}) and says it refunded payment {hint(ref)}, but the "
                    f"payment processor does not confirm the refund ({outcome}); nothing more will be paid. If the "
                    f"order never completes, the vendor refunds payments that no order claims after the quote "
                    f"expires."), payment_reference_hint=hint(ref), vendor_code=exc.code, resumable=True)
            if exc.refund_pending:
                raise _Failure("refund_pending", (
                    f"{name} refused the order ({exc.code}); the {pending.method} payment {hint(ref)} of {q.total} "
                    f"{q.currency} will be refunded by the vendor once it settles. Nothing more will be paid."),
                    payment_reference_hint=hint(ref), vendor_code=exc.code)
            s._pending = pending
            raise self._incomplete(v, pending, f"{exc.code}: {exc.message}")
        except (VendorSessionError, WalletError, PaymentRequired) as exc:
            s._pending = pending
            raise self._incomplete(v, pending, self._skip_reason(exc, name)[1])
        s._pending = None
        order = placed.order
        refused = placed.raw.get("callback") if isinstance(placed.raw.get("callback"), dict) else None
        if refused and refused.get("status") not in (None, "accepted", "on"):  # rule 18: order kept, callbacks off
            pending.callbacks = {"status": "off", "reason": str(refused.get("reason") or refused.get("status"))}
        if pending.callback_url is None and self.callback_url is None:
            pending.callbacks = {"status": "off", "reason": "no callback URL configured"}
        self._emit(s, E.ORDER_PLACED, vid, f"{name} placed order {order.order_id} ({order.status.value}) for "
                                           f"{order.total} {order.currency}.", vendor=vid, vendor_id=vid,
                   order_id=order.order_id, status=order.status.value, total=order.total, currency=order.currency,
                   order_token_hint=hint(placed.order_token), status_sequence=order.status_sequence,
                   callbacks=pending.callbacks)
        verification = await self._check_receipt(vid, placed, quote_id=q.quote_id, total=q.total, currency=q.currency,
                                                 payment_reference=ref)
        s.order = self.order_book.save(order, raw=placed.raw, receipt_verification=verification, session_id=s.id,
                                       callbacks=pending.callbacks["status"])
        done = {"order_id": order.order_id, "vendor_id": vid, "total": order.total, "currency": order.currency,
                "order_status": order.status.value, "callbacks": pending.callbacks}
        poll = (" Status updates arrive by polling (refresh_order) because the vendor refused the callback URL."
                if pending.callbacks["status"] == "off" and pending.callbacks.get("reason") != "no callback URL configured"
                else "")
        if verification is None:  # pending_payment: the receipt comes once the payment settles
            self._end(s, S.COMPLETED, E.SESSION_COMPLETED,
                      f"Order {order.order_id} is placed and stays {order.status.value} until the {pending.method} "
                      f"payment settles; the signed receipt follows.{poll}", **done)
            return True
        receipt_id = placed.receipt_raw.get("receipt_id") if placed.receipt_raw else None
        self._emit(s, E.RECEIPT_VERIFIED, ACTOR_BUYER,
                   (f"Receipt {receipt_id} for order {order.order_id} is signed by the registry key of {name}."
                    if verification.ok else
                    f"Receipt for order {order.order_id} did NOT verify ({verification.reason})."),
                   vendor_id=vid, order_id=order.order_id, receipt_id=receipt_id, verified=verification.ok,
                   kid=verification.kid, reason=verification.reason)
        if not verification.ok:
            raise _Failure("receipt_invalid", f"Order {order.order_id} was placed and paid, but its receipt did not "
                                              f"verify ({verification.reason}); treat it as unconfirmed and contact "
                                              f"{name}.", order_id=order.order_id)
        self._end(s, S.COMPLETED, E.SESSION_COMPLETED,
                  f"Order {order.order_id} from {name} is {order.status.value} with a verified receipt: "
                  f"{order.total} {order.currency}.{poll}", **done)
        return True

    def _incomplete(self, v: _Visit, pending: _PendingCheckout, why: str) -> _Failure:
        offer = pending.offer
        return _Failure("checkout_incomplete", (
            f"Payment {hint(pending.payment_reference)} of {offer.total} {offer.currency} to {v.name} went through, "
            f"but the checkout could not be completed ({why}). Retry it with resume_checkout (same idempotency key, "
            f"never a second order). If it never completes, {v.name} refunds payments that no order claims after "
            f"the quote expires."), payment_reference_hint=hint(pending.payment_reference), resumable=True,
            quote_id=offer.quote_id)

    async def _checkout(self, s: BuyerSession, v: _Visit, pending: _PendingCheckout) -> PlacedOrder:
        """Check out right after paying. Transport failures and ``unavailable`` answers are retried with
        the **same** idempotency key (never a second order, §4.13.19). A refusal of the callback URL is
        retried once without it, under a new key derived from the quote (R2-01): the payment was not
        claimed, and the order is then followed by polling."""
        q = pending.offer.quote
        retries = self.checkout_retries
        callback_retry = pending.callback_url is not None
        while True:
            try:
                return await v.session.checkout(q.quote_id, payment_reference=pending.payment_reference or "",
                                                shipping=s.request.shipping, reservation_id=pending.reservation_id,
                                                idempotency_key=pending.idempotency_key,
                                                callback_url=pending.callback_url)
            except VendorUnavailable:
                if retries <= 0:
                    raise
                retries -= 1
            except VendorToolError as exc:
                if exc.code == "unavailable" and retries > 0:
                    retries -= 1
                    continue
                if exc.code == "invalid_request" and exc.mentions_callback_url and callback_retry:
                    callback_retry = False
                    pending.callback_url = None
                    pending.idempotency_key = f"checkout-{q.quote_id}-nocb"
                    pending.callbacks = {"status": "off", "reason": f"vendor refused the callback URL ({exc.message})"}
                    continue  # reported on order.placed / session.completed (data.callbacks)
                raise

    async def _check_receipt(self, vendor_id: str, placed: PlacedOrder, *, quote_id: str, total: str, currency: str,
                             payment_reference: str) -> VerificationResult | None:
        """Verify the receipt signature with the registry key and that it is for *this* order."""
        raw = placed.receipt_raw
        if raw is None:
            return None
        checked = await self.trust.verify_receipt(raw, vendor_id)
        if not checked.ok or checked.value is None:
            return checked.result
        r = checked.value
        wrong = [name for name, bad in (
            ("order_id", r.order_id != placed.order.order_id), ("quote_id", r.quote_id != quote_id),
            ("total", r.total != total or r.currency != currency), ("payer_id", r.payer_id != self.payer_id),
            ("payment_reference", r.payment_reference != payment_reference)) if bad]
        if wrong:
            return VerificationResult(False, vendor_id, kid=checked.result.kid, code="malformed",
                                      reason=f"the signed receipt does not match this order ({', '.join(wrong)})")
        return checked.result

    def _reprice(self, offer: Offer) -> Offer:
        """Fill substitution prices from the quote lines (the locked price is what the shopper pays)."""
        prices = {line.sku: line.unit_price for line in offer.quote.lines}
        subs = []
        for sub in offer.substitutions:
            if sub.replacement is not None and sub.replacement.sku in prices:
                rep = sub.replacement.model_copy(update={"unit_price": prices[sub.replacement.sku],
                                                         "currency": offer.currency})
                sub = sub.model_copy(update={"replacement": rep})
                sub = sub.model_copy(update={"price_change": _signed(Decimal(rep.unit_price)
                                                                     - Decimal(sub.previous_unit_price))})
                sub = sub.model_copy(update={"summary": self._substitution_summary(sub, offer.vendor_name)})
            subs.append(sub)
        offer.substitutions = subs
        offer.substitution = subs[0] if subs else None
        if subs:
            offer.explanation = " ".join(sub.summary for sub in subs)
        return offer

    # ================================================================= reorder flow

    async def _reorder(self, s: BuyerSession) -> None:
        assert s.reorder_of is not None
        record = self.order_book.get(s.reorder_of)
        if record is None:
            raise _Failure("order_not_found", f"Order {s.reorder_of} is not in the order book.")
        lines = self.order_book.lines_for_reorder(s.reorder_of)
        vid = record.vendor_id
        s.intent = ShoppingIntent(raw=s.request.text, query=" + ".join(line.name for line in lines)[:200],
                                  quantity=max(1, lines[0].quantity) if lines else 1, ships_to=s.ships_to,
                                  currency=record.order.currency)
        desc = ", ".join(f"{line.quantity} × {line.name} ({line.sku})" for line in lines)
        self._started(s, f"Shopper asked to reorder {s.reorder_of} from {vid}: {desc}.")
        try:
            vendor = await self.trust.get_vendor(vid)
        except UntrustedVendor as exc:
            raise _Failure("vendor_untrusted", f"Cannot reorder: {exc.reason} ({vid}).")
        except RegistryUnavailable as exc:
            raise _Failure("registry_unavailable", f"The registry could not be reached ({exc}); nothing was searched.")
        self._emit(s, E.REGISTRY_DISCOVERED, ACTOR_REGISTRY,
                   f"Registry record for {vendor.manifest.name}: {vendor.status.value}.",
                   query={"vendor_id": vid, "verified": True}, count=1, vendors=[self._vendor_brief(vendor)])
        self._advance(s, S.CONNECTING)
        try:
            visit = await self._open(s, vendor)
            await self._gated(s, visit, lambda: visit.session.list_products(limit=1))
            self._advance(s, S.SEARCHING)
            s.vendors[vid]["status"] = "searching"
            if self.mirror is not None:
                sync = await self.mirror.delta_sync(visit.session, vid)
                self._emit(s, E.VENDOR_SEARCH_RESULTS, vid,
                           f"Synced the {visit.name} catalog mirror to version {sync.to_version} ({sync.mode}, "
                           f"{len(sync.refetched)} product(s) re-fetched).", vendor=vid, vendor_id=vid,
                           query={"catalog_changes": {"since_version": sync.from_version}}, total=sync.products,
                           catalog_version=sync.to_version, results=[], sync=sync.to_dict())
            plans = [await self._resolve_line(s, visit, line) for line in lines]
        except _Skip as sk:
            self._skip(s, vendor, sk.reason, sk.message)
            raise _Failure("vendor_unavailable", f"Cannot reorder from {vendor.manifest.name}: {sk.message}")
        except (VendorSessionError, WalletError, PaymentRequired) as exc:
            reason, message = self._skip_reason(exc, vendor.manifest.name)
            self._skip(s, vendor, reason, message)
            raise _Failure("vendor_unavailable", f"Cannot reorder from {vendor.manifest.name}: {message}")
        s.plan = [p.sub for p in plans]
        self._checkpoint(s)
        await self._reorder_offers(s, visit, plans)

    def _purchasable(self, p: Product) -> bool:
        if p.status == ProductStatus.ACTIVE:
            return True
        if p.status == ProductStatus.DEPRECATED:
            return p.sunset_at is None or not is_past(p.sunset_at, self.clock)
        return False

    async def _resolve_line(self, s: BuyerSession, v: _Visit, line: ReorderLine) -> _LinePlan:
        vid, name = v.vendor_id, v.name

        async def get(sku: str) -> Product | None:
            if self.mirror is not None and (p := self.mirror.get(vid, sku)) is not None:
                return p
            try:
                return await v.session.get_product(sku)
            except VendorToolError as exc:
                if exc.code == "not_found":
                    return None
                raise

        base = dict(sku=line.sku, name=line.name, quantity=line.quantity, previous_unit_price=line.unit_price)
        original = await get(line.sku)
        plan: _LinePlan
        if original is None:
            sub = Substitution(**base, kind="unavailable", status="unknown")
            plan = _LinePlan(sub)
        else:
            chain, chosen = await self._follow(get, original)
            notice = original.lifecycle_note or (
                f"Deprecated; available until {original.sunset_at[:10]}" if original.status == ProductStatus.DEPRECATED
                and original.sunset_at else None)
            common = dict(base, status=original.status.value, notice=notice, sunset_at=original.sunset_at,
                          chain=chain)
            if chosen is not None and chosen.sku == original.sku:
                sub = Substitution(**common, kind="same",
                                   price_change=_signed(Decimal(chosen.price) - Decimal(line.unit_price)))
                plan = _LinePlan(sub, _summary_dict(chosen))
            elif chosen is not None:
                sub = Substitution(**common, kind="successor",
                                   replacement=ProductRef(sku=chosen.sku, name=chosen.name, unit_price=chosen.price,
                                                          currency=chosen.currency),
                                   price_change=_signed(Decimal(chosen.price) - Decimal(line.unit_price)))
                plan = _LinePlan(sub, _summary_dict(chosen))
            else:
                alts = await self._alternatives(s, v, original, line)
                sub = Substitution(**common, kind="alternatives" if alts else "unavailable",
                                   alternatives=[ProductRef(sku=a.sku, name=a.name, unit_price=a.price,
                                                            currency=a.currency) for a in alts])
                plan = _LinePlan(sub, None, alts)
        plan.sub = plan.sub.model_copy(update={"summary": self._substitution_summary(plan.sub, name)})
        shown = [p for p in ([plan.product] if plan.product else []) + [_summary_dict(a) for a in plan.alternatives]]
        self._emit(s, E.VENDOR_SEARCH_RESULTS, vid, plan.sub.summary, vendor=vid, vendor_id=vid,
                   query={"sku": line.sku}, total=len(shown), catalog_version=None, results=shown,
                   substitution=plan.sub)
        return plan

    async def _follow(self, get: Callable[[str], Awaitable[Product | None]], original: Product
                      ) -> tuple[list[str], Product | None]:
        """Follow ``replaced_by`` (≤ 5 hops) to the first purchasable product, preferring an active
        successor over a still-purchasable deprecated product (``CatalogMirror.resolve_successor``)."""
        chain = [original.sku]
        current: Product | None = original
        fallback: tuple[list[str], Product] | None = None
        while current is not None:
            if self._purchasable(current):
                if current.status == ProductStatus.ACTIVE or not current.replaced_by:
                    return chain, current
                if fallback is None:
                    fallback = (list(chain), current)
            nxt = (current.replaced_by or "").upper()
            if not nxt or nxt in chain or len(chain) > MAX_SUCCESSOR_HOPS:
                break
            current = await get(nxt)
            if current is not None:
                chain.append(current.sku)
        return fallback if fallback is not None else (chain, None)

    async def _alternatives(self, s: BuyerSession, v: _Visit, original: Product, line: ReorderLine
                            ) -> list[ProductSummary]:
        """Up to 3 purchasable products from the vendor's search in the same category, most similar
        name first, then closest price."""
        args = {"category": original.category, "in_stock": True, "ships_to": s.ships_to, "page_size": 50}
        result = await v.session.search(args)
        words = _words(original.name)
        base_price = Decimal(original.price)
        pool = [p for p in result.results if p.sku != original.sku and p.status == ProductStatus.ACTIVE
                and p.available >= line.quantity]
        pool.sort(key=lambda p: (-len(words & _words(p.name)), abs(Decimal(p.price) - base_price), p.sku))
        return pool[:3]

    @staticmethod
    def _substitution_summary(sub: Substitution, vendor_name: str) -> str:
        change = ""
        if sub.replacement is not None and sub.price_change is not None:
            change = (f"; unit price {sub.replacement.unit_price} (was {sub.previous_unit_price}, "
                      f"{sub.price_change})")
        note = f" Vendor notice: {sub.notice}" if sub.notice else ""
        if sub.kind == "same":
            price = ""
            if sub.price_change is not None:
                now = Decimal(sub.previous_unit_price) + Decimal(sub.price_change)
                price = f" at {_fmt(now)} (was {sub.previous_unit_price})"
            return f"{sub.sku} ({sub.name}) is still sold by {vendor_name}{price}.{note if sub.status != 'active' else ''}"
        if sub.kind == "successor" and sub.replacement is not None:
            return (f"{sub.sku} ({sub.name}) is {sub.status}; {vendor_name} replaced it with {sub.replacement.sku} "
                    f"({sub.replacement.name}){change}.{note}")
        if sub.kind == "alternatives":
            if sub.replacement is not None:
                return (f"{sub.sku} ({sub.name}) is {sub.status} without a successor; offering the similar "
                        f"{sub.replacement.sku} ({sub.replacement.name}) instead{change}.{note}")
            names = ", ".join(a.sku for a in sub.alternatives)
            return f"{sub.sku} ({sub.name}) is {sub.status} without a successor; similar products: {names}.{note}"
        return f"{sub.sku} ({sub.name}) is {sub.status} at {vendor_name} and nothing similar is in stock.{note}"

    async def _reorder_offers(self, s: BuyerSession, v: _Visit, plans: list[_LinePlan]) -> None:
        self._set(s, S.QUOTING)
        fixed = [p for p in plans if p.product is not None]
        open_ = [p for p in plans if p.product is None]
        missing = [p.sub for p in open_ if not p.alternatives]
        if missing:
            raise _Failure("no_offers", " ".join(sub.summary for sub in missing) + " Nothing was bought.")
        combos: list[list[tuple[_LinePlan, ProductSummary]]] = [[]]
        if open_:
            n = min(s.max_offers, max(len(p.alternatives) for p in open_))
            combos = [[(p, p.alternatives[min(i, len(p.alternatives) - 1)]) for p in open_] for i in range(n)]
        offers: list[Offer] = []
        seen: set[tuple[str, ...]] = set()
        for combo in combos:
            key = tuple(alt.sku for _, alt in combo)
            if key in seen:
                continue
            seen.add(key)
            self._checkpoint(s)
            items = [QuoteItem(sku=str(p.product["sku"]), quantity=p.sub.quantity) for p in fixed if p.product]
            items += [QuoteItem(sku=alt.sku, quantity=p.sub.quantity) for p, alt in combo]
            subs = [p.sub for p in fixed if p.sub.kind != "same"]
            for p, alt in combo:
                rep = ProductRef(sku=alt.sku, name=alt.name, unit_price=alt.price, currency=alt.currency)
                subs.append(p.sub.model_copy(update={
                    "replacement": rep, "price_change": _signed(Decimal(alt.price) - Decimal(p.sub.previous_unit_price))}))
            primary = fixed[0].product if fixed and fixed[0].product else _summary_dict(combo[0][1])
            explanation = " ".join(sub.summary for sub in subs) or f"The same products as order {s.reorder_of}."
            offer = await self._quote_offer(s, v, items, product=primary, rank=len(offers) + 1, score=None,
                                            breakdown=None, explanation=explanation, substitutions=subs)
            if offer is not None:
                offers.append(self._reprice(offer))
        if not offers:
            raise _Failure("no_offers", f"{v.name} returned no verified quote for the reorder; nothing was bought.")
        s.offers = offers


__all__ = [
    "BuyerAgent", "BuyerSession", "ShoppingRequest", "Offer", "Substitution", "ProductRef", "CallbackResult",
    "BuyerAgentError", "SessionNotFound", "OrderNotFound", "OfferNotFound", "SessionStateError", "OfferExpired",
    "hint", "ACCESS_METHOD",
]
