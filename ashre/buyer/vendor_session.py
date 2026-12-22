"""One buyer ↔ vendor conversation over MCP, with HTTP 402 paid access handled for the caller.

    session = VendorSession(record, http, clock=clock, on_wire=bus.wire_callback(record.vendor_id))
    info = await session.connect()                    # initialize + catalog_info (free)
    outcome = await session.ensure_access(wallet)     # 402 → pay → redeem_access → Bearer token
    result = await session.search(intent)             # validated SearchResult
    signed = await session.quote([QuoteItem(...)], ships_to="FI")   # signed.raw is what to verify

Every gated call that meets a 402 after access was set up (e.g. the token expired) re-acquires
access **once** through the remembered wallet and retries; a second 402 surfaces as
``PaymentRequired``. ``on_access`` is told about every access acquisition so the orchestrator can
publish ``vendor.payment_required`` / ``payment.access_paid`` / ``vendor.access_granted``.

All results are validated ``ashre.protocol.models`` objects. Signed objects (quotes, receipts)
also keep the **raw dict as received**, which is what signature verification must use.
"""

from __future__ import annotations

import inspect
from decimal import Decimal
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal, Mapping, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from ..mcp.client import McpClient, McpProtocolError, McpTransportError, PaymentRequired, ToolError, WireRecord
from ..protocol import tools as t
from ..protocol.clock import Clock, SystemClock, is_past
from ..protocol.models import (
    AccessGrant,
    CatalogInfo,
    ChangeFeed,
    Order,
    PaymentChallenge,
    PaymentIntent,
    Product,
    ProductPage,
    QuoteItem,
    Quote,
    Reservation,
    SearchResult,
    ShippingAddress,
    VendorManifest,
    VendorRecord,
)
from .intent import ShoppingIntent, intent_to_search_args
from .wallet import BuyerWallet, WalletError

M = TypeVar("M", bound=BaseModel)
AccessStatus = Literal["already_granted", "not_required", "paid", "refused"]


class VendorSessionError(Exception):
    """Base class for failures talking to one vendor."""

    def __init__(self, vendor_id: str, message: str) -> None:
        super().__init__(f"{vendor_id}: {message}")
        self.vendor_id = vendor_id
        self.message = message


class VendorUnavailable(VendorSessionError):
    """The vendor endpoint could not be reached or did not speak JSON-RPC."""


class VendorProtocolError(VendorSessionError):
    """The vendor answered, but not per the ASHRE contract (JSON-RPC error, invalid payload, bad challenge)."""


