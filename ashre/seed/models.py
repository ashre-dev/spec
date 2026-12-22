"""Seed-data contract shared by the design agent (datasets) and the vendor platform (loader).

A vendor's seed is a ``SeedCatalog``: a ``VendorProfile`` (identity, terms, commercial policy)
plus a list of ``ProductInput``. Lifecycle demo scenarios are ``RefreshPlan`` objects applied in
order: additions → price_changes → deprecations → discontinuations.
"""

from __future__ import annotations

from pydantic import Field

from ..protocol.models import Country, Currency, Money, Params, PaymentMethod, ProductInput, Sku, Slug, Timestamp, VendorId


class ShippingPolicy(Params):
    """Flat shipping per order, optionally free above a subtotal, with per-country overrides."""

    flat: Money = "0.00"
    free_over: Money | None = None
    per_country: dict[Country, Money] = Field(default_factory=dict)


class VolumeTier(Params):
    """Percent off a line's unit price when that line's quantity is at least ``min_quantity``."""

    min_quantity: int = Field(ge=2)
    percent: int = Field(ge=1, le=90)


class PolicyOverrides(Params):
    """Optional overrides for ``ashre.protocol.models.Policies``."""

    quote_ttl_seconds: int | None = None
    reservation_ttl_seconds: int | None = None
    deprecation_notice_days: int | None = None
    feed_retention_events: int | None = None
    max_quote_lines: int | None = None
    max_quantity_per_line: int | None = None
    returns: str | None = None

    def as_dict(self) -> dict:
        return self.model_dump(exclude_none=True)


class VendorProfile(Params):
    vendor_id: VendorId
    name: str
    description: str
    categories: list[Slug] = Field(min_length=1)
    ships_to: list[Country] = Field(min_length=1)
    currency: Currency = "EUR"
    access_price: Money = "0.05"
    account_id: str
    contact_email: str | None = None
    homepage: str | None = None
    payment_methods: list[PaymentMethod] = Field(default_factory=lambda: ["card", "upi", "bank_transfer"], min_length=1)
    shipping: ShippingPolicy = Field(default_factory=ShippingPolicy)
    volume_discounts: list[VolumeTier] = Field(default_factory=list)
    policies: PolicyOverrides = Field(default_factory=PolicyOverrides)


class SeedCatalog(Params):
    profile: VendorProfile
    products: list[ProductInput]


class PriceChange(Params):
    sku: Sku
    price: Money


class LifecycleOp(Params):
    sku: Sku
    replaced_by: Sku | None = None
    reason: str = ""
    sunset_at: Timestamp | None = None
    """Deprecations only; defaults to now + the vendor's deprecation notice period."""


class RefreshPlan(Params):
    """A batch of catalog changes, e.g. a seasonal range refresh."""

    name: str
    vendor_id: VendorId
    additions: list[ProductInput] = Field(default_factory=list)
    price_changes: list[PriceChange] = Field(default_factory=list)
    deprecations: list[LifecycleOp] = Field(default_factory=list)
    discontinuations: list[LifecycleOp] = Field(default_factory=list)
