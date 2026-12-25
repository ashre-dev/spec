"""Vendor agent configuration (``VendorConfig``).

One ``VendorConfig`` fully describes a vendor agent: identity, where it is served, what paid
access costs, how buyers pay, commercial policy (shipping, volume discounts), lifecycle policies,
persistence and the optional seed catalog loaded into an empty store.

``VendorConfig.from_seed(vendor_id, base_url, admin_key=...)`` builds a config from the seed
dataset contract in ``ashre.seed`` (profile + products).
"""

from __future__ import annotations

from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from ..protocol.crypto import KeyPair
from ..protocol.models import (
    AccessTerms,
    Country,
    Currency,
    HttpUrl,
    Money,
    PaymentTerms,
    PayTo,
    Policies,
    ProductInput,
    Profile,
    Slug,
    VendorId,
)
from ..seed.models import ShippingPolicy, VolumeTier

INSTANT_METHODS = ("card", "upi")
"""Payment methods that settle immediately. Access fees are only payable with these (PLAN §4.13.14)."""


class DevKeyRefused(RuntimeError):
    """The vendor would sign with the derivable development key outside dev mode (PLAN §4.13.15)."""


class VendorConfig(BaseModel):
    """Everything a vendor agent needs to run. Unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")

    vendor_id: VendorId
    name: str = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    categories: list[Slug] = Field(min_length=1)
    ships_to: list[Country] = Field(min_length=1)
    currency: Currency = "EUR"
    base_url: HttpUrl
    """Origin the vendor is served from, e.g. ``http://kestrel.test`` (no path)."""
    mcp_path: str = "/mcp"
    access_price: Money = "0.05"
    access_token_ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    profile: Profile = "checkout"
    """``checkout`` (the full protocol) or ``catalog`` (listing level 1: free catalog tools, no payments)."""
    payment: PaymentTerms | None = None
    """Required in the checkout profile; unused in the catalog profile."""
    operator: str | None = Field(default=None, max_length=120)
    """Who runs this endpoint for the merchant (``ashre-hosted`` for operator-hosted shops)."""
    policies: Policies = Field(default_factory=Policies)
    shipping: ShippingPolicy = Field(default_factory=ShippingPolicy)
    volume_discounts: list[VolumeTier] = Field(default_factory=list)
    admin_key: str = Field(min_length=8)
    db_path: str = ":memory:"
    signing_seed_b64: str | None = None
    """Base64url Ed25519 seed. When absent a deterministic **dev** key is derived from the vendor id."""
    contact_email: str | None = None
    homepage: str | None = None
    seed_products: list[ProductInput] | None = None
    callback_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    allow_private_callbacks: bool = False
    """Allow ``callback_url``s on loopback/private/link-local IPs or ``localhost`` (dev stack only)."""
    max_held_reservations_per_payer: int = Field(default=5, ge=1, le=1000)
    max_held_units_per_payer: int = Field(default=1000, ge=1)
    """Units one payer may hold across its held reservations (R1-16)."""
    max_held_share_per_product: float = Field(default=0.5, gt=0, le=1)
    held_units_floor_per_product: int = Field(default=10, ge=1)
    """One access token may hold at most ``max(floor, share × stock)`` units of a product (R2-09)."""
    maintenance_interval_seconds: int = Field(default=60, ge=1)
    """Refund retries and the unclaimed-payment sweep run at most this often outside the admin API (R2-10)."""
    order_token_secret: SecretStr | None = None
    """Key for order tokens (base64url, ``ORDER_TOKEN_SECRET``); a random secret persisted in the store when
    absent. Never the signing key (R2-07)."""
    dev_mode: bool = False
    """Development mode: allows the derivable dev signing key and serves ``/docs`` (PLAN §4.13.15)."""
    psp_secret_key: SecretStr | None = None
    """Secret for the vendor's PSP account (PLAN §4.13.11). Never served, logged or shown in admin views."""

    @model_validator(mode="after")
    def _instant_access_method(self) -> "VendorConfig":
        if self.profile == "catalog":
            if not self.homepage:
                raise ValueError("a catalog-profile vendor needs homepage (the merchant's webshop)")
            return self
        if self.payment is None:
            raise ValueError("a checkout-profile vendor needs payment terms")
        if not any(m in INSTANT_METHODS for m in self.payment.methods):
            raise ValueError("payment.methods needs an instant method (card or upi): access fees are paid with one")
        return self

    @property
    def is_catalog(self) -> bool:
        """True for a catalog-profile (listing level 1) vendor."""
        return self.profile == "catalog"

    @field_validator("base_url")
    @classmethod
    def _origin_only(cls, v: str) -> str:
        u = urlparse(v)
        if u.path not in ("", "/") or u.query or u.fragment:
            raise ValueError("base_url must be an origin such as 'http://kestrel.test' (no path)")
        return f"{u.scheme}://{u.netloc}"

    @field_validator("mcp_path")
    @classmethod
    def _path(cls, v: str) -> str:
        if not v.startswith("/") or len(v) < 2:
            raise ValueError("mcp_path must start with '/' (e.g. '/mcp')")
        return v.rstrip("/")

    # ----------------------------------------------------------------- derived values

    @property
    def mcp_endpoint(self) -> str:
        """Absolute MCP endpoint URL advertised in the manifest."""
        return f"{self.base_url}{self.mcp_path}"

    @property
    def pay_to(self) -> PayTo:
        """Payment destination stamped into 402 challenges and quotes."""
        return PayTo(provider=self.payment.provider, account_id=self.payment.account_id, psp_url=self.payment.psp_url)

    @property
    def access_terms(self) -> AccessTerms:
        """The HTTP 402 price for catalog access."""
        return AccessTerms(price=self.access_price, currency=self.currency, token_ttl_seconds=self.access_token_ttl_seconds)

    @property
    def access_methods(self) -> list[str]:
        """Methods offered for access fees: the instant ones among ``payment.methods`` (PLAN §4.13.14)."""
        return [m for m in self.payment.methods if m in INSTANT_METHODS]

    def keypair(self) -> KeyPair:
        """The vendor signing key: from ``signing_seed_b64``, else the derivable dev key (dev mode only)."""
        if self.signing_seed_b64:
            return KeyPair.from_seed_b64(self.signing_seed_b64, self.vendor_id)
        return KeyPair.deterministic(self.vendor_id)

    def is_dev_key(self, keypair: KeyPair) -> bool:
        """True when ``keypair`` is the development key anyone can derive from the vendor id."""
        return keypair.public_raw == KeyPair.deterministic(self.vendor_id).public_raw

    def psp_secret(self) -> str | None:
        """The PSP account secret in clear (only for constructing the gateway)."""
        return self.psp_secret_key.get_secret_value() if self.psp_secret_key is not None else None

    # ----------------------------------------------------------------- seed datasets

    @classmethod
    def from_seed(
        cls,
        vendor_id: str,
        base_url: str,
        *,
        admin_key: str,
        db_path: str = ":memory:",
        signing_seed_b64: str | None = None,
        psp_url: str | None = None,
        mcp_path: str = "/mcp",
        allow_private_callbacks: bool = False,
        dev_mode: bool = False,
        psp_secret_key: str | None = None,
        order_token_secret: str | None = None,
    ) -> "VendorConfig":
        """Build a config from ``ashre.seed.load_catalog(vendor_id)`` (profile + products).

        Raises ``KeyError`` when no seed exists for ``vendor_id``.
        """
        from ..seed import load_catalog

        catalog = load_catalog(vendor_id)
        profile = catalog.profile
        return cls(
            vendor_id=profile.vendor_id,
            name=profile.name,
            description=profile.description,
            categories=profile.categories,
            ships_to=profile.ships_to,
            currency=profile.currency,
            base_url=base_url,
            mcp_path=mcp_path,
            access_price=profile.access_price,
            payment=PaymentTerms(
                provider="ashre-pay-sim", account_id=profile.account_id, methods=list(profile.payment_methods),
                psp_url=psp_url,
            ),
            policies=Policies(**profile.policies.as_dict()),
            shipping=profile.shipping,
            volume_discounts=profile.volume_discounts,
            admin_key=admin_key,
            db_path=db_path,
            signing_seed_b64=signing_seed_b64,
            contact_email=profile.contact_email,
            homepage=profile.homepage,
            seed_products=list(catalog.products),
            allow_private_callbacks=allow_private_callbacks,
            dev_mode=dev_mode,
            psp_secret_key=psp_secret_key,
            order_token_secret=order_token_secret,
        )