class VendorToolError(VendorSessionError):
    """A tool returned an ASHRE business error (``quote_rejected``, ``insufficient_stock``, ...)."""

    def __init__(self, vendor_id: str, tool: str, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(vendor_id, f"{tool}: {code}: {message}")
        self.tool = tool
        self.code = code
        self.details = details or {}


class AccessError(VendorSessionError):
    """Access was paid for but could not be redeemed. ``payment`` is the money already spent."""

    def __init__(self, vendor_id: str, message: str, payment: PaymentIntent | None, cause: Exception | None = None) -> None:
        super().__init__(vendor_id, message)
        self.payment = payment
        self.cause = cause


@dataclass
class AccessOutcome:
    """What ``ensure_access`` did, for the orchestrator's events."""

    status: AccessStatus
    vendor_id: str
    challenge: PaymentChallenge | None = None
    payment: PaymentIntent | None = None
    grant: AccessGrant | None = None
    reacquired: bool = False
    error: str | None = None
    """Why the wallet refused to pay (``status == "refused"``)."""

    @property
    def paid(self) -> bool:
        return self.status == "paid"


@dataclass
class SignedQuote:
    """A quote as a validated model plus the exact dict the vendor signed."""

    quote: Quote
    raw: dict[str, Any]


@dataclass
class PlacedOrder:
    """An order (from checkout or order_status) plus the raw order and receipt dicts."""

    order: Order
    raw: dict[str, Any]
    receipt_raw: dict[str, Any] | None = field(default=None)


@dataclass(frozen=True)
class _VendorRef:
    vendor_id: str
    name: str
    endpoint: str
    manifest: VendorManifest | None
    verified: bool


def _vendor_ref(vendor: Any) -> _VendorRef:
    if isinstance(vendor, VendorRecord):
        m = vendor.manifest
        return _VendorRef(vendor.vendor_id, m.name, m.mcp_endpoint, m, vendor.verified)
    if isinstance(vendor, VendorManifest):
        return _VendorRef(vendor.vendor_id, vendor.name, vendor.mcp_endpoint, vendor, vendor.verified)
    if isinstance(vendor, Mapping):
        if "manifest" in vendor:
            return _vendor_ref(VendorRecord.model_validate(vendor))
        try:
            return _vendor_ref(VendorManifest.model_validate(vendor))
        except ValidationError:
            return _VendorRef(str(vendor["vendor_id"]), str(vendor.get("name") or vendor["vendor_id"]),
                              str(vendor["mcp_endpoint"]), None, bool(vendor.get("verified", False)))
    raise TypeError("vendor must be a VendorRecord, VendorManifest or a manifest-like mapping")


AccessCallback = Callable[[AccessOutcome], Any | Awaitable[Any]]


class VendorSession:
    """Typed, payment-aware client for one vendor agent."""

    def __init__(
        self,
        vendor: VendorRecord | VendorManifest | Mapping[str, Any],
        http: httpx.AsyncClient,
        *,
        on_wire: Callable[[WireRecord], Any] | None = None,
        on_access: AccessCallback | None = None,
        clock: Clock | None = None,
        timeout: float = 20.0,
    ) -> None:
        ref = _vendor_ref(vendor)
        self.vendor_id = ref.vendor_id
        self.name = ref.name
        self.endpoint = ref.endpoint
        self.manifest = ref.manifest
        self.verified = ref.verified
        self.clock = clock or SystemClock()
        self.on_access = on_access
        self.client = McpClient(ref.endpoint, http, on_wire=on_wire, timeout=timeout, clock=self.clock)
        self.info: CatalogInfo | None = None
        self.grant: AccessGrant | None = None
        self.wallet: BuyerWallet | None = None
        self.access_history: list[AccessOutcome] = []

    # ----------------------------------------------------------------- plumbing

    async def _raw_call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return await self.client.call(tool, arguments or {})
        except McpTransportError as exc:
            raise VendorUnavailable(self.vendor_id, str(exc)) from exc
        except McpProtocolError as exc:
            raise VendorProtocolError(self.vendor_id, f"{tool}: JSON-RPC error {exc.code}: {exc.message}") from exc
        except ToolError as exc:
            raise VendorToolError(self.vendor_id, tool, exc.code, exc.message, exc.details) from exc

    def _validate(self, tool: str, payload: Any, model: type[M]) -> M:
        try:
            return model.model_validate(payload)
        except ValidationError as exc:
            raise VendorProtocolError(self.vendor_id, f"{tool} returned an invalid {model.__name__}: {exc}") from exc

    async def _gated(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call a gated tool; on a 402 with a known wallet, re-acquire access once and retry."""
        try:
            return await self._raw_call(tool, arguments)
        except PaymentRequired as pr:
            if self.wallet is None:
                raise
            await self._acquire(self.wallet, pr.challenge, reacquired=self.grant is not None)
        return await self._raw_call(tool, arguments)  # a second 402 propagates as PaymentRequired

    async def _notify(self, outcome: AccessOutcome) -> None:
        self.access_history.append(outcome)
        if self.on_access is not None:
            out = self.on_access(outcome)
            if inspect.isawaitable(out):
                await out

    # ----------------------------------------------------------------- connection & access

    async def connect(self) -> CatalogInfo:
        """``initialize`` and the free ``catalog_info`` call. Checks the vendor id matches."""
        try:
            await self.client.initialize()
        except McpTransportError as exc:
            raise VendorUnavailable(self.vendor_id, str(exc)) from exc
        except McpProtocolError as exc:
            raise VendorProtocolError(self.vendor_id, f"initialize failed: {exc.message}") from exc
        info = self._validate(t.CATALOG_INFO, await self._raw_call(t.CATALOG_INFO), CatalogInfo)
        if info.vendor_id != self.vendor_id:
            raise VendorProtocolError(self.vendor_id, f"endpoint identifies as {info.vendor_id!r}")
        self.info = info
        return info

    @property
    def currency(self) -> str | None:
        if self.info is not None:
            return self.info.currency
        return self.manifest.currency if self.manifest is not None else None

    def has_valid_access(self) -> bool:
        return self.grant is not None and not is_past(self.grant.expires_at, self.clock)

    def _check_challenge(self, challenge: PaymentChallenge) -> None:
        """Refuse challenges that do not match the registry-verified manifest."""
        if challenge.vendor_id != self.vendor_id:
            raise VendorProtocolError(self.vendor_id, f"402 challenge names vendor {challenge.vendor_id!r}")
        if self.manifest is not None:
            terms = self.manifest.payment
            if challenge.pay_to.account_id != terms.account_id:
                raise VendorProtocolError(
                    self.vendor_id,
                    f"402 challenge pays {challenge.pay_to.account_id!r}, manifest says {terms.account_id!r}",
                )
            if challenge.currency != self.manifest.access.currency or \
                    Decimal(challenge.price) > Decimal(self.manifest.access.price):
                raise VendorProtocolError(
                    self.vendor_id,
                    f"402 challenge asks {challenge.price} {challenge.currency}, manifest advertises "
                    f"{self.manifest.access.price} {self.manifest.access.currency}",
                )

    async def _acquire(self, wallet: BuyerWallet, challenge: PaymentChallenge, *, reacquired: bool = False) -> AccessOutcome:
        self._check_challenge(challenge)
        try:
            payment = await wallet.pay_access(challenge)
        except WalletError as exc:  # BudgetExceeded, PaymentFailed, ...: nothing to redeem
            await self._notify(AccessOutcome("refused", self.vendor_id, challenge=challenge, reacquired=reacquired,
                                             error=str(exc)))
            raise
        try:
            payload = await self._raw_call(challenge.redeem_tool or t.REDEEM_ACCESS, {"payment_reference": payment.id})
            grant = self._validate(t.REDEEM_ACCESS, payload, AccessGrant)
        except (VendorSessionError, PaymentRequired) as exc:
            raise AccessError(self.vendor_id, f"paid {payment.id} but access was not granted: {exc}", payment, exc) from exc
        self.grant = grant
        self.client.access_token = grant.access_token
        outcome = AccessOutcome("paid", self.vendor_id, challenge=challenge, payment=payment, grant=grant,
                                reacquired=reacquired)
        await self._notify(outcome)
        return outcome

    async def ensure_access(self, wallet: BuyerWallet, *, challenge: PaymentChallenge | None = None) -> AccessOutcome:
        """Make sure gated tools work, paying from ``wallet`` if the vendor asks (HTTP 402).

        Pass the ``challenge`` from a ``PaymentRequired`` you caught to pay it directly; otherwise
        a valid token is reused, or a cheap gated probe (``list_products`` with ``limit=1``)
        discovers whether payment is needed. The wallet is remembered for later re-acquisition.
        """
        self.wallet = wallet
        if challenge is None:
            if self.has_valid_access():
                return AccessOutcome("already_granted", self.vendor_id, grant=self.grant)
            try:
                await self._raw_call(t.LIST_PRODUCTS, {"limit": 1})
            except PaymentRequired as pr:
                challenge = pr.challenge
            else:
                outcome = AccessOutcome("not_required", self.vendor_id)
                self.access_history.append(outcome)
                return outcome
        return await self._acquire(wallet, challenge, reacquired=self.grant is not None)

    # ----------------------------------------------------------------- catalog tools

    async def search(self, intent: ShoppingIntent | Mapping[str, Any], **overrides: Any) -> SearchResult:
        """``search_products`` for a ``ShoppingIntent`` (via ``intent_to_search_args``) or raw args."""
        if isinstance(intent, ShoppingIntent):
            args = intent_to_search_args(intent, currency=self.currency)
        else:
            args = dict(intent)
        args.update({k: v for k, v in overrides.items() if v is not None})
        return self._validate(t.SEARCH_PRODUCTS, await self._gated(t.SEARCH_PRODUCTS, args), SearchResult)

    async def get_product(self, sku: str) -> Product:
        return self._validate(t.GET_PRODUCT, await self._gated(t.GET_PRODUCT, {"sku": sku}), Product)

    async def list_products(self, *, cursor: str | None = None, limit: int = 200, include_inactive: bool = True) -> ProductPage:
        args: dict[str, Any] = {"limit": limit, "include_inactive": include_inactive}
        if cursor is not None:
            args["cursor"] = cursor
        return self._validate(t.LIST_PRODUCTS, await self._gated(t.LIST_PRODUCTS, args), ProductPage)

    async def catalog_changes(self, since_version: int, *, limit: int = 500) -> ChangeFeed:
        args = {"since_version": since_version, "limit": limit}
        return self._validate(t.CATALOG_CHANGES, await self._gated(t.CATALOG_CHANGES, args), ChangeFeed)

    # ----------------------------------------------------------------- commerce tools

    async def quote(
        self,
        items: list[QuoteItem] | list[Mapping[str, Any]],
        ships_to: str,
        *,
        buyer_ref: str | None = None,
    ) -> SignedQuote:
        """``create_quote``. ``SignedQuote.raw`` is the signed dict to verify and to pay."""
        lines = [i.model_dump() if isinstance(i, QuoteItem) else dict(i) for i in items]
        args: dict[str, Any] = {"items": lines, "ships_to": ships_to}
        if buyer_ref is not None:
            args["buyer_ref"] = buyer_ref
        raw = await self._gated(t.CREATE_QUOTE, args)
        quote = self._validate(t.CREATE_QUOTE, raw, Quote)
        if quote.vendor_id != self.vendor_id:
            raise VendorProtocolError(self.vendor_id, f"quote names vendor {quote.vendor_id!r}")
        return SignedQuote(quote, raw)

    async def reserve(self, quote_id: str) -> Reservation:
        return self._validate(t.RESERVE, await self._gated(t.RESERVE, {"quote_id": quote_id}), Reservation)

    async def checkout(
        self,
        quote_id: str,
        *,
        payment_reference: str,
        shipping: ShippingAddress | Mapping[str, Any],
        reservation_id: str | None = None,
        idempotency_key: str | None = None,
        callback_url: str | None = None,
    ) -> PlacedOrder:
        """``checkout``. The default idempotency key is derived from the quote, so a retried
        checkout of the same quote can never create a second order."""
        args: dict[str, Any] = {
            "quote_id": quote_id,
            "payment_reference": payment_reference,
            "shipping": shipping.model_dump(exclude_none=True) if isinstance(shipping, ShippingAddress) else dict(shipping),
            "idempotency_key": idempotency_key or f"checkout-{quote_id}",
        }
        if reservation_id is not None:
            args["reservation_id"] = reservation_id
        if callback_url is not None:
            args["callback_url"] = callback_url
        return self._placed(t.CHECKOUT, await self._gated(t.CHECKOUT, args))

    async def order_status(self, order_id: str) -> PlacedOrder:
        return self._placed(t.ORDER_STATUS, await self._gated(t.ORDER_STATUS, {"order_id": order_id}))

    def _placed(self, tool: str, raw: dict[str, Any]) -> PlacedOrder:
        order = self._validate(tool, raw, Order)
        if order.vendor_id != self.vendor_id:
            raise VendorProtocolError(self.vendor_id, f"order names vendor {order.vendor_id!r}")
        receipt_raw = raw.get("receipt") if isinstance(raw.get("receipt"), dict) else None
        return PlacedOrder(order, raw, receipt_raw)

    async def close(self) -> None:
        """End the MCP session (best effort)."""
        await self.client.close()
