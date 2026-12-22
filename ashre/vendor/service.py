"""Vendor business service: paid access, quotes, reservations, checkout, orders and callbacks.

``VendorService`` is clock-injected and transport-agnostic: the MCP tools (``mcp_tools``), the
admin API (``admin``) and the well-known endpoints (``well_known``) are thin adapters over it.
Catalog content and lifecycle live in ``service.catalog`` (``ashre.vendor.catalog.Catalog``).

Trust rules implemented here (PLAN §2.3, §4.9, §4.13):

* A payment is never taken on the buyer's word: the intent is retrieved through the vendor's own
  ``PaymentGateway`` and checked with ``verify_intent`` — amount, currency, destination, purpose,
  vendor, quote binding, the access token's payer and the vendor's accepted methods.
* Every payment reference is single-use across access **and** orders (``payment_reused``).
* A held, unexpired reservation honours its quote even after the quote expires or a reserved line
  is deprecated or discontinued. When checkout must refuse an otherwise valid payment for a
  vendor-side reason, the payment is refunded through the gateway (``details.refunded``).
* Quotes, receipts, order callbacks and registry challenge responses are Ed25519-signed with the
  key the manifest publishes. ``order_status`` is authorized by the secret ``order_token``.
* Stock never oversells: holds and decrements run inside ``BEGIN IMMEDIATE`` transactions.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import urlparse

import httpx

from ..payments.base import PaymentGateway, verify_intent
from ..protocol import money
from ..protocol.canonical import canonical_json, sha256_hex
from ..protocol.clock import Clock, utc_iso
from ..protocol.crypto import KeyPair
from ..protocol.errors import AshreError, ErrorCode
from ..protocol.ids import new_id, new_token
from ..protocol.models import (
    AccessGrant,
    CatalogInfo,
    ChallengeResponse,
    CheckoutParams,
    CreateQuoteParams,
    Jwk,
    Order,
    OrderCallback,
    OrderStatus,
    PaymentChallenge,
    PaymentIntent,
    PaymentIntentStatus,
    Policies,
    ProductStatus,
    Quote,
    QuoteIssueReason,
    QuoteLine,
    QuoteLineIssue,
    QuoteRejection,
    Receipt,
    Reservation,
    ReservationStatus,
    StatusChange,
    VendorManifest,
)
from ..protocol.version import PROTOCOL_VERSION
from . import lifecycle, policy
from .catalog import Catalog
from .config import VendorConfig
from .store import VendorStore

log = logging.getLogger("ashre.vendor")

ORDER_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.PENDING_PAYMENT: frozenset({OrderStatus.CANCELLED}),
    OrderStatus.CONFIRMED: frozenset({OrderStatus.PACKED, OrderStatus.SHIPPED, OrderStatus.DELIVERED,
                                      OrderStatus.CANCELLED}),
    OrderStatus.PACKED: frozenset({OrderStatus.SHIPPED, OrderStatus.DELIVERED, OrderStatus.CANCELLED}),
    OrderStatus.SHIPPED: frozenset({OrderStatus.DELIVERED}),
    OrderStatus.DELIVERED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
}
"""Admin-driven order status moves. ``pending_payment → confirmed`` happens only when the payment settles."""

PAID_STATUSES = frozenset({OrderStatus.CONFIRMED, OrderStatus.PACKED, OrderStatus.SHIPPED, OrderStatus.DELIVERED})

REFUND_ON = frozenset({ErrorCode.QUOTE_EXPIRED, ErrorCode.NOT_PURCHASABLE, ErrorCode.INSUFFICIENT_STOCK,
                       ErrorCode.CONFLICT})
"""Vendor-side checkout rejections after a valid payment that can never succeed later → refund (§4.13.4)."""


@dataclass(frozen=True)
class AccessContext:
    """The paid-access grant behind a Bearer token (passed to gated tool handlers)."""

    payer_id: str
    expires_at: str
    payment_reference: str


class _UnavailableGateway:
    """Used when no gateway is injected and no PSP is configured: every call fails with ``unavailable``."""

    def __init__(self, account_id: str, reason: str) -> None:
        self.account_id = account_id
        self.reason = reason

    async def retrieve(self, payment_reference: str) -> PaymentIntent:
        raise AshreError(ErrorCode.UNAVAILABLE, f"payment verification unavailable: {self.reason}",
                         {"payment_reference": payment_reference})

    async def refund(self, payment_reference: str) -> PaymentIntent:
        raise AshreError(ErrorCode.UNAVAILABLE, f"refunds unavailable: {self.reason}",
                         {"payment_reference": payment_reference})


class LazyPspGateway:
    """Imports ``ashre.payments.psp.PspGateway`` on first use (built in parallel by M3)."""

    def __init__(self, base_url: str, account_id: str, http_client: httpx.AsyncClient | None) -> None:
        self.base_url = base_url
        self.account_id = account_id
        self.http_client = http_client
        self._inner: Any = None

    def _gateway(self) -> Any:
        if self._inner is None:
            try:
                from ..payments.psp import PspGateway  # type: ignore[import-not-found]
            except ImportError as exc:
                raise AshreError(ErrorCode.UNAVAILABLE, "PSP gateway is not installed",
                                 {"psp_url": self.base_url}) from exc
            client = self.http_client or httpx.AsyncClient(timeout=10.0)
            self._inner = PspGateway(self.base_url, self.account_id, client)
        return self._inner

    async def retrieve(self, payment_reference: str) -> PaymentIntent:
        return await self._gateway().retrieve(payment_reference)

    async def refund(self, payment_reference: str) -> PaymentIntent:
        return await self._gateway().refund(payment_reference)


def default_gateway(config: VendorConfig, http_client: httpx.AsyncClient | None) -> PaymentGateway:
    """The gateway used when none is injected: the PSP from ``config.payment.psp_url``, if any."""
    if config.payment.psp_url:
        return LazyPspGateway(config.payment.psp_url, config.payment.account_id, http_client)
    return _UnavailableGateway(config.payment.account_id, "no payment.psp_url configured")


def check_callback_url(url: str, *, allow_private: bool) -> None:
    """Refuse callback URLs that are not http(s), carry credentials, or (unless ``allow_private``)
    target ``localhost`` or a loopback/private/link-local/reserved IP literal (§4.13.10)."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise AshreError(ErrorCode.INVALID_REQUEST, "callback_url must be an absolute http(s) URL",
                         {"callback_url": url})
    if u.username is not None or u.password is not None:
        raise AshreError(ErrorCode.INVALID_REQUEST, "callback_url must not contain credentials",
                         {"callback_url": url})
    if allow_private:
        return
    host = u.hostname.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        raise AshreError(ErrorCode.INVALID_REQUEST, "callback_url must not point to localhost", {"callback_url": url})
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified or ip.is_reserved or ip.is_multicast:
        raise AshreError(ErrorCode.INVALID_REQUEST,
                         "callback_url must not point to a loopback, private or link-local address",
                         {"callback_url": url})


