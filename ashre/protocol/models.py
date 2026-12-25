"""ASHRE v0.2 wire models (the binding contract).

Conventions
-----------
* ``Params`` models validate **inputs** (tool arguments, admin bodies, seeds): unknown fields are
  rejected so client mistakes surface as ``invalid params``.
* ``Model`` models describe **outputs**: unknown fields are kept (forward compatible) so a signed
  object survives a parse/dump round trip unchanged.
* Money is a two-decimal string (``Money``), timestamps are ISO-8601 strings (``Timestamp``),
  countries are ISO 3166-1 alpha-2 (``Country``). No floats in anything that is signed.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, WithJsonSchema, field_validator, model_validator

from . import money as _money
from .clock import parse_iso
from .version import PROTOCOL_VERSION

# --------------------------------------------------------------------------- scalar types

VENDOR_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SKU_RE = re.compile(r"^[A-Z0-9][A-Z0-9-]{2,47}$")
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _money_before(v: Any) -> Any:
    if v is None:
        return v
    return _money.normalize(v)


def _upper(v: Any) -> Any:
    return v.strip().upper() if isinstance(v, str) else v


def _check_iso(v: str) -> str:
    if not isinstance(v, str) or not v.endswith("Z"):
        raise ValueError("timestamps must be ISO-8601 UTC ending in 'Z', e.g. 2027-01-15T10:00:00.000Z")
    parse_iso(v)
    return v


def _check_vendor_id(v: str) -> str:
    if not VENDOR_ID_RE.fullmatch(v) or len(v) > 64:
        raise ValueError("vendor_id must be lowercase-hyphenated (a-z, 0-9, '-'), at most 64 chars")
    return v


def _check_sku(v: str) -> str:
    if not SKU_RE.fullmatch(v):
        raise ValueError("sku must match ^[A-Z0-9][A-Z0-9-]{2,47}$")
    return v


def _check_country(v: str) -> str:
    if not COUNTRY_RE.fullmatch(v):
        raise ValueError("country must be an ISO 3166-1 alpha-2 code, e.g. 'FI'")
    return v


def _check_currency(v: str) -> str:
    return _money.check_currency(v)


def _check_slug(v: str) -> str:
    if not SLUG_RE.fullmatch(v) or len(v) > 64:
        raise ValueError("must be a lowercase slug, e.g. 'rain-jackets'")
    return v


def _check_http_url(v: str) -> str:
    u = urlparse(v)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("must be an absolute http(s) URL")
    if u.username is not None or u.password is not None:
        raise ValueError("URLs must not contain credentials (user:pass@)")
    return v


def _filter_money_before(v: Any) -> Any:
    if v is None:
        return v
    return _money.format_amount(_money.parse_filter_amount(v))


# JSON Schema annotations describe the canonical wire form (what conformant peers send), so the exported
# schemas and MCP inputSchemas carry real patterns. Validation stays as implemented by the validators.
MONEY_PATTERN = r"^[0-9]{1,12}\.[0-9]{2}$"
TIMESTAMP_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$"

Money = Annotated[str, BeforeValidator(_money_before),
                  WithJsonSchema({"type": "string", "pattern": MONEY_PATTERN, "examples": ["18.00"]})]
FilterMoney = Annotated[str, BeforeValidator(_filter_money_before),
                        WithJsonSchema({"anyOf": [{"type": "string", "pattern": r"^[0-9]{1,12}(\.[0-9]{1,2})?$"},
                                                  {"type": "number", "minimum": 0}]})]
"""Search-filter amounts: like ``Money`` but also accepts JSON numbers (rounded to cents)."""
Timestamp = Annotated[str, AfterValidator(_check_iso),
                      WithJsonSchema({"type": "string", "format": "date-time", "pattern": TIMESTAMP_PATTERN})]
VendorId = Annotated[str, AfterValidator(_check_vendor_id),
                     WithJsonSchema({"type": "string", "pattern": VENDOR_ID_RE.pattern, "maxLength": 64})]
Sku = Annotated[str, BeforeValidator(_upper), AfterValidator(_check_sku),
                WithJsonSchema({"type": "string", "pattern": SKU_RE.pattern})]
Country = Annotated[str, BeforeValidator(_upper), AfterValidator(_check_country),
                    WithJsonSchema({"type": "string", "pattern": COUNTRY_RE.pattern})]
Currency = Annotated[str, BeforeValidator(_upper), AfterValidator(_check_currency),
                     WithJsonSchema({"type": "string", "enum": sorted(_money.SUPPORTED_CURRENCIES)})]
Slug = Annotated[str, AfterValidator(_check_slug),
                 WithJsonSchema({"type": "string", "pattern": SLUG_RE.pattern, "maxLength": 64})]
HttpUrl = Annotated[str, AfterValidator(_check_http_url)]
AttributeValue = str | int | float | bool
PaymentMethod = Literal["card", "upi", "bank_transfer"]


class Model(BaseModel):
    """Output model: unknown fields are preserved."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)


