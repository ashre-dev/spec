"""Console configuration.

``ConsoleConfig`` holds everything the console needs: where the registry and PSP are, which
merchants it can administer (vendor id → admin origin + admin key, **held server-side only**), the
shopper's defaults (country, query budget, shipping address), the buyer's payer id and the console's
public base URL (vendor order callbacks go to ``<public_base_url>/api/callbacks/orders``).

``ConsoleConfig.from_env()`` builds one from environment variables for
``uvicorn --factory ashre.console.app:create_app_from_env`` (the dev stack):

=============================  ==============================================================
variable                       meaning (default)
=============================  ==============================================================
``ASHRE_REGISTRY_URL``         registry base URL (``http://localhost:8100``)
``ASHRE_PSP_URL``              PSP simulator base URL (``http://localhost:8101``)
``ASHRE_CONSOLE_URL``          console public base URL (``http://localhost:8000``)
``ASHRE_CONSOLE_DB``           console SQLite file: orders (``var/console.db``)
``ASHRE_MIRROR_DB``            catalog mirror SQLite file (``var/console-mirror.db``)
``ASHRE_PAYER_ID``             buyer payer id (``buyer-console``)
``ASHRE_SHIPS_TO``             default country (``FI``)
``ASHRE_MERCHANTS``            JSON ``{"vendor-id": {"origin": "...", "admin_key": "...", "name": "..."}}``
``ASHRE_ALLOW_PRIVATE_URLS``   ``1`` lets the Registry screen read localhost vendors (dev stack)
=============================  ==============================================================
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Mapping

DEFAULT_SHIPPING: dict[str, str] = {
    "name": "Aino Virtanen",
    "line1": "Hämeenkatu 1",
    "city": "Tampere",
    "postal_code": "33100",
    "country": "FI",
}
"""The demo shopper's address. Checkout requires ``shipping.country`` to equal the quote's
``ships_to``, so the console swaps in the session's country."""

FALLBACK_COUNTRIES: tuple[str, ...] = (
    "DE", "AT", "CH", "NL", "BE", "FR", "PL", "CZ", "DK", "SE", "FI", "NO", "GB", "IT", "ES",
)
"""Voltline's 15 shipping countries — the country list when the registry cannot be read."""

COUNTRY_NAMES: dict[str, str] = {
    "AT": "Austria", "BE": "Belgium", "BG": "Bulgaria", "CH": "Switzerland", "CY": "Cyprus",
    "CZ": "Czechia", "DE": "Germany", "DK": "Denmark", "EE": "Estonia", "ES": "Spain", "FI": "Finland",
    "FR": "France", "GB": "United Kingdom", "GR": "Greece", "HR": "Croatia", "HU": "Hungary",
    "IE": "Ireland", "IN": "India", "IS": "Iceland", "IT": "Italy", "LT": "Lithuania", "LU": "Luxembourg",
    "LV": "Latvia", "MT": "Malta", "NL": "Netherlands", "NO": "Norway", "PL": "Poland", "PT": "Portugal",
    "RO": "Romania", "SE": "Sweden", "SI": "Slovenia", "SK": "Slovakia", "US": "United States",
}


@dataclass(frozen=True)
class MerchantConfig:
    """One merchant the console may administer. ``admin_key`` never leaves the server."""

    vendor_id: str
    origin: str
    """Vendor origin; the admin API lives at ``{origin}/admin``."""
    admin_key: str
    name: str | None = None

    def __repr__(self) -> str:  # never print the key
        return f"MerchantConfig(vendor_id={self.vendor_id!r}, origin={self.origin!r}, admin_key='***')"