def _public_order(body: dict[str, Any]) -> dict[str, Any]:
    """An order body without its secret ``order_token`` (admin views, callbacks)."""
    return {k: v for k, v in body.items() if k != "order_token"}


class VendorService:
    """All vendor behaviour behind the MCP tools, admin API and well-known endpoints."""

    def __init__(
        self,
        config: VendorConfig,
        *,
        clock: Clock,
        keypair: KeyPair,
        gateway: PaymentGateway,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        if keypair.owner != config.vendor_id:
            raise ValueError(f"signing key owner {keypair.owner!r} must equal vendor_id {config.vendor_id!r}")
        if getattr(gateway, "account_id", config.payment.account_id) != config.payment.account_id:
            raise ValueError("payment gateway account_id must equal config.payment.account_id")
        self.config = config
        self.clock = clock
        self.keypair = keypair
        self.gateway = gateway
        self._http = http_client
        self.store = VendorStore(config.db_path)
        self.catalog = Catalog(config, self.store, clock)
        if config.seed_products and self.catalog.product_count() == 0:
            self.catalog.seed(config.seed_products)

    def close(self) -> None:
        """Release the database connection."""
        self.store.close()

    # ================================================================= identity & discovery

    @property
    def public_jwk(self) -> dict[str, str]:
        return self.keypair.public_jwk()

    def manifest(self) -> VendorManifest:
        """The vendor manifest served at ``/.well-known/ashre.json`` with live catalog stats."""
        cfg = self.config
        return VendorManifest(
            vendor_id=cfg.vendor_id, name=cfg.name, description=cfg.description, categories=cfg.categories,
            ships_to=cfg.ships_to, currency=cfg.currency, mcp_endpoint=cfg.mcp_endpoint, access=cfg.access_terms,
            payment=cfg.payment, public_key=Jwk(**self.public_jwk), policies=cfg.policies,
            catalog=self.catalog.stats(), contact_email=cfg.contact_email, homepage=cfg.homepage, verified=False,
        )

    def catalog_info(self) -> CatalogInfo:
        """Free ``catalog_info`` tool result."""
        cfg = self.config
        return CatalogInfo(
            vendor_id=cfg.vendor_id, name=cfg.name, description=cfg.description, currency=cfg.currency,
            ships_to=cfg.ships_to, protocol_version=PROTOCOL_VERSION, catalog=self.catalog.stats(),
            categories=self.catalog.category_counts(), access=cfg.access_terms, payment=cfg.payment,
            policies=cfg.policies,
        )

    def challenge_response(self, nonce: str, audience: str | None = None) -> dict[str, Any]:
        """Signed proof of key possession for registry verification.

        ``mcp_endpoint`` always comes from this vendor's configuration (never from the request), so
        a challenge relayed through an impostor's endpoint names the genuine endpoint (R0-01).
        """
        body = ChallengeResponse(vendor_id=self.config.vendor_id, nonce=nonce, mcp_endpoint=self.config.mcp_endpoint,
                                 audience=audience, signed_at=utc_iso(self.clock.now()))
        return self.keypair.sign(body.model_dump(mode="json"))

    # ================================================================= paid access

    def payment_challenge(self, note: str | None = None) -> dict[str, Any]:
        """The HTTP 402 body for gated tools."""
        cfg = self.config
        description = (f"Catalog access costs {cfg.access_price} {cfg.currency}. Pay {cfg.payment.account_id} via "
                       f"{cfg.payment.provider} with metadata purpose=access, vendor_id={cfg.vendor_id}, then call "
                       f"redeem_access with the payment reference.")
        if note:
            description = f"{note}. {description}"
        return PaymentChallenge(
            vendor_id=cfg.vendor_id, price=cfg.access_price, currency=cfg.currency, pay_to=cfg.pay_to,
            methods=list(cfg.payment.methods), token_ttl_seconds=cfg.access_token_ttl_seconds, description=description,
        ).model_dump(mode="json")

    @staticmethod
    def _token_hash(token: str) -> str:
        return sha256_hex(token.encode("utf-8"))

    async def _retrieve_payment(self, payment_reference: str) -> PaymentIntent:
        try:
            return await self.gateway.retrieve(payment_reference)
        except AshreError as exc:
            if exc.code == ErrorCode.NOT_FOUND:
                raise AshreError(ErrorCode.PAYMENT_INVALID,
                                 f"payment {payment_reference!r} not found for account {self.config.payment.account_id}",
                                 {"payment_reference": payment_reference}) from None
            raise
        except Exception as exc:  # processor unreachable or misbehaving
            log.warning("payment retrieval failed for %s: %s", payment_reference, exc)
            raise AshreError(ErrorCode.UNAVAILABLE, "payment processor unavailable",
                             {"payment_reference": payment_reference}) from None

    def _ensure_unused(self, payment_reference: str) -> None:
        used = self.store.redeemed_get(payment_reference)
        if used is not None:
            raise AshreError(ErrorCode.PAYMENT_REUSED, f"payment {payment_reference} was already used",
                             {"payment_reference": payment_reference, "used_for": used["purpose"],
                              "used_at": used["used_at"]})

    async def redeem_access(self, payment_reference: str) -> AccessGrant:
        """Exchange a succeeded access payment for a Bearer token bound to the payment's payer."""
        cfg = self.config
        self._ensure_unused(payment_reference)
        intent = await self._retrieve_payment(payment_reference)
        verify_intent(intent, amount=cfg.access_price, currency=cfg.currency, destination=cfg.payment.account_id,
                      purpose="access", vendor_id=cfg.vendor_id, allowed_methods=list(cfg.payment.methods))
        token = new_token("at")
        token_hash = self._token_hash(token)
        now = self.clock.now()
        expires = now + timedelta(seconds=cfg.access_token_ttl_seconds)
        with self.store.tx():
            self._ensure_unused(payment_reference)
            self.store.redeemed_insert(payment_reference, "access", utc_iso(now), token_hash)
            self.store.token_insert(token_hash, intent.payer_id, payment_reference, utc_iso(expires),
                                    expires.timestamp(), utc_iso(now))
        return AccessGrant(access_token=token, expires_at=utc_iso(expires), payer_id=intent.payer_id)

    def check_access(self, token: str) -> AccessContext | None:
        """The grant for a known, unexpired token; ``None`` otherwise."""
        row = self.store.token_get(self._token_hash(token))
        if row is None or row["expires_ts"] <= self.clock.now().timestamp():
            return None
        return AccessContext(payer_id=row["payer_id"], expires_at=row["expires_at"],
                             payment_reference=row["payment_reference"])

    # ================================================================= quotes

    def create_quote(self, p: CreateQuoteParams, payer_id: str) -> dict[str, Any]:
        """Validate every line, price the order and return a signed, price-locked quote.

        Any bad line → ``quote_rejected`` whose details are a ``QuoteRejection`` (per-line reason,
        availability, successor hint and up to three alternatives).
        """
        cfg = self.config
        pol = cfg.policies
        merged: dict[str, int] = {}
        for item in p.items:
            merged[item.sku] = merged.get(item.sku, 0) + item.quantity
        if len(merged) > pol.max_quote_lines:
            raise AshreError(ErrorCode.INVALID_REQUEST, f"at most {pol.max_quote_lines} lines per quote",
                             {"max_quote_lines": pol.max_quote_lines, "lines": len(merged)})
        country = p.ships_to
        cat = self.catalog
        with cat.lock:
            now = self.clock.now()
            holds = cat.holds(now)
            issues: list[QuoteLineIssue] = []
            lines: list[QuoteLine] = []
            subtotal = discount = money.ZERO
            for sku, qty in merged.items():
                row = cat.row(sku)
                if row is None:
                    issues.append(QuoteLineIssue(sku=sku, reason=QuoteIssueReason.NOT_FOUND,
                                                 message=f"no product with SKU {sku}"))
                    continue
                successor = cat.successor(sku, now)
                available = cat.available(row, holds)
                issue: QuoteLineIssue | None = None
                if qty > pol.max_quantity_per_line:
                    issue = QuoteLineIssue(sku=sku, reason=QuoteIssueReason.QUANTITY_LIMIT,
                                           message=f"{sku}: at most {pol.max_quantity_per_line} units per line",
                                           replaced_by=successor, requested=qty,
                                           max_quantity_per_line=pol.max_quantity_per_line)
                elif not lifecycle.is_purchasable(row, now):
                    issue = QuoteLineIssue(sku=sku, reason=QuoteIssueReason.NOT_PURCHASABLE,
                                           message=lifecycle.unavailable_reason(row, now), replaced_by=successor)
                elif country not in cat.ships_to(row):
                    issue = QuoteLineIssue(sku=sku, reason=QuoteIssueReason.SHIPS_TO_UNSUPPORTED,
                                           message=f"{sku} does not ship to {country}", replaced_by=successor)
                elif available < qty:
                    issue = QuoteLineIssue(sku=sku, reason=QuoteIssueReason.INSUFFICIENT_STOCK,
                                           message=f"{sku}: requested {qty}, available {available}",
                                           available=available, replaced_by=successor, requested=qty)
                if issue is not None:
                    if issue.reason != QuoteIssueReason.QUANTITY_LIMIT:
                        exclude = {sku} | ({successor} if successor else set())
                        issue.alternatives = cat.alternatives(row, country, qty, exclude, holds)
                    issues.append(issue)
                    continue
                unit = Decimal(row["price"])
                line_total = unit * qty
                line_discount = policy.line_discount(line_total, qty, cfg.volume_discounts)
                subtotal += line_total
                discount += line_discount
                deprecated = row["status"] == lifecycle.DEPRECATED
                lines.append(QuoteLine(
                    sku=sku, name=row["name"], quantity=qty, unit_price=money.format_amount(unit),
                    line_total=money.format_amount(line_total), line_discount=money.format_amount(line_discount),
                    product_version=row["version"], status=ProductStatus(row["status"]),
                    replaced_by=row["replaced_by"] if deprecated else None,
                    sunset_at=row["sunset_at"] if deprecated else None,
                    notice=lifecycle.deprecation_notice(row) if deprecated else None,
                ))
            if issues:
                raise AshreError(
                    ErrorCode.QUOTE_REJECTED, f"{len(issues)} of {len(merged)} line(s) cannot be quoted",
                    QuoteRejection(lines=issues).model_dump(mode="json"),
                )
            net = subtotal - discount
            shipping = policy.shipping_cost(cfg.shipping, country, net)
            expires = now + timedelta(seconds=pol.quote_ttl_seconds)
            quote = Quote(
                quote_id=new_id("qt"), vendor_id=cfg.vendor_id, catalog_version=cat.version(), currency=cfg.currency,
                ships_to=country, lines=lines, subtotal=money.format_amount(subtotal),
                discount=money.format_amount(discount), shipping=money.format_amount(shipping),
                total=money.format_amount(net + shipping), created_at=utc_iso(now), expires_at=utc_iso(expires),
                pay_to=cfg.pay_to, buyer_ref=p.buyer_ref,
            )
            body = self.keypair.sign(quote.model_dump(mode="json"))
            self.store.quote_insert(quote.quote_id, payer_id, body, quote.expires_at, expires.timestamp(),
                                    quote.created_at)
            return body

    def _quote_for(self, quote_id: str, payer_id: str) -> dict[str, Any]:
        row = self.store.quote_get(quote_id)
        if row is None or row["payer_id"] != payer_id:
            raise AshreError(ErrorCode.QUOTE_NOT_FOUND, f"no quote {quote_id}", {"quote_id": quote_id})
        return row

    @staticmethod
    def _ensure_quote_live(quote_row: dict[str, Any], now: datetime) -> None:
        if quote_row["expires_ts"] <= now.timestamp():
            raise AshreError(ErrorCode.QUOTE_EXPIRED, f"quote {quote_row['quote_id']} expired at "
                             f"{quote_row['expires_at']}; request a new quote",
                             {"quote_id": quote_row["quote_id"], "expires_at": quote_row["expires_at"]})

    def _ensure_lines_purchasable(self, lines: list[dict[str, Any]], now: datetime) -> None:
        bad = []
        for line in lines:
            row = self.catalog.row(line["sku"])
            if row is None or not lifecycle.is_purchasable(row, now):
                bad.append({"sku": line["sku"], "status": row["status"] if row else None,
                            "message": lifecycle.unavailable_reason(row, now) if row else "unknown SKU",
                            "replaced_by": self.catalog.successor(line["sku"], now) if row else None})
        if bad:
            raise AshreError(ErrorCode.NOT_PURCHASABLE,
                             f"{', '.join(b['sku'] for b in bad)} can no longer be purchased", {"lines": bad})

    # ================================================================= reservations

    def reserve(self, quote_id: str, payer_id: str) -> Reservation:
        """Hold stock for a quote.

        One held reservation per quote (a repeat returns it, even after the quote expired); at most
        ``max_held_reservations_per_payer`` held reservations per payer (``rate_limited``).
        """
        quote_row = self._quote_for(quote_id, payer_id)
        now = self.clock.now()
        lines = quote_row["body"]["lines"]
        with self.store.lock:
            with self.store.tx():
                self.store.reservations_expire(now.timestamp())
                existing = self.store.reservation_for_quote(quote_id, (ReservationStatus.HELD.value,
                                                                       ReservationStatus.CONSUMED.value))
                if existing is not None:
                    return self._reservation_model(existing)
                self._ensure_quote_live(quote_row, now)
                self._ensure_lines_purchasable(lines, now)
                cap = self.config.max_held_reservations_per_payer
                if self.store.reservations_held_by(payer_id, now.timestamp()) >= cap:
                    raise AshreError(ErrorCode.RATE_LIMITED,
                                     f"at most {cap} held reservations per payer; check out or let one expire",
                                     {"max_held_reservations": cap})
                holds = self.store.active_holds(now.timestamp())
                short = []
                for line in lines:
                    row = self.store.product_get(line["sku"])
                    available = max(0, int(row["stock"]) - holds.get(line["sku"], 0)) if row else 0
                    if available < line["quantity"]:
                        short.append({"sku": line["sku"], "requested": line["quantity"], "available": available})
                if short:
                    raise AshreError(ErrorCode.INSUFFICIENT_STOCK, "not enough stock to reserve this quote",
                                     {"lines": short})
                expires = now + timedelta(seconds=self.config.policies.reservation_ttl_seconds)
                res = {"reservation_id": new_id("rsv"), "quote_id": quote_id, "status": ReservationStatus.HELD.value,
                       "expires_at": utc_iso(expires),
                       "lines": [{"sku": ln["sku"], "quantity": ln["quantity"]} for ln in lines]}
                self.store.reservation_insert(res, payer_id, expires.timestamp(), utc_iso(now))
                return Reservation.model_validate(res)

    def _reservation_model(self, row: dict[str, Any]) -> Reservation:
        status = row["status"]
        if status == ReservationStatus.HELD.value and row["expires_ts"] <= self.clock.now().timestamp():
            status = ReservationStatus.EXPIRED.value
        return Reservation(reservation_id=row["reservation_id"], quote_id=row["quote_id"],
                           status=ReservationStatus(status), expires_at=row["expires_at"], lines=row["lines"])

    def get_reservation(self, reservation_id: str, payer_id: str) -> Reservation:
        """A reservation as the payer sees it (expiry evaluated lazily)."""
        row = self.store.reservation_get(reservation_id)
        if row is None or row["payer_id"] != payer_id:
            raise AshreError(ErrorCode.RESERVATION_NOT_FOUND, f"no reservation {reservation_id}",
                             {"reservation_id": reservation_id})
        return self._reservation_model(row)

    def _check_reservation(self, reservation_id: str, quote_id: str, payer_id: str, now: datetime) -> dict[str, Any]:
        row = self.store.reservation_get(reservation_id)
        if row is None or row["payer_id"] != payer_id or row["quote_id"] != quote_id:
            raise AshreError(ErrorCode.RESERVATION_NOT_FOUND, f"no reservation {reservation_id} for quote {quote_id}",
                             {"reservation_id": reservation_id, "quote_id": quote_id})
        if row["status"] != ReservationStatus.HELD.value or row["expires_ts"] <= now.timestamp():
            raise AshreError(ErrorCode.RESERVATION_EXPIRED,
                             f"reservation {reservation_id} is no longer held; reserve again or check out without it",
                             {"reservation_id": reservation_id, "status": row["status"],
                              "expires_at": row["expires_at"]})
        return row

    # ================================================================= checkout & orders

    def _replay(self, payer_id: str, key: str, request_hash: str) -> dict[str, Any] | None:
        prior = self.store.idem_get(payer_id, key)
        if prior is None:
            return None
        if prior["request_hash"] != request_hash:
            raise AshreError(ErrorCode.IDEMPOTENCY_CONFLICT,
                             "idempotency_key was already used with a different request",
                             {"idempotency_key": key, "order_id": prior["order_id"]})
        order = self.store.order_get(prior["order_id"])
        return order["body"] if order else None

    def _receipt(self, order: dict[str, Any], issued_at: str) -> dict[str, Any]:
        receipt = Receipt(
            receipt_id=new_id("rcpt"), order_id=order["order_id"], vendor_id=order["vendor_id"],
            quote_id=order["quote_id"], payer_id=order["payer_id"], lines=order["lines"], subtotal=order["subtotal"],
            discount=order["discount"], shipping=order["shipping"], total=order["total"], currency=order["currency"],
            payment_reference=order["payment_reference"], shipping_address=order["shipping_address"],
            issued_at=issued_at,
        )
        return self.keypair.sign(receipt.model_dump(mode="json"))

    async def checkout(self, p: CheckoutParams, payer_id: str) -> dict[str, Any]:
        """Place the order for a quote, paid by a verified order payment (PLAN §4.13).

        Idempotent per (payer, ``idempotency_key``). Honours locked prices until the quote expires,
        and beyond that while a held reservation exists. A ``processing`` payment (bank transfer)
        yields ``pending_payment`` without a receipt; ``order_status`` confirms it once settled.
        Vendor-side refusals of a valid payment refund it (``details.refunded``).
        """
        cfg = self.config
        request_hash = sha256_hex(canonical_json(p.model_dump(mode="json")))
        replay = self._replay(payer_id, p.idempotency_key, request_hash)
        if replay is not None:
            return replay

        quote_row = self._quote_for(p.quote_id, payer_id)
        quote = quote_row["body"]
        if p.shipping.country != quote["ships_to"]:
            raise AshreError(ErrorCode.SHIPS_TO_UNSUPPORTED,
                             f"shipping country {p.shipping.country} differs from the quote's {quote['ships_to']}",
                             {"shipping_country": p.shipping.country, "quote_ships_to": quote["ships_to"]})
        if p.callback_url:
            check_callback_url(p.callback_url, allow_private=cfg.allow_private_callbacks)
        if p.reservation_id:
            self._check_reservation(p.reservation_id, p.quote_id, payer_id, self.clock.now())

        self._ensure_unused(p.payment_reference)
        intent = await self._retrieve_payment(p.payment_reference)
        verify_intent(intent, amount=quote["total"], currency=quote["currency"], destination=cfg.payment.account_id,
                      purpose="order", vendor_id=cfg.vendor_id, quote_id=p.quote_id, allow_processing=True,
                      payer_id=payer_id, allowed_methods=list(cfg.payment.methods))
        try:
            return self._place_order(p, payer_id, quote_row, intent, request_hash)
        except AshreError as exc:
            if exc.code in REFUND_ON:
                raise await self._refund_backstop(exc, p.payment_reference) from None
            raise

    def _place_order(self, p: CheckoutParams, payer_id: str, quote_row: dict[str, Any], intent: PaymentIntent,
                     request_hash: str) -> dict[str, Any]:
        """Atomically re-check, commit stock and create the order (one ``BEGIN IMMEDIATE`` transaction)."""
        cfg = self.config
        quote = quote_row["body"]
        lines = quote["lines"]
        with self.store.lock:
            with self.store.tx():
                replay = self._replay(payer_id, p.idempotency_key, request_hash)
                if replay is not None:
                    return replay
                self._ensure_unused(p.payment_reference)
                prior = self.store.order_for_quote(p.quote_id)
                if prior is not None:
                    raise AshreError(ErrorCode.CONFLICT, f"quote {p.quote_id} was already ordered",
                                     {"quote_id": p.quote_id, "order_id": prior["order_id"]})
                now = self.clock.now()
                if p.reservation_id:
                    # A held reservation honours its quote: no expiry or lifecycle re-check (§4.13.3).
                    self._check_reservation(p.reservation_id, p.quote_id, payer_id, now)
                    self.store.reservation_set_status(p.reservation_id, ReservationStatus.CONSUMED.value)
                    holds: dict[str, int] = {}
                else:
                    self._ensure_quote_live(quote_row, now)
                    self._ensure_lines_purchasable(lines, now)
                    holds = self.store.active_holds(now.timestamp())
                short = []
                for line in lines:
                    row = self.store.product_get(line["sku"])
                    available = (int(row["stock"]) if row else 0) - holds.get(line["sku"], 0)
                    if available < line["quantity"]:
                        short.append({"sku": line["sku"], "requested": line["quantity"], "available": max(0, available)})
                if short:
                    raise AshreError(ErrorCode.INSUFFICIENT_STOCK, "not enough stock to fulfil this quote",
                                     {"lines": short})
                for line in lines:
                    row = self.store.product_get(line["sku"])
                    self.store.product_set_stock(line["sku"], int(row["stock"]) - int(line["quantity"]))

                at = utc_iso(now)
                settled = intent.status == PaymentIntentStatus.SUCCEEDED
                status = OrderStatus.CONFIRMED if settled else OrderStatus.PENDING_PAYMENT
                order = Order(
                    order_id=new_id("ord"), vendor_id=cfg.vendor_id, status=status, quote_id=p.quote_id,
                    payer_id=payer_id, lines=lines, subtotal=quote["subtotal"], discount=quote["discount"],
                    shipping=quote["shipping"], total=quote["total"], currency=quote["currency"],
                    payment_reference=p.payment_reference, shipping_address=p.shipping, created_at=at, updated_at=at,
                    status_history=[StatusChange(status=status, at=at,
                                                 note=None if settled else "awaiting payment settlement")],
                    order_token=secrets.token_urlsafe(32),
                ).model_dump(mode="json")
                if settled:
                    order["receipt"] = self._receipt(order, at)
                self.store.order_insert(order, p.callback_url)
                self.store.redeemed_insert(p.payment_reference, "order", at, order["order_id"])
                self.store.idem_insert(payer_id, p.idempotency_key, request_hash, order["order_id"], at)
            self.catalog.refresh(ln["sku"] for ln in lines)
        return order

    async def _refund_backstop(self, exc: AshreError, payment_reference: str) -> AshreError:
        """Refund a valid payment the vendor could not honour; return ``exc`` with ``details.refunded``."""
        details = {**exc.details, "payment_reference": payment_reference}
        try:
            await self.gateway.refund(payment_reference)
            details["refunded"] = True
        except Exception as refund_exc:  # e.g. a still-processing bank transfer cannot be refunded yet
            log.warning("refund of %s failed: %s", payment_reference, refund_exc)
            details["refunded"] = False
            details["refund_error"] = getattr(refund_exc, "message", None) or str(refund_exc) or type(refund_exc).__name__
        suffix = "; the payment was refunded" if details["refunded"] else "; the refund failed, contact the vendor"
        return AshreError(exc.code, exc.message + suffix, details)

    def _restore_stock(self, lines: list[dict[str, Any]]) -> None:
        for line in lines:
            row = self.store.product_get(line["sku"])
            if row is not None:
                self.store.product_set_stock(line["sku"], int(row["stock"]) + int(line["quantity"]))

    @staticmethod
    def _append_status(body: dict[str, Any], status: OrderStatus, at: str, note: str | None) -> None:
        """Record a status change; ``status_sequence`` always equals ``len(status_history)`` (M1.2)."""
        body["status"] = status.value
        body["updated_at"] = at
        body["status_history"].append({"status": status.value, "at": at, "note": note})
        body["status_sequence"] = len(body["status_history"])

    async def _recheck_payment(self, order_id: str) -> None:
        row = self.store.order_get(order_id)
        if row is None or row["status"] != OrderStatus.PENDING_PAYMENT.value:
            return
        try:
            intent = await self.gateway.retrieve(row["payment_reference"])
        except Exception as exc:  # leave the order pending; the buyer can ask again
            log.info("payment re-check for %s failed: %s", order_id, exc)
            return
        if intent.status not in (PaymentIntentStatus.SUCCEEDED, PaymentIntentStatus.FAILED,
                                 PaymentIntentStatus.REFUNDED):
            return
        with self.store.lock:
            with self.store.tx():
                cur = self.store.order_get(order_id)
                if cur is None or cur["status"] != OrderStatus.PENDING_PAYMENT.value:
                    return
                body = cur["body"]
                at = utc_iso(self.clock.now())
                if intent.status == PaymentIntentStatus.SUCCEEDED:
                    self._append_status(body, OrderStatus.CONFIRMED, at, "payment settled")
                    body["receipt"] = self._receipt(body, at)
                else:
                    self._append_status(body, OrderStatus.CANCELLED, at, f"payment {intent.status.value}")
                    self._restore_stock(body["lines"])
                self.store.order_update(body)
            self.catalog.refresh(ln["sku"] for ln in body["lines"])
        if cur["callback_url"]:
            await self._deliver_callback(body, cur["callback_url"])

    async def order_status(self, order_id: str, order_token: str) -> dict[str, Any]:
        """The order, authorized by its secret ``order_token`` (constant-time compare).

        Unknown orders and wrong tokens are indistinguishable (``not_found``). Re-checks the
        processor while ``pending_payment``.
        """
        row = self.store.order_get(order_id)
        expected = (row["body"].get("order_token") or "") if row else ""
        if row is None or not hmac.compare_digest(expected.encode("utf-8"), order_token.encode("utf-8")):
            raise AshreError(ErrorCode.NOT_FOUND, f"no order {order_id} for this order_token", {"order_id": order_id})
        if row["status"] == OrderStatus.PENDING_PAYMENT.value:
            await self._recheck_payment(order_id)
            row = self.store.order_get(order_id) or row
        return row["body"]

    # ================================================================= merchant operations

    def _admin_order_view(self, row: dict[str, Any]) -> dict[str, Any]:
        return {**_public_order(row["body"]), "callback_url": row["callback_url"],
                "callbacks": self.store.callbacks_for(row["order_id"])}

    def admin_orders(self, status: str | None, page: int, page_size: int) -> dict[str, Any]:
        """Back-office order list (newest first) with callback delivery history."""
        total, rows = self.store.orders_list(status, page_size, (page - 1) * page_size)
        return {"total": total, "page": page, "page_size": page_size,
                "items": [self._admin_order_view(r) for r in rows]}

    def admin_order(self, order_id: str) -> dict[str, Any]:
        row = self.store.order_get(order_id)
        if row is None:
            raise AshreError(ErrorCode.NOT_FOUND, f"no order {order_id}", {"order_id": order_id})
        return self._admin_order_view(row)

    async def set_order_status(self, order_id: str, status: OrderStatus, *, note: str | None = None,
                               tracking_number: str | None = None) -> dict[str, Any]:
        """Merchant moves an order (packed/shipped/delivered/cancelled) and the buyer gets a signed callback.

        Returns ``{"order": Order, "callback": {attempted, delivered, http_status, sequence, error, ...}}``
        (console-ux §12.7); ``attempted`` is false when the order has no callback URL.
        """
        status = OrderStatus(status)
        with self.store.lock:
            with self.store.tx():
                row = self.store.order_get(order_id)
                if row is None:
                    raise AshreError(ErrorCode.NOT_FOUND, f"no order {order_id}", {"order_id": order_id})
                current = OrderStatus(row["status"])
                if status not in ORDER_TRANSITIONS[current]:
                    raise AshreError(ErrorCode.CONFLICT, f"cannot move order from {current.value} to {status.value}",
                                     {"order_id": order_id, "from": current.value, "to": status.value,
                                      "allowed": sorted(s.value for s in ORDER_TRANSITIONS[current])})
                body = row["body"]
                if tracking_number:
                    body["tracking_number"] = tracking_number
                self._append_status(body, status, utc_iso(self.clock.now()), note)
                if status == OrderStatus.CANCELLED:
                    self._restore_stock(body["lines"])
                self.store.order_update(body)
            if status == OrderStatus.CANCELLED:
                self.catalog.refresh(ln["sku"] for ln in body["lines"])
        if row["callback_url"]:
            delivery = await self._deliver_callback(body, row["callback_url"])
        else:
            delivery = {"attempted": False, "delivered": False, "http_status": None, "sequence": None, "error": None}
        return {"order": _public_order(body), "callback": delivery}

    def _http_client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=self.config.callback_timeout_seconds, follow_redirects=False)
        return self._http

    async def _deliver_callback(self, order: dict[str, Any], url: str) -> dict[str, Any]:
        """POST a signed ``OrderCallback`` (no redirects, short timeout); record and return the outcome.

        ``sequence`` is the order's ``status_sequence`` for the change being reported: the checkout
        status is 1, so the first callback carries 2. Never raises.
        """
        at = utc_iso(self.clock.now())
        sequence = int(order.get("status_sequence") or len(order["status_history"]))
        callback = OrderCallback(event_id=new_id("evt"), sequence=sequence,
                                 order_id=order["order_id"], vendor_id=self.config.vendor_id,
                                 status=OrderStatus(order["status"]), at=at,
                                 tracking_number=order.get("tracking_number"))
        body = self.keypair.sign(callback.model_dump(mode="json"))
        http_status: int | None = None
        error: str | None = None
        try:
            check_callback_url(url, allow_private=self.config.allow_private_callbacks)
            resp = await self._http_client().post(
                url, json=body, timeout=self.config.callback_timeout_seconds, follow_redirects=False,
                headers={"X-Ashre-Vendor": self.config.vendor_id, "X-Ashre-Event": callback.event},
            )
            http_status = resp.status_code
            if not 200 <= resp.status_code < 300:
                error = f"HTTP {resp.status_code}"
        except AshreError as exc:
            error = exc.message
        except Exception as exc:  # unreachable receiver, timeout, bad URL, ...
            error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        delivered = error is None
        try:
            self.store.callback_insert(order["order_id"], url, order["status"], at, delivered, http_status, error)
        except Exception:  # recording must never break the admin action
            log.exception("could not record callback delivery for %s", order["order_id"])
        return {"attempted": True, "delivered": delivered, "http_status": http_status, "sequence": sequence,
                "error": error, "event_id": callback.event_id, "url": url, "status": order["status"], "at": at,
                "callback": body}

    def stats(self) -> dict[str, Any]:
        """Merchant dashboard numbers (console-ux §12.7): ``catalog`` (``CatalogStats``), ``orders``
        (``count`` and non-zero ``by_status``), ``revenue`` (paid orders), ``policies``; plus
        ``feed``, ``lifecycle``, ``categories``, ``inventory`` and ``access`` details."""
        cat = self.catalog
        now = self.clock.now()
        with cat.lock:
            rows = cat.rows()
            holds = cat.holds(now)
            stats = cat.stats()
            past_sunset = sum(1 for r in rows if lifecycle.is_past_sunset(r, now))
            units = sum(int(r["stock"]) for r in rows if r["status"] != lifecycle.DISCONTINUED)
            out_of_stock = sum(1 for r in rows if r["status"] != lifecycle.DISCONTINUED and cat.available(r, holds) <= 0)
            by_status = self.store.order_totals_by_status()
            orders = {s.value: by_status[s.value][0] for s in OrderStatus if by_status.get(s.value, (0, []))[0]}
            revenue = sum((Decimal(t) for s in PAID_STATUSES for t in by_status.get(s.value, (0, []))[1]), money.ZERO)
            return {
                "vendor_id": self.config.vendor_id,
                "name": self.config.name,
                "catalog": stats.model_dump(mode="json"),
                "orders": {"count": sum(orders.values()), "by_status": orders},
                "revenue": {"total": money.format_amount(revenue), "currency": self.config.currency},
                "policies": self.config.policies.model_dump(mode="json"),
                "feed": {"events_retained": self.store.event_count(),
                         "oldest_retained_version": cat.oldest_retained_version()},
                "lifecycle": {"past_sunset": past_sunset},
                "categories": [c.model_dump() for c in cat.category_counts()],
                "inventory": {"units_in_stock": units, "units_held": sum(holds.values()), "out_of_stock": out_of_stock,
                              "active_reservations": self.store.reservations_active_count(now.timestamp())},
                "access": {"active_tokens": self.store.tokens_active(now.timestamp())},
            }

    def update_policies(self, **changes: Any) -> Policies:
        """Change lifecycle/commercial policies at runtime (e.g. shrink ``feed_retention_events``).

        Validated as a whole ``Policies``; the manifest and ``catalog_info`` reflect the change at
        once, and a smaller feed retention prunes old events immediately.
        """
        unknown = sorted(set(changes) - set(Policies.model_fields))
        if unknown:
            raise AshreError(ErrorCode.INVALID_REQUEST, f"unknown policies: {', '.join(unknown)}", {"fields": unknown})
        try:
            policies = Policies.model_validate({**self.config.policies.model_dump(), **changes})
        except ValueError as exc:
            raise AshreError(ErrorCode.INVALID_REQUEST, "invalid policies", {"error": str(exc)}) from None
        with self.catalog.lock:
            self.config.policies = policies
            self.catalog.prune()
        return policies
