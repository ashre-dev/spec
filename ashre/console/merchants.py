"""Merchant admin proxy (console-ux §12.7).

``{METHOD} /api/merchants/{vendor_id}/{path}?{query}`` forwards to ``{METHOD} {origin}/admin/{path}``
with the same JSON body and the merchant's ``X-Admin-Key`` added **server-side**, then returns the
vendor's status and body unchanged. Only allow-listed paths are forwarded. The key never reaches
the browser; responses are scrubbed of it as a last line of defence.

``POST scenarios/seasonal-refresh`` is forwarded too; if the vendor has no such endpoint, the console
computes the vendor's seasonal ``RefreshPlan`` (``ashre.seed.scenarios.refresh_plan``) from its live
catalog and applies it through ``POST /admin/plans`` (``dry_run`` only counts).
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx

from .config import ConsoleConfig, MerchantConfig
from .errors import HostError
from .redaction import scrub

_SKU = r"[A-Za-z0-9][A-Za-z0-9._\-]{0,63}"
_ID = r"[A-Za-z0-9_\-]{1,80}"

ALLOWED: list[tuple[str, re.Pattern[str]]] = [
    ("GET", re.compile(r"products")),
    ("POST", re.compile(r"products")),
    ("GET", re.compile(rf"products/{_SKU}")),
    ("PATCH", re.compile(rf"products/{_SKU}")),
    ("POST", re.compile(rf"products/{_SKU}/(stock|deprecate|discontinue|reactivate)")),
    ("GET", re.compile(r"changes")),
    ("GET", re.compile(r"orders")),
    ("GET", re.compile(rf"orders/{_ID}")),
    ("POST", re.compile(rf"orders/{_ID}/status")),
    ("GET", re.compile(r"stats")),
    ("POST", re.compile(r"scenarios/seasonal-refresh")),
]
"""``(method, path)`` pairs the proxy forwards; everything else is ``404``."""


def allowed(method: str, path: str) -> bool:
    return any(m == method and rx.fullmatch(path) for m, rx in ALLOWED)


class MerchantProxy:
    """Talks to the merchants' admin APIs on the browser's behalf."""

    def __init__(self, config: ConsoleConfig, http: httpx.AsyncClient) -> None:
        self.config = config
        self.http = http

    def merchant(self, vendor_id: str) -> MerchantConfig:
        merchant = self.config.merchants.get(vendor_id)
        if merchant is None:
            raise HostError("not_found", f"no merchant {vendor_id} is configured in this console",
                            {"vendor_id": vendor_id}, status=404)
        return merchant

    # ----------------------------------------------------------------- listing

    async def _probe(self, merchant: MerchantConfig) -> dict[str, Any]:
        entry: dict[str, Any] = {"vendor_id": merchant.vendor_id, "name": merchant.name or merchant.vendor_id,
                                 "origin": merchant.origin, "available": False, "policies": None,
                                 "currency": None}
        try:
            resp = await self.http.get(f"{merchant.origin}/.well-known/ashre.json",
                                       timeout=self.config.upstream_timeout)
        except httpx.HTTPError:
            return entry
        if resp.status_code == 200:
            try:
                manifest = resp.json()
            except ValueError:
                return entry
            entry.update(available=True, name=merchant.name or manifest.get("name") or merchant.vendor_id,
                         policies=manifest.get("policies"), currency=manifest.get("currency"))
        return entry

    async def list(self) -> dict[str, Any]:
        merchants = list(self.config.merchants.values())
        entries = await asyncio.gather(*(self._probe(m) for m in merchants))
        return {"merchants": list(entries)}

    # ----------------------------------------------------------------- forwarding

    async def _send(self, merchant: MerchantConfig, method: str, path: str, *, params: Any = None,
                    body: Any = None) -> httpx.Response:
        url = f"{merchant.origin}/admin/{path}"
        headers = {"X-Admin-Key": merchant.admin_key, "Accept": "application/json"}
        try:
            return await self.http.request(method, url, params=params, json=body, headers=headers,
                                           timeout=self.config.admin_timeout)
        except httpx.HTTPError as exc:
            raise HostError("unavailable", f"{merchant.name or merchant.vendor_id}'s admin API is not reachable",
                            {"vendor_id": merchant.vendor_id, "error": type(exc).__name__}, status=503) from exc

    def _rejected(self, merchant: MerchantConfig) -> HostError:
        return HostError("internal_error", f"Console admin key rejected by {merchant.vendor_id}",
                         {"vendor_id": merchant.vendor_id}, status=502)

    async def forward(self, vendor_id: str, method: str, path: str, *, params: Any, body: Any) -> tuple[int, Any]:
        """Forward one admin call. Returns ``(status, json_body)`` (body scrubbed of secrets)."""
        merchant = self.merchant(vendor_id)
        path = path.strip("/")
        if not allowed(method, path):
            raise HostError("not_found", f"{method} /api/merchants/{vendor_id}/{path} is not a console route",
                            {"path": path}, status=404)
        if method == "POST" and path == "scenarios/seasonal-refresh":
            return await self.seasonal_refresh(merchant, body if isinstance(body, dict) else {})
        resp = await self._send(merchant, method, path, params=params, body=body)
        if resp.status_code == 401:
            raise self._rejected(merchant)
        return resp.status_code, self._body(resp)

    def _body(self, resp: httpx.Response) -> Any:
        try:
            data = resp.json()
        except ValueError:
            data = {"error": {"code": "internal_error", "message": f"vendor answered HTTP {resp.status_code} "
                                                                   "with a non-JSON body", "details": {}}}
        return scrub(data, secrets=self.config.secret_values())

    # ----------------------------------------------------------------- seasonal refresh

    async def seasonal_refresh(self, merchant: MerchantConfig, body: dict[str, Any]) -> tuple[int, Any]:
        """Run (or dry-run) the vendor's seasonal range refresh."""
        dry_run = bool(body.get("dry_run", False))
        resp = await self._send(merchant, "POST", "scenarios/seasonal-refresh", body={"dry_run": dry_run})
        if resp.status_code == 401:
            raise self._rejected(merchant)
        native = resp.status_code != 404 and resp.status_code != 405
        if resp.status_code == 404:
            try:
                native = "error" in resp.json()  # an envelope 404 is the vendor's own answer
            except ValueError:
                native = False
        if native:
            return resp.status_code, self._body(resp)
        return await self._plan_refresh(merchant, dry_run)

    async def _all_products(self, merchant: MerchantConfig) -> list[dict[str, Any]]:
        products: list[dict[str, Any]] = []
        page = 1
        while True:
            resp = await self._send(merchant, "GET", "products", params={"page": page, "page_size": 200})
            if resp.status_code == 401:
                raise self._rejected(merchant)
            if resp.status_code != 200:
                raise HostError("unavailable", f"could not read {merchant.vendor_id}'s catalog (HTTP {resp.status_code})",
                                status=503)
            data = resp.json()
            items = data.get("items") or []
            products.extend(items)
            if not items or len(products) >= int(data.get("total", 0)) or page > 100:
                return products
            page += 1

    async def _stats(self, merchant: MerchantConfig) -> dict[str, Any] | None:
        resp = await self._send(merchant, "GET", "stats")
        if resp.status_code != 200:
            return None
        return (resp.json() or {}).get("catalog")

    async def _plan_refresh(self, merchant: MerchantConfig, dry_run: bool) -> tuple[int, Any]:
        from ..seed.scenarios import refresh_plan

        products = await self._all_products(merchant)
        try:
            plan = refresh_plan(merchant.vendor_id, products)
        except KeyError as exc:
            raise HostError("not_found", f"{merchant.vendor_id} has no seasonal refresh scenario",
                            {"vendor_id": merchant.vendor_id}, status=404) from exc
        counts = {"additions": len(plan.additions), "price_changes": len(plan.price_changes),
                  "deprecations": len(plan.deprecations), "discontinuations": len(plan.discontinuations)}
        out: dict[str, Any] = {"scenario": "seasonal-refresh", "name": plan.name, "dry_run": dry_run, "counts": counts}
        if dry_run:
            return 200, out
        before = await self._stats(merchant)
        resp = await self._send(merchant, "POST", "plans", body=json.loads(plan.model_dump_json()))
        if resp.status_code == 401:
            raise self._rejected(merchant)
        if resp.status_code != 200:
            return resp.status_code, self._body(resp)
        result = resp.json()
        after = await self._stats(merchant)
        out.update(catalog_before=before, catalog=after,
                   result={k: (len(v) if isinstance(v, list) else v) for k, v in result.items()},
                   errors=result.get("errors", []))
        return 200, scrub(out, secrets=self.config.secret_values())