class Params(BaseModel):
    """Input model: unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# --------------------------------------------------------------------------- signatures & keys


class Signature(Model):
    alg: Literal["Ed25519"] = "Ed25519"
    kid: str
    value: str


class Jwk(Model):
    """Public Ed25519 key. Private material (``d``) is refused; ``kid`` must match ``x``."""

    kty: Literal["OKP"] = "OKP"
    crv: Literal["Ed25519"] = "Ed25519"
    x: str
    kid: str

    @model_validator(mode="after")
    def _public_and_consistent(self) -> "Jwk":
        from .crypto import public_key_from_jwk  # local import: crypto does not import models
        from .errors import SignatureInvalid

        try:
            public_key_from_jwk(self.model_dump(mode="json"))
        except SignatureInvalid as exc:
            raise ValueError(str(exc)) from exc
        return self


# --------------------------------------------------------------------------- vendor manifest


class AccessTerms(Model):
    """What paid catalog access costs (the HTTP 402 price)."""

    price: Money
    currency: Currency
    token_ttl_seconds: int = Field(default=3600, ge=60, le=86400)


class PaymentTerms(Model):
    """Where and how buyers pay this vendor."""

    provider: str = "ashre-pay-sim"
    account_id: str = Field(min_length=3, max_length=64)
    methods: list[PaymentMethod] = Field(default_factory=lambda: ["card"], min_length=1)
    psp_url: HttpUrl | None = None


class PayTo(Model):
    """Payment destination stamped into challenges and quotes."""

    provider: str
    account_id: str
    psp_url: str | None = None


class Policies(Model):
    quote_ttl_seconds: int = Field(default=900, ge=30, le=86400)
    reservation_ttl_seconds: int = Field(default=600, ge=30, le=86400)
    deprecation_notice_days: int = Field(default=30, ge=0, le=3650)
    feed_retention_events: int = Field(default=5000, ge=10)
    max_quote_lines: int = Field(default=50, ge=1, le=500)
    max_quantity_per_line: int = Field(default=1000, ge=1)
    returns: str | None = None


Profile = Literal["checkout", "catalog"]
"""``checkout``: the full protocol (paid access, signed quotes, reservations, checkout, orders).
``catalog``: listing level 1 (v0.3 draft) — five free catalog tools, product links to the merchant's own
webshop, no payments. See ``spec/ashre-v0.3-catalog-profile.md``."""


class CatalogStats(Model):
    version: int = Field(ge=0)
    product_count: int = Field(ge=0)
    active_count: int = Field(ge=0)
    deprecated_count: int = Field(default=0, ge=0)
    discontinued_count: int = Field(default=0, ge=0)
    digest: str
    updated_at: Timestamp | None = None


class VendorManifest(Model):
    """Served at ``{origin}/.well-known/ashre.json`` and submitted to the registry."""

    schema_version: Literal["0.2.0"] = PROTOCOL_VERSION  # type: ignore[assignment]
    vendor_id: VendorId
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    categories: list[Slug] = Field(min_length=1)
    ships_to: list[Country] = Field(min_length=1)
    currency: Currency
    mcp_endpoint: HttpUrl
    profile: Profile = "checkout"
    access: AccessTerms | None = None
    """Required in the checkout profile; absent in the catalog profile (no paid access)."""
    payment: PaymentTerms | None = None
    """Required in the checkout profile; absent in the catalog profile (shoppers pay on the webshop)."""
    public_key: Jwk
    policies: Policies = Field(default_factory=Policies)
    catalog: CatalogStats | None = None
    contact_email: str | None = None
    homepage: str | None = None
    """The merchant's webshop. Required in the catalog profile, where the registry checks that the shop
    declares this listing (shop-ownership proof, ASHRE-CAT-004)."""
    operator: str | None = Field(default=None, max_length=120)
    """Who runs the endpoint for the merchant (e.g. ``ashre-hosted``); informational."""
    verified: bool = False
    """Informational only: set by the registry in its records; ignored on input."""

    @model_validator(mode="after")
    def _consistency(self) -> "VendorManifest":
        if not self.public_key.kid.startswith(f"{self.vendor_id}#"):
            raise ValueError("public_key.kid must start with '<vendor_id>#'")
        if self.profile == "checkout":
            if self.access is None or self.payment is None:
                raise ValueError("a checkout-profile manifest needs access and payment terms")
            if self.access.currency != self.currency:
                raise ValueError("access.currency must equal the manifest currency")
        else:
            if self.access is not None or self.payment is not None:
                raise ValueError("a catalog-profile manifest has no access or payment terms")
            if not self.homepage:
                raise ValueError("a catalog-profile manifest needs homepage (the merchant's webshop)")
            _check_http_url(self.homepage)
        return self

    @property
    def origin(self) -> str:
        u = urlparse(self.mcp_endpoint)
        return f"{u.scheme}://{u.netloc}"

    @property
    def well_known_url(self) -> str:
        return f"{self.origin}/.well-known/ashre.json"

    @property
    def challenge_url(self) -> str:
        return f"{self.origin}/.well-known/ashre/challenge"


class ChallengeRequest(Params):
    nonce: str = Field(min_length=16, max_length=128)
    audience: str | None = Field(default=None, max_length=200)
    """Identifies the registry asking (e.g. its base URL); echoed in the signed response."""


class ChallengeResponse(Model):
    """Signed by the vendor key to prove key possession during registry verification.

    ``mcp_endpoint`` comes from the vendor's **own configuration**, never from the request: a
    registry rejects responses whose endpoint differs from the one being verified, which defeats an
    attacker who relays the challenge to the genuine vendor (R0-01).
    """

    object: Literal["challenge_response"] = "challenge_response"
    vendor_id: str
    nonce: str
    purpose: Literal["ashre-registry-verification"] = "ashre-registry-verification"
    mcp_endpoint: str
    audience: str | None = None
    signed_at: Timestamp
    signature: Signature | None = None


# --------------------------------------------------------------------------- products & catalog


class ProductStatus(StrEnum):
    ACTIVE = "active"
    DEPRECATED = "deprecated"
    DISCONTINUED = "discontinued"


class ProductInput(Params):
    """A product as authored by a merchant (admin API, CSV/JSON import, seed datasets)."""

    sku: Sku
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=4000)
    category: Slug
    tags: list[str] = Field(default_factory=list, max_length=30)
    brand: str | None = Field(default=None, max_length=80)
    price: Money
    currency: Currency
    stock: int = Field(default=0, ge=0)
    attributes: dict[str, AttributeValue] = Field(default_factory=dict)
    ships_to: list[Country] | None = None
    family: str | None = Field(default=None, max_length=80)
    url: HttpUrl | None = Field(default=None, max_length=2048)
    """The product's page on the merchant's own webshop (required in the catalog profile)."""

    @field_validator("tags")
    @classmethod
    def _tags_lower(cls, v: list[str]) -> list[str]:
        return [t.strip().lower() for t in v if t.strip()]


class Product(Model):
    """A published product, including lifecycle state. Every SKU ever published stays resolvable."""

    sku: str
    name: str
    description: str = ""
    category: str
    tags: list[str] = Field(default_factory=list)
    brand: str | None = None
    price: Money
    currency: str
    stock: int = 0
    available: int = 0
    in_stock: bool = False
    purchasable: bool = False
    attributes: dict[str, AttributeValue] = Field(default_factory=dict)
    ships_to: list[str] = Field(default_factory=list)
    family: str | None = None
    url: str | None = None
    status: ProductStatus = ProductStatus.ACTIVE
    version: int = Field(default=1, ge=1)
    replaced_by: str | None = None
    deprecated_at: Timestamp | None = None
    sunset_at: Timestamp | None = None
    discontinued_at: Timestamp | None = None
    lifecycle_note: str | None = None
    created_at: Timestamp
    updated_at: Timestamp


class ProductSummary(Model):
    """Compact search hit."""

    sku: str
    name: str
    category: str
    brand: str | None = None
    price: Money
    currency: str
    status: ProductStatus
    in_stock: bool
    available: int
    replaced_by: str | None = None
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    attributes: dict[str, AttributeValue] = Field(default_factory=dict)
    score: float | None = None
    url: str | None = None


class EventType(StrEnum):
    ADDED = "product.added"
    UPDATED = "product.updated"
    PRICE_CHANGED = "product.price_changed"
    DEPRECATED = "product.deprecated"
    DISCONTINUED = "product.discontinued"
    REACTIVATED = "product.reactivated"


class CatalogEvent(Model):
    """One catalog-content change. ``version`` is the catalog version this event produced."""

    version: int = Field(ge=1)
    type: EventType
    sku: str
    product_version: int = Field(ge=1)
    at: Timestamp
    changes: dict[str, list[Any]] = Field(default_factory=dict)
    replaced_by: str | None = None


class CategoryCount(Model):
    name: str
    count: int


class CatalogInfo(Model):
    vendor_id: str
    name: str
    description: str | None = None
    currency: str
    ships_to: list[str]
    protocol_version: str = PROTOCOL_VERSION
    catalog: CatalogStats
    categories: list[CategoryCount] = Field(default_factory=list)
    profile: Profile = "checkout"
    access: AccessTerms | None = None
    payment: PaymentTerms | None = None
    policies: Policies
    homepage: str | None = None
    operator: str | None = None


# --------------------------------------------------------------------------- tool params & results

SortOrder = Literal["relevance", "price_asc", "price_desc", "newest", "name"]


class CatalogInfoParams(Params):
    pass


class RedeemAccessParams(Params):
    payment_reference: str = Field(min_length=1, max_length=128)


class AccessGrant(Model):
    access_token: str
    token_type: Literal["Bearer"] = "Bearer"
    expires_at: Timestamp
    payer_id: str
    scope: str = "catalog:read orders:write"


class SearchParams(Params):
    query: str | None = Field(default=None, max_length=200)
    category: str | None = Field(default=None, max_length=64)
    min_price: FilterMoney | None = None
    max_price: FilterMoney | None = None
    in_stock: bool = False
    include_deprecated: bool = False
    ships_to: Country | None = None
    sort: SortOrder = "relevance"
    page: int = Field(default=1, ge=1, le=10000)
    page_size: int = Field(default=20, ge=1, le=50)


class SearchResult(Model):
    total: int
    page: int
    page_size: int
    catalog_version: int
    results: list[ProductSummary]


class GetProductParams(Params):
    sku: Sku


class ListProductsParams(Params):
    cursor: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=100, ge=1, le=200)
    include_inactive: bool = True


class ProductPage(Model):
    items: list[Product]
    next_cursor: str | None = None
    catalog_version: int


class CatalogChangesParams(Params):
    since_version: int = Field(ge=0)
    limit: int = Field(default=500, ge=1, le=500)


class ChangeFeed(Model):
    """Events with ``version > from_version`` in ascending order (see PLAN §4.8 for exact rules)."""

    from_version: int
    to_version: int
    current_version: int
    oldest_retained_version: int = 0
    events: list[CatalogEvent]
    has_more: bool
    resync_required: bool = False


class QuoteItem(Params):
    sku: Sku
    quantity: int = Field(ge=1, le=100000)


class CreateQuoteParams(Params):
    items: list[QuoteItem] = Field(min_length=1, max_length=500)
    ships_to: Country
    buyer_ref: str | None = Field(default=None, max_length=128)


class QuoteLine(Model):
    """One quoted line. Invariants: ``line_total = quantity × unit_price``; ``line_discount`` is the
    volume discount on this line (half-up to cents)."""

    sku: str
    name: str
    quantity: int
    unit_price: Money
    line_total: Money
    line_discount: Money = "0.00"
    product_version: int
    status: ProductStatus
    replaced_by: str | None = None
    sunset_at: Timestamp | None = None
    notice: str | None = None


class QuoteIssueReason(StrEnum):
    NOT_FOUND = "not_found"
    NOT_PURCHASABLE = "not_purchasable"
    INSUFFICIENT_STOCK = "insufficient_stock"
    SHIPS_TO_UNSUPPORTED = "ships_to_unsupported"
    QUANTITY_LIMIT = "quantity_limit"


class QuoteLineIssue(Model):
    """Why one requested line could not be quoted."""

    sku: str
    reason: QuoteIssueReason
    message: str
    available: int | None = None
    replaced_by: str | None = None
    alternatives: list[str] = Field(default_factory=list)


class QuoteRejection(Model):
    """``details`` of a ``quote_rejected`` error: one entry per line that could not be quoted."""

    lines: list[QuoteLineIssue]


class Quote(Model):
    """A signed, price-locked offer. Prices hold until ``expires_at``.

    Invariants: ``subtotal = Σ line_total``; ``discount = Σ line_discount``;
    ``total = subtotal − discount + shipping``.
    """

    object: Literal["quote"] = "quote"
    quote_id: str
    vendor_id: str
    catalog_version: int
    currency: str
    ships_to: str
    lines: list[QuoteLine]
    subtotal: Money
    discount: Money
    shipping: Money
    total: Money
    created_at: Timestamp
    expires_at: Timestamp
    pay_to: PayTo
    buyer_ref: str | None = None
    signature: Signature | None = None


class ReserveParams(Params):
    quote_id: str = Field(min_length=1, max_length=64)


class ReservationStatus(StrEnum):
    HELD = "held"
    CONSUMED = "consumed"
    RELEASED = "released"
    EXPIRED = "expired"


class ReservationLine(Model):
    sku: str
    quantity: int


class Reservation(Model):
    reservation_id: str
    quote_id: str
    status: ReservationStatus
    expires_at: Timestamp
    lines: list[ReservationLine]


class ShippingAddress(Params):
    name: str = Field(min_length=1, max_length=120)
    line1: str = Field(min_length=1, max_length=200)
    line2: str | None = Field(default=None, max_length=200)
    city: str = Field(min_length=1, max_length=100)
    postal_code: str = Field(min_length=1, max_length=20)
    country: Country


class CheckoutParams(Params):
    quote_id: str = Field(min_length=1, max_length=64)
    reservation_id: str | None = Field(default=None, max_length=64)
    payment_reference: str = Field(min_length=1, max_length=128)
    shipping: ShippingAddress
    idempotency_key: str = Field(min_length=8, max_length=128)
    callback_url: HttpUrl | None = None


class OrderStatus(StrEnum):
    PENDING_PAYMENT = "pending_payment"
    CONFIRMED = "confirmed"
    PACKED = "packed"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


class StatusChange(Model):
    status: OrderStatus
    at: Timestamp
    note: str | None = None


class Receipt(Model):
    """Signed proof of a paid order."""

    object: Literal["receipt"] = "receipt"
    receipt_id: str
    order_id: str
    vendor_id: str
    quote_id: str
    payer_id: str
    lines: list[QuoteLine]
    subtotal: Money
    discount: Money
    shipping: Money
    total: Money
    currency: str
    payment_reference: str
    shipping_address: ShippingAddress
    issued_at: Timestamp
    signature: Signature | None = None


class Order(Model):
    order_id: str
    vendor_id: str
    status: OrderStatus
    quote_id: str
    payer_id: str
    lines: list[QuoteLine]
    subtotal: Money
    discount: Money
    shipping: Money
    total: Money
    currency: str
    payment_reference: str
    shipping_address: ShippingAddress
    created_at: Timestamp
    updated_at: Timestamp
    receipt: Receipt | None = None
    tracking_number: str | None = None
    status_history: list[StatusChange] = Field(default_factory=list)
    order_token: str | None = None
    """Secret capability returned by ``checkout``; required by ``order_status`` (which is free)."""
    status_sequence: int = Field(default=1, ge=1)
    """Sequence number of the current status: 1 for the status set at checkout (``confirmed`` or
    ``pending_payment``), +1 for every later change. Equals ``len(status_history)``. Callbacks
    carry the sequence of the change they report, so the first callback has sequence 2."""


class OrderStatusParams(Params):
    order_id: str = Field(min_length=1, max_length=64)
    order_token: str = Field(min_length=16, max_length=128)


class OrderCallback(Model):
    """Pushed by the vendor to a checkout's ``callback_url``; signed with the vendor key.

    ``sequence`` increases by one per status change of the order; receivers ignore callbacks whose
    sequence is not greater than the last applied one (replay protection, R0-11).
    """

    object: Literal["order_callback"] = "order_callback"
    event: Literal["order.status_changed"] = "order.status_changed"
    event_id: str
    sequence: int = Field(ge=1)
    order_id: str
    vendor_id: str
    status: OrderStatus
    at: Timestamp
    tracking_number: str | None = None
    signature: Signature | None = None


class PaymentChallenge(Model):
    """Body (``error.data``) of an HTTP 402 response from a gated tool."""

    error: Literal["payment_required"] = "payment_required"
    vendor_id: str
    purpose: Literal["access"] = "access"
    price: Money
    currency: str
    pay_to: PayTo
    methods: list[PaymentMethod]
    redeem_tool: str = "redeem_access"
    token_ttl_seconds: int
    description: str = ""


# --------------------------------------------------------------------------- registry


class VendorStatus(StrEnum):
    PENDING = "pending"
    VERIFIED = "verified"
    FAILED = "failed"
    SUSPENDED = "suspended"


class HealthReport(Model):
    status: Literal["healthy", "degraded", "unreachable", "unknown"]
    latency_ms: float | None = None
    checked_at: Timestamp
    detail: str | None = None


class VendorRecord(Model):
    vendor_id: str
    status: VendorStatus
    verified: bool
    manifest: VendorManifest
    registered_at: Timestamp
    updated_at: Timestamp
    verified_at: Timestamp | None = None
    verification_error: str | None = None
    health: HealthReport | None = None
    catalog: CatalogStats | None = None
    score: float | None = None


class DiscoverResult(Model):
    count: int
    total: int | None = None
    """Matches before ``limit`` was applied."""
    vendors: list[VendorRecord]


class KeySet(Model):
    vendor_id: str
    keys: list[Jwk]


# --------------------------------------------------------------------------- payment processor


class PaymentIntentStatus(StrEnum):
    REQUIRES_CONFIRMATION = "requires_confirmation"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    REFUNDED = "refunded"


class PaymentIntentCreate(Params):
    amount_minor: int = Field(gt=0)
    currency: Currency
    destination: str = Field(min_length=3, max_length=64)
    method: PaymentMethod = "card"
    payer_id: str = Field(min_length=1, max_length=128)
    metadata: dict[str, str] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, max_length=128)


class PaymentIntent(Model):
    id: str
    amount_minor: int
    currency: str
    destination: str
    method: PaymentMethod
    payer_id: str
    metadata: dict[str, str] = Field(default_factory=dict)
    status: PaymentIntentStatus
    created_at: Timestamp
    updated_at: Timestamp
    failure_reason: str | None = None

    def amount(self):  # -> Decimal
        """The amount as a Decimal in major units."""
        return _money.from_minor(self.amount_minor, self.currency)
