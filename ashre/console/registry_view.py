"""Registry proxy for the console's Registry screen (console-ux §12.6).

``vendors()`` lists every registered vendor with its key fingerprint, a live ``catalog_info`` read
from the vendor itself (free MCP tool, fetched in parallel with a short timeout) and the catalog
freshness that results from comparing the two. ``verify`` / ``refresh`` pass through to the
registry and wrap the record as ``{"record": VendorRecord}``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from ..mcp.client import McpClient, McpError
from ..netpolicy import UnsafeUrl, check_outbound_url
from ..protocol.clock import Clock, utc_iso
from .config import FALLBACK_COUNTRIES, ConsoleConfig, country_name
from .errors import HostError


def key_fingerprint(kid: str | None) -> str | None:
    """``kestrel-outdoor#3fa9c2e17b04d5e6`` → ``3fa9 c2e1 7b04 d5e6``."""
    if not kid or "#" not in kid:
        return None
    hexpart = kid.split("#", 1)[1]
    return " ".join(hexpart[i:i + 4] for i in range(0, len(hexpart), 4))


def freshness(record_catalog: dict[str, Any] | None, live_catalog: dict[str, Any] | None) -> str:
    if not record_catalog or not live_catalog or not record_catalog.get("digest") or not live_catalog.get("digest"):
        return "unknown"
    return "in_sync" if record_catalog["digest"] == live_catalog["digest"] else "stale"


class RegistryView:
    """Reads (and nudges) the registry on the browser's behalf."""

    def __init__(self, config: ConsoleConfig, http: httpx.AsyncClient, clock: Clock) -> None:
        self.config = config
        self.http = http
        self.clock = clock
        self._names: dict[str, str] = {}

    def _unavailable(self, exc: Exception | None = None) -> HostError:
        return HostError("unavailable", f"The registry at {self.config.registry_url} is not reachable.",
                         {"registry_url": self.config.registry_url,
                          **({"error": type(exc).__name__} if exc else {})}, status=503)

    async def _get(self, path: str, params: Any = None) -> httpx.Response:
        try:
            return await self.http.get(f"{self.config.registry_url}{path}", params=params,
                                       timeout=self.config.upstream_timeout)
        except httpx.HTTPError as exc:
            raise self._unavailable(exc) from exc

    async def records(self, **params: Any) -> list[dict[str, Any]]:
        resp = await self._get("/v2/vendors", {"limit": 100, **params})
        if resp.status_code != 200:
            raise self._unavailable()
        try:
            vendors = resp.json().get("vendors") or []
        except (ValueError, AttributeError) as exc:
            raise self._unavailable(exc) from exc
        for v in vendors:
            name = (v.get("manifest") or {}).get("name")
            if name:
                self._names[v.get("vendor_id")] = name
        return vendors

    async def live_catalog(self, record: dict[str, Any]) -> dict[str, Any] | None:
        endpoint = (record.get("manifest") or {}).get("mcp_endpoint")
        if not endpoint:
            return None
        try:  # registry-listed URLs are third-party input (PLAN §4.13.16)
            await asyncio.to_thread(check_outbound_url, endpoint, allow_private=self.config.allow_private_urls)
        except UnsafeUrl:
            return None
        client = McpClient(endpoint, self.http, client_name="ashre-console", timeout=self.config.upstream_timeout,
                           clock=self.clock)
        try:
            info = await asyncio.wait_for(client.call("catalog_info"), timeout=self.config.upstream_timeout)
        except (McpError, httpx.HTTPError, asyncio.TimeoutError, ValueError):
            return None
        finally:
            try:
                await asyncio.wait_for(client.close(), timeout=self.config.upstream_timeout)
            except (asyncio.TimeoutError, httpx.HTTPError):
                pass
        return {"reachable": True, "catalog": info.get("catalog"), "checked_at": utc_iso(self.clock.now())}

    async def vendors(self) -> dict[str, Any]:
        records = await self.records()
        lives = await asyncio.gather(*(self.live_catalog(r) for r in records))
        out = []
        for record, live in zip(records, lives):
            kid = ((record.get("manifest") or {}).get("public_key") or {}).get("kid")
            out.append({
                "record": record,
                "key_fingerprint": key_fingerprint(kid),
                "live": live,
                "freshness": freshness(record.get("catalog"), (live or {}).get("catalog")),
            })
        return {"registry_url": self.config.registry_url, "count": len(out), "vendors": out}

    async def _post(self, vendor_id: str, action: str) -> dict[str, Any]:
        try:
            resp = await self.http.post(f"{self.config.registry_url}/v2/vendors/{vendor_id}/{action}",
                                        timeout=max(self.config.upstream_timeout, 15.0))
        except httpx.HTTPError as exc:
            raise self._unavailable(exc) from exc
        try:
            body = resp.json()
        except ValueError as exc:
            raise self._unavailable(exc) from exc
        if resp.status_code != 200:
            err = body.get("error") if isinstance(body, dict) else None
            if not isinstance(err, dict):
                raise self._unavailable()
            raise HostError(str(err.get("code", "internal_error")), str(err.get("message", "")),
                            err.get("details") or {}, status=resp.status_code)
        refresh_info = body.pop("refresh", None) if isinstance(body, dict) else None
        out: dict[str, Any] = {"record": body}
        if refresh_info is not None:
            out["refresh"] = refresh_info
        return out

    async def verify(self, vendor_id: str) -> dict[str, Any]:
        return await self._post(vendor_id, "verify")

    async def refresh(self, vendor_id: str) -> dict[str, Any]:
        return await self._post(vendor_id, "refresh")

    # ----------------------------------------------------------------- helpers for other screens

    async def countries(self) -> list[dict[str, str]]:
        """Union of verified vendors' ``ships_to`` (fallback: Voltline's 15), sorted by name."""
        codes: set[str] = set()
        try:
            for record in await self.records(verified="true"):
                codes.update((record.get("manifest") or {}).get("ships_to") or [])
        except HostError:
            codes = set()
        if not codes:
            codes = set(FALLBACK_COUNTRIES)
        return sorted(({"code": c, "name": country_name(c)} for c in codes), key=lambda c: c["name"])

    async def vendor_name(self, vendor_id: str) -> str:
        """Display name for a vendor (cached; falls back to the merchant config or the id)."""
        if vendor_id in self._names:
            return self._names[vendor_id]
        merchant = self.config.merchants.get(vendor_id)
        if merchant and merchant.name:
            return merchant.name
        try:
            resp = await self._get(f"/v2/vendors/{vendor_id}")
            if resp.status_code == 200:
                name = (resp.json().get("manifest") or {}).get("name")
                if name:
                    self._names[vendor_id] = name
                    return name
        except (HostError, ValueError):
            pass
        return vendor_id
