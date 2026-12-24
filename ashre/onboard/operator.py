"""The hosted operator: onboard a webshop in seconds (listing level 1, the catalog profile).

``Operator.onboard(shop_url, ships_to=[...])``:

1. imports the shop's public catalog (``importers.import_shop``);
2. creates a catalog-profile vendor for it — its own origin (``origin_template``), its own fresh Ed25519
   key, ``operator = "ashre-hosted"`` — and mounts it;
3. registers it with the registry and asks for verification (well-known, key challenge, shop-ownership
   proof).

If the shop already declares the listing, the result is ``live`` within seconds. Otherwise it is
``awaiting_proof``, with the exact ``<meta>`` tag or DNS record to add; ``verify(vendor_id)`` re-checks.
``resync(vendor_id)`` re-reads the shop: new and changed products are upserted (versioned, in the change
feed), products gone from the shop are deprecated — hidden from search, resolvable, re-activated if they
come back — never deleted.

The operator holds each hosted vendor's signing key; ``export_key(vendor_id)`` hands it to a merchant who
wants to self-host (listing level 3).
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx

from ..protocol.clock import Clock, SystemClock, utc_iso
from ..protocol.crypto import KeyPair
from ..registry.verify import SHOP_META, SHOP_TXT_PREFIX
from ..vendor.app import create_vendor_app
from ..vendor.config import VendorConfig
from .importers import ImportedShop, import_shop, slugify

OPERATOR_NAME = "ashre-hosted"
GONE_NOTE = "No longer listed on the merchant's webshop"
UrlCheck = Callable[[str], Awaitable[None]]
Mount = Callable[[str, Any], None]


class OnboardingError(Exception):
    """Onboarding could not proceed (bad input, import failure, unknown shop)."""


@dataclass
class Tenant:
    """One hosted shop."""

    vendor_id: str
    shop_url: str
    homepage: str
    currency: str
    ships_to: list[str]
    feed_url: str | None
    config: VendorConfig
    app: Any
    keypair: KeyPair
    status: str = "registered"
    verification_error: str | None = None
    created_at: str = ""
    last_sync: dict[str, Any] = field(default_factory=dict)

    @property
    def mcp_endpoint(self) -> str:
        return self.config.mcp_endpoint

    @property
    def catalog(self) -> Any:
        return self.app.state.service.catalog

    def summary(self) -> dict[str, Any]:
        stats = self.catalog.stats()
        return {"vendor_id": self.vendor_id, "name": self.config.name, "status": self.status,
                "homepage": self.homepage, "mcp_endpoint": self.mcp_endpoint, "currency": self.currency,
                "ships_to": self.ships_to, "products": stats.active_count, "catalog_version": stats.version,
                "verification_error": self.verification_error, "proof": proof_instructions(self.vendor_id, self.homepage),
                "created_at": self.created_at, "last_sync": self.last_sync}


def proof_instructions(vendor_id: str, homepage: str) -> dict[str, str]:
    """What the merchant adds to the shop to prove ownership (either one)."""
    host = (re.sub(r"^https?://", "", homepage).split("/")[0].split(":")[0]).removeprefix("www.")
    return {"meta_tag": f'<meta name="{SHOP_META}" content="{vendor_id}">',
            "dns_name": f"{SHOP_TXT_PREFIX}{host}", "dns_value": f"{SHOP_META}={vendor_id}"}


@dataclass
class OnboardResult:
    vendor_id: str
    status: str
    """``live``, ``awaiting_proof`` or ``failed``."""
    mcp_endpoint: str
    homepage: str
    preview: dict[str, Any]
    timings: dict[str, float]
    proof: dict[str, str]
    verification_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"vendor_id": self.vendor_id, "status": self.status, "mcp_endpoint": self.mcp_endpoint,
                "homepage": self.homepage, "preview": self.preview, "timings": self.timings, "proof": self.proof,
                "verification_error": self.verification_error}


class Operator:
    """Hosts catalog-profile vendors for merchants and keeps them in sync with their webshops."""

    def __init__(self, *, http: httpx.AsyncClient, registry_url: str, mount: Mount,
                 origin_template: str = "http://{vendor_id}.shops.test", clock: Clock | None = None,
                 db_dir: str | None = None, url_check: UrlCheck | None = None, name: str = OPERATOR_NAME,
                 state_path: str | None = None) -> None:
        if "{vendor_id}" not in origin_template:
            raise ValueError("origin_template must contain {vendor_id} (one origin per shop, ASHRE-MAN-002)")
        self.http = http
        self.registry_url = registry_url.rstrip("/")
        self.mount = mount
        self.origin_template = origin_template
        self.clock = clock or SystemClock()
        self.db_dir = db_dir
        self.url_check = url_check
        self.name = name
        self.state_path = Path(state_path) if state_path else None
        """Where hosted shops are saved (with their signing seeds and admin keys: written mode 0600)."""
        self.tenants: dict[str, Tenant] = {}

    # ----------------------------------------------------------------- onboarding

    async def preview(self, shop_url: str, *, feed_url: str | None = None, currency: str | None = None) -> ImportedShop:
        """Import without hosting anything: what the merchant checks first."""
        return await import_shop(self.http, shop_url, feed_url=feed_url, currency=currency, url_check=self.url_check)

    def _new_vendor_id(self, imported: ImportedShop, wanted: str | None) -> str:
        if wanted:
            base = slugify(wanted, "shop")[:56].strip("-")
        else:
            base = slugify(imported.name, "") or slugify(imported.homepage.split("//")[-1].split(":")[0], "shop")
            base = base[:56].strip("-")
        vendor_id, n = base, 1
        while vendor_id in self.tenants or len(vendor_id) < 3:
            n += 1
            vendor_id = f"{base}-{n}"
        return vendor_id

    async def onboard(self, shop_url: str, *, ships_to: list[str], feed_url: str | None = None,
                      currency: str | None = None, vendor_id: str | None = None,
                      contact_email: str | None = None) -> OnboardResult:
        """Import → host → register → verify. Raises ``OnboardingError`` / ``ImportFailed`` on bad input."""
        if not ships_to:
            raise OnboardingError("ships_to: give at least one delivery country (ISO 3166-1 alpha-2)")
        t0 = time.perf_counter()
        imported = await self.preview(shop_url, feed_url=feed_url, currency=currency)
        t_import = time.perf_counter()
        existing = next((t for t in self.tenants.values() if t.homepage == imported.homepage), None)
        if existing is not None:
            raise OnboardingError(f"{imported.homepage} is already hosted as {existing.vendor_id!r}; "
                                  f"use resync or verify instead")

        vid = self._new_vendor_id(imported, vendor_id)
        keypair = KeyPair.generate(vid)
        config = VendorConfig(
            vendor_id=vid, name=imported.name[:120], categories=imported.categories,
            ships_to=[c.upper() for c in ships_to], currency=imported.currency,
            base_url=self.origin_template.format(vendor_id=vid), admin_key=secrets.token_urlsafe(24),
            db_path=f"{self.db_dir}/{vid}.db" if self.db_dir else ":memory:", signing_seed_b64=keypair.seed_b64,
            profile="catalog", homepage=imported.homepage, operator=self.name, contact_email=contact_email,
            seed_products=imported.products,
        )
        app = create_vendor_app(config, clock=self.clock, http_client=self.http, keypair=keypair)
        self.mount(config.base_url, app)
        tenant = Tenant(vid, shop_url, imported.homepage, imported.currency, config.ships_to, feed_url, config, app,
                        keypair, created_at=utc_iso(self.clock.now()))
        self.tenants[vid] = tenant
        t_host = time.perf_counter()

        await self._register(tenant)
        await self._verify(tenant)
        self.save()
        t_done = time.perf_counter()
        timings = {"import_s": round(t_import - t0, 3), "host_s": round(t_host - t_import, 3),
                   "register_verify_s": round(t_done - t_host, 3), "total_s": round(t_done - t0, 3)}
        return OnboardResult(vid, tenant.status, tenant.mcp_endpoint, tenant.homepage, imported.preview(), timings,
                             proof_instructions(vid, tenant.homepage), tenant.verification_error)

    async def _register(self, tenant: Tenant) -> None:
        manifest = (await self.http.get(f"{tenant.config.base_url}/.well-known/ashre.json")).raise_for_status().json()
        resp = await self.http.post(f"{self.registry_url}/v2/vendors", json=manifest)
        if resp.status_code not in (200, 201):
            tenant.status, tenant.verification_error = "failed", f"registration refused: HTTP {resp.status_code} {resp.text[:200]}"

    async def _verify(self, tenant: Tenant) -> None:
        if tenant.status == "failed" and tenant.verification_error and tenant.verification_error.startswith("registration"):
            return
        resp = await self.http.post(f"{self.registry_url}/v2/vendors/{tenant.vendor_id}/verify")
        if resp.status_code == 200 and resp.json().get("verified"):
            tenant.status, tenant.verification_error = "live", None
            return
        try:
            error = resp.json()["error"]["details"]["verification_error"]
        except (ValueError, KeyError, TypeError):
            error = f"HTTP {resp.status_code}"
        tenant.verification_error = error
        tenant.status = "awaiting_proof" if str(error).startswith("shop_proof_missing") else "failed"

    async def verify(self, vendor_id: str) -> dict[str, Any]:
        """Re-check after the merchant added the ownership proof."""
        tenant = self._get(vendor_id)
        await self._verify(tenant)
        self.save()
        return tenant.summary()

    # ----------------------------------------------------------------- keeping in sync

    async def resync(self, vendor_id: str) -> dict[str, Any]:
        """Re-read the shop; upsert what is there, deprecate what is gone, re-activate what came back."""
        tenant = self._get(vendor_id)
        t0 = time.perf_counter()
        imported = await import_shop(self.http, tenant.shop_url, feed_url=tenant.feed_url, currency=tenant.currency,
                                     url_check=self.url_check)
        catalog = tenant.catalog
        current = {p.sku: p for p in self._all_products(catalog)}
        seen = {p.sku for p in imported.products}
        reactivated = []
        for sku in seen:
            prev = current.get(sku)
            if prev is not None and prev.status == "deprecated" and prev.lifecycle_note == GONE_NOTE:
                catalog.reactivate(sku, reason="Back on the merchant's webshop")
                reactivated.append(sku)
        result = catalog.import_products(imported.products)
        gone = []
        for sku, p in current.items():
            if sku not in seen and p.status == "active":
                catalog.deprecate(sku, reason=GONE_NOTE)
                gone.append(sku)
        await self.http.post(f"{self.registry_url}/v2/vendors/{vendor_id}/refresh")
        tenant.last_sync = {
            "at": utc_iso(self.clock.now()), "created": result["created"], "updated": result["updated"],
            "unchanged": result["unchanged"], "deprecated": len(gone), "reactivated": len(reactivated),
            "errors": len(result["errors"]), "skipped": len(imported.skipped),
            "catalog_version": catalog.version(), "seconds": round(time.perf_counter() - t0, 3),
        }
        self.save()
        return tenant.last_sync

    # ----------------------------------------------------------------- persistence (dev stack restarts)

    def save(self) -> None:
        """Write every hosted shop to ``state_path`` (no-op without one). Holds secrets: mode 0600."""
        if self.state_path is None:
            return
        rows = []
        for t in self.tenants.values():
            cfg = t.config
            rows.append({"vendor_id": t.vendor_id, "shop_url": t.shop_url, "homepage": t.homepage,
                         "currency": t.currency, "ships_to": t.ships_to, "feed_url": t.feed_url, "name": cfg.name,
                         "categories": cfg.categories, "contact_email": cfg.contact_email, "base_url": cfg.base_url,
                         "db_path": cfg.db_path, "admin_key": cfg.admin_key, "signing_seed_b64": t.keypair.seed_b64,
                         "status": t.status, "verification_error": t.verification_error,
                         "created_at": t.created_at, "last_sync": t.last_sync})
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"tenants": rows}, fh, indent=2)
        os.replace(tmp, self.state_path)

    def restore(self) -> int:
        """Re-create the hosted shops saved in ``state_path`` (their catalogs live in their databases)."""
        if self.state_path is None or not self.state_path.exists():
            return 0
        rows = json.loads(self.state_path.read_text()).get("tenants", [])
        for row in rows:
            keypair = KeyPair.from_seed_b64(row["signing_seed_b64"], row["vendor_id"])
            config = VendorConfig(
                vendor_id=row["vendor_id"], name=row["name"], categories=row["categories"], ships_to=row["ships_to"],
                currency=row["currency"], base_url=row["base_url"], admin_key=row["admin_key"], db_path=row["db_path"],
                signing_seed_b64=row["signing_seed_b64"], profile="catalog", homepage=row["homepage"],
                operator=self.name, contact_email=row.get("contact_email"))
            app = create_vendor_app(config, clock=self.clock, http_client=self.http, keypair=keypair)
            self.mount(config.base_url, app)
            self.tenants[row["vendor_id"]] = Tenant(
                row["vendor_id"], row["shop_url"], row["homepage"], row["currency"], row["ships_to"], row.get("feed_url"),
                config, app, keypair, status=row.get("status", "registered"),
                verification_error=row.get("verification_error"), created_at=row.get("created_at", ""),
                last_sync=row.get("last_sync") or {})
        return len(rows)

    @staticmethod
    def _all_products(catalog: Any) -> list[Any]:
        from ..protocol.models import ListProductsParams

        out, cursor = [], None
        while True:
            page = catalog.list_products(ListProductsParams(cursor=cursor, limit=200, include_inactive=True))
            out.extend(page.items)
            if not page.next_cursor:
                return out
            cursor = page.next_cursor

    # ----------------------------------------------------------------- management

    def _get(self, vendor_id: str) -> Tenant:
        tenant = self.tenants.get(vendor_id)
        if tenant is None:
            raise OnboardingError(f"no hosted shop {vendor_id!r}")
        return tenant

    def list(self) -> list[dict[str, Any]]:
        return [t.summary() for t in self.tenants.values()]

    def export_key(self, vendor_id: str) -> str:
        """The vendor's signing seed (base64url), for a merchant moving to self-hosting."""
        return self._get(vendor_id).keypair.seed_b64
