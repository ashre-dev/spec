"""Seed-data contract shared by the design agent (datasets) and the vendor platform (loader).

A vendor's seed is a ``SeedCatalog``: a ``VendorProfile`` (identity, terms, commercial policy)
plus a list of ``ProductInput``. Lifecycle demo scenarios are ``RefreshPlan`` objects applied in
order: additions → price_changes → deprecations → discontinuations.
"""

from __future__ import annotations

from pydantic import Field

from ..protocol.models import Country, Currency, Money, Params, ProductInput, Sku, Slug, VendorId


class ShippingPolicy(Params):
    """Flat shipping per order, optionally free above a subtotal, with per-country overrides."""

    flat: Money = "0.00"
    free_over: Money | None = None
    per_country: dict[str, Money] = Field(default_factory=dict)


class VolumeTier(Params):
    """Percent off a line's unit price when that line's quantity is at least ``min_quantity``."""

    min_quantity: int = Field(ge=2)
    percent: int = Field(ge=1, le=90)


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
    shipping: ShippingPolicy = Field(default_factory=ShippingPolicy)
    volume_discounts: list[VolumeTier] = Field(default_factory=list)
    policies: dict[str, int | str] = Field(default_factory=dict)
    """Overrides for ``ashre.protocol.models.Policies`` fields (e.g. ``quote_ttl_seconds``)."""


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


class RefreshPlan(Params):
    """A batch of catalog changes, e.g. a seasonal range refresh."""

    name: str
    vendor_id: VendorId
    additions: list[ProductInput] = Field(default_factory=list)
    price_changes: list[PriceChange] = Field(default_factory=list)
    deprecations: list[LifecycleOp] = Field(default_factory=list)
    discontinuations: list[LifecycleOp] = Field(default_factory=list)
