"""The buyer's trust anchor: registry discovery, vendor keys, and signature verification.

The buyer trusts a vendor key **only** if the registry serves it for a verified vendor
(``GET /v2/vendors/{id}/keys`` answers 404 for anything else). Quotes, receipts and order
callbacks are verified against those keys with ``expected_owner=vendor_id``, so a vendor can never
sign on behalf of another. Keys are cached with a TTL; an unknown ``kid`` (key rotation) triggers
one forced refresh before the signature is rejected.

Verification fails closed: an unreachable registry yields ``ok=False``, never "verified".
Always verify the **raw dict as received** (``verify_quote`` / ``verify_receipt`` /
``verify_callback`` use ``ashre.protocol.crypto.verify_signed``: verify the wire object, then
parse it), never a re-serialised model.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Generic, Literal, Mapping, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from ..protocol.clock import Clock, SystemClock
from ..protocol.crypto import verify_or_raise, verify_signed
from ..protocol.errors import SignatureInvalid
from ..protocol.models import DiscoverResult, Jwk, OrderCallback, Quote, Receipt, VendorManifest, VendorRecord

M = TypeVar("M", bound=BaseModel)

VerificationCode = Literal[
    "ok", "untrusted_vendor", "bad_signature", "vendor_mismatch", "registry_unavailable", "malformed"
]


class TrustError(Exception):
    """Base class for trust-store failures."""


class UntrustedVendor(TrustError):
    """The registry does not vouch for this vendor (unknown, unverified, failed or suspended)."""

    def __init__(self, vendor_id: str, reason: str = "vendor is not verified by the registry") -> None:
        super().__init__(f"{vendor_id}: {reason}")
        self.vendor_id = vendor_id
        self.reason = reason


class RegistryUnavailable(TrustError):
    """The registry could not be reached or answered with something unexpected."""


@dataclass(frozen=True)
class VerificationResult:
    """Outcome of verifying one signed object. ``ok`` is the only field that grants trust."""

    ok: bool
    vendor_id: str
    kid: str | None = None
    reason: str | None = None
    code: VerificationCode = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "vendor_id": self.vendor_id, "kid": self.kid, "reason": self.reason, "code": self.code}


@dataclass(frozen=True)
class Verified(Generic[M]):
    """A verification result plus the parsed object (``value`` is set only when ``ok``)."""

    result: VerificationResult
    value: M | None = None

    @property
    def ok(self) -> bool:
        return self.result.ok


class TrustStore:
    """Talks to the registry v2 API and verifies vendor signatures with registry-served keys."""

    def __init__(
        self,
        registry_url: str,
        http: httpx.AsyncClient,
        *,
        clock: Clock | None = None,
        ttl_seconds: float = 300,
        timeout: float = 10.0,
        refresh_cooldown_seconds: float = 30,
    ) -> None:
        self.registry_url = registry_url.rstrip("/")
        self.http = http
        self.clock = clock or SystemClock()
        self.ttl = timedelta(seconds=ttl_seconds)
        self.refresh_cooldown = timedelta(seconds=refresh_cooldown_seconds)
        self.timeout = timeout
        self._keys: dict[str, tuple[list[dict[str, Any]], datetime]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._forced: dict[str, datetime] = {}
        self.key_fetches = 0
        """How many times keys were fetched from the registry (observability and tests)."""

    # ----------------------------------------------------------------- registry reads

    async def _get(self, path: str, params: Any = None) -> httpx.Response:
        try:
            return await self.http.get(f"{self.registry_url}{path}", params=params, timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise RegistryUnavailable(f"registry {self.registry_url} unreachable: {type(exc).__name__}: {exc}") from exc

    async def discover(
        self,
        *,
        q: str | None = None,
        category: str | list[str] | None = None,
        ships_to: str | None = None,
        currency: str | None = None,
        verified: bool | None = True,
        limit: int | None = None,
    ) -> list[VendorRecord]:
        """``GET /v2/vendors`` with the given filters (verified-only by default), in registry order."""
        params: list[tuple[str, str]] = []
        if q:
            params.append(("q", q))
        for c in [category] if isinstance(category, str) else (category or []):
            params.append(("category", c))
        if ships_to:
            params.append(("ships_to", ships_to))
        if currency:
            params.append(("currency", currency))
        if verified is not None:
            params.append(("verified", "true" if verified else "false"))
        if limit is not None:
            params.append(("limit", str(limit)))
        resp = await self._get("/v2/vendors", params)
        if resp.status_code != 200:
            raise RegistryUnavailable(f"registry discover failed with HTTP {resp.status_code}")
        try:
            body = resp.json()
            if isinstance(body, list):
                return [VendorRecord.model_validate(v) for v in body]
            return DiscoverResult.model_validate(body).vendors
        except (ValueError, ValidationError) as exc:
            raise RegistryUnavailable(f"registry discover returned an invalid body: {exc}") from exc

    async def get_vendor(self, vendor_id: str) -> VendorRecord:
        """``GET /v2/vendors/{id}``. Raises ``UntrustedVendor`` for an unknown vendor."""
        resp = await self._get(f"/v2/vendors/{vendor_id}")
        if resp.status_code == 404:
            raise UntrustedVendor(vendor_id, "vendor is not registered")
        if resp.status_code != 200:
            raise RegistryUnavailable(f"registry vendor lookup failed with HTTP {resp.status_code}")
        try:
            return VendorRecord.model_validate(resp.json())
        except (ValueError, ValidationError) as exc:
            raise RegistryUnavailable(f"registry vendor record is invalid: {exc}") from exc

    # ----------------------------------------------------------------- keys

    def _cached(self, vendor_id: str) -> list[dict[str, Any]] | None:
        entry = self._keys.get(vendor_id)
        if entry is None:
            return None
        keys, fetched_at = entry
        if self.clock.now() - fetched_at >= self.ttl:
            return None
        return keys

    async def keys_for(self, vendor_id: str, *, refresh: bool = False) -> list[dict[str, Any]]:
        """The registry-served public keys (JWK dicts) of a verified vendor, cached for the TTL.

        Raises ``UntrustedVendor`` on 404 (the vendor is unknown or not verified) and
        ``RegistryUnavailable`` when the registry cannot answer.
        """
        if not refresh and (keys := self._cached(vendor_id)) is not None:
            return keys
        lock = self._locks.setdefault(vendor_id, asyncio.Lock())
        async with lock:
            if not refresh and (keys := self._cached(vendor_id)) is not None:
                return keys  # another task refreshed while we waited
            self.key_fetches += 1
            resp = await self._get(f"/v2/vendors/{vendor_id}/keys")
            if resp.status_code == 404:
                self._keys.pop(vendor_id, None)
                raise UntrustedVendor(vendor_id)
            if resp.status_code != 200:
                raise RegistryUnavailable(f"registry keys lookup failed with HTTP {resp.status_code}")
            try:
                body = resp.json()
                raw_keys = body.get("keys") if isinstance(body, dict) else None
                if not isinstance(raw_keys, list):
                    raise ValueError("missing 'keys' list")
                if body.get("vendor_id") not in (None, vendor_id):
                    raise ValueError(f"key set is for {body.get('vendor_id')!r}")
                keys = [Jwk.model_validate(k).model_dump(mode="json") for k in raw_keys]
            except (ValueError, ValidationError) as exc:
                raise RegistryUnavailable(f"registry keys body is invalid: {exc}") from exc
            # Only keys owned by this vendor are usable for it.
            keys = [k for k in keys if str(k.get("kid", "")).startswith(f"{vendor_id}#")]
            self._keys[vendor_id] = (keys, self.clock.now())
            return keys

    def invalidate(self, vendor_id: str | None = None) -> None:
        """Drop cached keys for one vendor, or all."""
        if vendor_id is None:
            self._keys.clear()
        else:
            self._keys.pop(vendor_id, None)

    async def is_trusted(self, vendor_id: str) -> bool:
        """True if the registry currently serves keys for ``vendor_id``."""
        try:
            return bool(await self.keys_for(vendor_id))
        except TrustError:
            return False

    # ----------------------------------------------------------------- verification

    async def manifest_for(self, vendor_id: str) -> VendorManifest:
        """The registry-served manifest of a **verified** vendor (for binding 402 challenges)."""
        record = await self.get_vendor(vendor_id)
        if not record.verified:
            raise UntrustedVendor(vendor_id)
        return record.manifest

    async def _signature_keys(self, obj: Any, vendor_id: str) -> list[dict[str, Any]] | VerificationResult:
        """Trusted keys for checking ``obj``'s signature, or a failed result explaining why not."""
        if not isinstance(obj, Mapping):
            return VerificationResult(False, vendor_id, reason="not a JSON object", code="malformed")
        claimed = obj.get("vendor_id")
        if claimed is not None and claimed != vendor_id:
            return VerificationResult(False, vendor_id, reason=f"object names vendor {claimed!r}", code="vendor_mismatch")
        try:
            keys = await self.keys_for(vendor_id)
            sig = obj.get("signature")
            kid = sig.get("kid") if isinstance(sig, Mapping) else None
            if isinstance(kid, str) and kid.startswith(f"{vendor_id}#") and not any(k.get("kid") == kid for k in keys):
                # Possibly a rotated key: refresh, but at most once per cooldown so objects with
                # made-up kids cannot be used to hammer the registry.
                last = self._forced.get(vendor_id)
                if last is None or self.clock.now() - last >= self.refresh_cooldown:
                    self._forced[vendor_id] = self.clock.now()
                    keys = await self.keys_for(vendor_id, refresh=True)
            return keys
        except UntrustedVendor as exc:
            return VerificationResult(False, vendor_id, reason=exc.reason, code="untrusted_vendor")
        except RegistryUnavailable as exc:
            return VerificationResult(False, vendor_id, reason=str(exc), code="registry_unavailable")

    async def verify(self, obj: Mapping[str, Any], vendor_id: str) -> VerificationResult:
        """Verify a signed raw object (quote, receipt, order callback) as sent by ``vendor_id``.

        Never raises for bad input: every failure is an ``ok=False`` result with a ``code``.
        """
        keys = await self._signature_keys(obj, vendor_id)
        if isinstance(keys, VerificationResult):
            return keys
        sig = obj.get("signature")
        kid = sig.get("kid") if isinstance(sig, Mapping) and isinstance(sig.get("kid"), str) else None
        try:
            used = verify_or_raise(obj, keys, expected_owner=vendor_id)
        except SignatureInvalid as exc:
            return VerificationResult(False, vendor_id, kid=kid, reason=str(exc), code="bad_signature")
        return VerificationResult(True, vendor_id, kid=used)

    async def verify_as(self, raw: Mapping[str, Any], model: type[M], vendor_id: str) -> Verified[M]:
        """Verify the raw wire object, then parse it into ``model`` (``crypto.verify_signed``)."""
        keys = await self._signature_keys(raw, vendor_id)
        if isinstance(keys, VerificationResult):
            return Verified(keys)
        sig = raw.get("signature")
        kid = sig.get("kid") if isinstance(sig, Mapping) and isinstance(sig.get("kid"), str) else None
        try:
            value = verify_signed(raw, model, keys, expected_owner=vendor_id)
        except SignatureInvalid as exc:
            code: VerificationCode = "malformed" if "is not a valid" in str(exc) else "bad_signature"
            return Verified(VerificationResult(False, vendor_id, kid=kid, reason=str(exc), code=code))
        return Verified(VerificationResult(True, vendor_id, kid=kid), value)

    async def verify_quote(self, raw: Mapping[str, Any], vendor_id: str) -> Verified[Quote]:
        return await self.verify_as(raw, Quote, vendor_id)

    async def verify_receipt(self, raw: Mapping[str, Any], vendor_id: str) -> Verified[Receipt]:
        return await self.verify_as(raw, Receipt, vendor_id)

    async def verify_callback(self, raw: Mapping[str, Any], vendor_id: str) -> Verified[OrderCallback]:
        return await self.verify_as(raw, OrderCallback, vendor_id)