@dataclass
class ConsoleConfig:
    """Everything the console app needs (see module docstring)."""

    registry_url: str
    psp_url: str
    merchants: dict[str, MerchantConfig] = field(default_factory=dict)
    public_base_url: str = "http://localhost:8000"
    payer_id: str = "buyer-console"
    default_ships_to: str = "FI"
    default_query_budget: str = "0.50"
    budget_min: str = "0.01"
    budget_max: str = "5.00"
    currency: str = "EUR"
    default_shipping: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_SHIPPING))
    default_method: str = "card"
    max_offers: int = 3
    db_path: str = ":memory:"
    """Console SQLite file (the buyer order book)."""
    mirror_db_path: str | None = None
    """Catalog mirror SQLite file; ``None`` runs the agent without a mirror."""
    upstream_timeout: float = 2.0
    """Timeout for registry reads, live ``catalog_info`` and merchant health probes (seconds)."""
    admin_timeout: float = 15.0
    """Timeout for proxied merchant admin calls (seasonal refresh can take a moment)."""
    reorder_plan_timeout: float = 20.0
    """How long ``POST /api/orders/{id}/reorder`` waits for the agent's substitution plan."""
    sse_heartbeat_seconds: float = 15.0
    allow_private_urls: bool = False
    """Allow live ``catalog_info`` reads from registry-listed endpoints on localhost/private
    addresses (``ashre.netpolicy``; the dev stack and in-process tests turn this on)."""
    llm_enabled: bool = False
    console_version: str = "0.2.0"

    def __post_init__(self) -> None:
        self.registry_url = self.registry_url.rstrip("/")
        self.psp_url = self.psp_url.rstrip("/")
        self.public_base_url = self.public_base_url.rstrip("/")
        self.merchants = {
            vid: (m if isinstance(m, MerchantConfig) else MerchantConfig(vendor_id=vid, **dict(m)))
            for vid, m in dict(self.merchants).items()
        }
        self.default_ships_to = self.default_ships_to.upper()

    @property
    def callback_url(self) -> str:
        """Where vendors deliver signed order callbacks."""
        return f"{self.public_base_url}/api/callbacks/orders"

    def secret_values(self) -> set[str]:
        """Strings that must never appear in an API response (admin keys)."""
        return {m.admin_key for m in self.merchants.values() if m.admin_key}

    def shipping_for(self, country: str) -> dict[str, str]:
        """The default shipping address, delivered to ``country`` (checkout requires the match)."""
        return {**self.default_shipping, "country": country.upper()}

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ConsoleConfig":
        """Build a config from environment variables (see module docstring)."""
        env = os.environ if env is None else env
        merchants_raw: Any = json.loads(env.get("ASHRE_MERCHANTS") or "{}")
        merchants = {
            vid: MerchantConfig(vendor_id=vid, origin=str(m["origin"]).rstrip("/"), admin_key=str(m["admin_key"]),
                                name=m.get("name"))
            for vid, m in merchants_raw.items()
        }
        return cls(
            registry_url=env.get("ASHRE_REGISTRY_URL", "http://localhost:8100"),
            psp_url=env.get("ASHRE_PSP_URL", "http://localhost:8101"),
            merchants=merchants,
            public_base_url=env.get("ASHRE_CONSOLE_URL", "http://localhost:8000"),
            payer_id=env.get("ASHRE_PAYER_ID", "buyer-console"),
            default_ships_to=env.get("ASHRE_SHIPS_TO", "FI"),
            db_path=env.get("ASHRE_CONSOLE_DB", "var/console.db"),
            mirror_db_path=env.get("ASHRE_MIRROR_DB", "var/console-mirror.db") or None,
            allow_private_urls=env.get("ASHRE_ALLOW_PRIVATE_URLS", "") in ("1", "true", "yes"),
            llm_enabled=bool(env.get("ANTHROPIC_API_KEY")) and env.get("ASHRE_LLM", "") in ("1", "true", "yes"),
        )


def country_name(code: str) -> str:
    """English name for an ISO 3166-1 alpha-2 code (the code itself when unknown)."""
    return COUNTRY_NAMES.get(code.upper(), code.upper())
