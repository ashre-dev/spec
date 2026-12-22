"""Registry v2 (PLAN §4.10, milestone M4): registration, verification, discovery, health.

    POST /v2/vendors                  register or update a VendorManifest
    POST /v2/vendors/{id}/verify      well-known match + key challenge
    GET  /v2/vendors                  discover (q, category*, ships_to, currency, verified, status, limit)
    GET  /v2/vendors/{id}             VendorRecord
    GET  /v2/vendors/{id}/keys        KeySet, verified vendors only
    POST /v2/vendors/{id}/refresh     re-fetch well-known (catalog snapshot) + health probe
    GET  /v2/vendors/{id}/health      live MCP probe
    GET  /healthz

Trust rules:

* Caller-supplied ``verified`` is ignored; verification state comes only from ``/verify``.
* A ``vendor_id`` is bound to its first public key; a different key is ``409 conflict``.
* Re-registering with the same key and a changed manifest (anything except ``catalog``) puts the
  vendor back to ``pending``: the registry never vouches for content it has not verified.
* On successful verification the record adopts the manifest the vendor serves from its own origin,
  so what discovery shows as verified is exactly what the vendor publishes.

The registry is never in the payment path. Errors are ``{"error": {code, message, details}}``.
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__
from ..protocol.canonical import canonical_json
from ..protocol.clock import Clock, SystemClock, now_iso
from ..protocol.crypto import public_key_from_jwk
from ..protocol.errors import AshreError, ErrorCode, SignatureInvalid
from ..protocol.models import KeySet, VendorManifest, VendorRecord, VendorStatus
from .discovery import DiscoverQuery, discover
from .health import probe_health
from .store import RegistryStore
from .verify import IDENTITY_MISMATCH, VerificationFailed, fetch_well_known, match_well_known, same_key, verify_vendor

SERVICE = "ashre-registry"
MAX_LIMIT = 100
_NON_MATERIAL_FIELDS = {"catalog", "verified"}


def _error(status: int, code: ErrorCode | str, message: str, details: dict[str, Any] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": str(code), "message": message,
                                                               "details": details or {}}})


def _install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AshreError)
    async def _ashre(_: Request, exc: AshreError) -> JSONResponse:
        return _error(exc.http_status, exc.code, exc.message, exc.details)

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        errors = [{"loc": [str(p) for p in e.get("loc", ())], "msg": str(e.get("msg", "")), "type": str(e.get("type", ""))}
                  for e in exc.errors()]
        return _error(400, ErrorCode.INVALID_REQUEST, "request validation failed", {"errors": errors})

    @app.exception_handler(StarletteHTTPException)
    async def _http(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = ErrorCode.NOT_FOUND if exc.status_code == 404 else ErrorCode.INVALID_REQUEST
        return _error(exc.status_code, code, str(exc.detail))

    @app.exception_handler(Exception)
    async def _crash(_: Request, exc: Exception) -> JSONResponse:  # pragma: no cover - defensive
        return _error(500, ErrorCode.INTERNAL_ERROR, "internal error")


def _material(manifest: VendorManifest) -> bytes:
    """Canonical bytes of everything in a manifest that verification vouches for."""
    data = manifest.model_dump(mode="json")
    return canonical_json({k: v for k, v in data.items() if k not in _NON_MATERIAL_FIELDS})


def _fingerprint(manifest: VendorManifest) -> bytes:
    return canonical_json(manifest.model_dump(mode="json", exclude={"verified"}))


def _record_json(record: VendorRecord) -> dict[str, Any]:
    return record.model_dump(mode="json")


def create_registry_app(
    db_path: str = ":memory:",
    *,
    clock: Clock | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    """Build the registry. ``http_client`` is used for every outbound call to vendors."""
    clock = clock or SystemClock()
    owns_http = http_client is None
    http = http_client or httpx.AsyncClient(timeout=10.0, follow_redirects=False)
    store = RegistryStore(db_path)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        store.close()  # runs under a real server; in-process tests close app.state.store themselves
        if owns_http:
            await http.aclose()

    app = FastAPI(title=SERVICE, version=__version__, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.store = store
    app.state.clock = clock
    app.state.http = http
    _install_error_handlers(app)

    def get_or_404(vendor_id: str) -> VendorRecord:
        record = store.get(vendor_id)
        if record is None:
            raise AshreError(ErrorCode.NOT_FOUND, f"vendor {vendor_id!r} is not registered", {"vendor_id": vendor_id})
        return record

    def changed_during(vendor_id: str, before: bytes) -> bool:
        current = store.get(vendor_id)
        return current is None or _fingerprint(current.manifest) != before

    # ------------------------------------------------------------------ health

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", "service": SERVICE, "version": __version__, "vendors": store.count()}

    # ------------------------------------------------------------------ registration

    @app.post("/v2/vendors")
    async def register(body: VendorManifest) -> JSONResponse:
        manifest = body.model_copy(update={"verified": False})  # caller-supplied flag is ignored
        try:
            public_key_from_jwk(manifest.public_key.model_dump(mode="json"))
        except SignatureInvalid as exc:
            raise AshreError(ErrorCode.INVALID_REQUEST, f"public_key is not usable: {exc}",
                             {"kid": manifest.public_key.kid}) from exc
        now = now_iso(clock)
        existing = store.get(manifest.vendor_id)
        if existing is None:
            try:
                record = store.insert(manifest, now)
            except sqlite3.IntegrityError:  # lost a race with a concurrent registration
                existing = store.get(manifest.vendor_id)
            else:
                return JSONResponse(_record_json(record), status_code=201)
        assert existing is not None
        if not same_key(existing.manifest.public_key, manifest.public_key):
            raise AshreError(ErrorCode.CONFLICT,
                             f"vendor {manifest.vendor_id!r} is registered with a different public key",
                             {"vendor_id": manifest.vendor_id, "registered_kid": existing.manifest.public_key.kid,
                              "submitted_kid": manifest.public_key.kid})
        if _material(existing.manifest) == _material(manifest):
            changed = _fingerprint(existing.manifest) != _fingerprint(manifest)  # catalog stats only
            record = store.update(manifest.vendor_id, manifest=manifest, now=now if changed else None)
            return JSONResponse(_record_json(record), status_code=200)
        endpoint_changed = existing.manifest.mcp_endpoint != manifest.mcp_endpoint
        status = VendorStatus.SUSPENDED if existing.status == VendorStatus.SUSPENDED else VendorStatus.PENDING
        fields: dict[str, Any] = {"manifest": manifest, "status": status, "verified_at": None, "verification_error": None}
        if endpoint_changed:
            fields["health"] = None
        record = store.update(manifest.vendor_id, now=now, **fields)
        return JSONResponse(_record_json(record), status_code=200)

    # ------------------------------------------------------------------ verification

    @app.post("/v2/vendors/{vendor_id}/verify")
    async def verify(vendor_id: str) -> JSONResponse:
        record = get_or_404(vendor_id)
        if record.status == VendorStatus.SUSPENDED:
            raise AshreError(ErrorCode.CONFLICT, f"vendor {vendor_id!r} is suspended", {"vendor_id": vendor_id})
        before = _fingerprint(record.manifest)
        conflict = AshreError(ErrorCode.CONFLICT, "registration changed during verification; retry",
                              {"vendor_id": vendor_id})
        try:
            outcome = await verify_vendor(record.manifest, http, clock)
        except VerificationFailed as failure:
            if changed_during(vendor_id, before):
                raise conflict
            failed = store.update(vendor_id, now=now_iso(clock), status=VendorStatus.FAILED, verified_at=None,
                                  verification_error=str(failure))
            return _error(422, ErrorCode.INVALID_REQUEST, f"verification failed: {failure.reason}",
                          {"vendor_id": vendor_id, "reason": failure.reason, "verification_error": str(failure),
                           "record": _record_json(failed)})
        if changed_during(vendor_id, before):
            raise conflict
        now = now_iso(clock)
        served = outcome.well_known
        verified = store.update(vendor_id, now=now, manifest=served, status=VendorStatus.VERIFIED, verified_at=now,
                                verification_error=None, catalog=served.catalog)
        return JSONResponse(_record_json(verified), status_code=200)

    # ------------------------------------------------------------------ discovery & reads

    @app.get("/v2/vendors")
    async def discover_vendors(
        q: str | None = Query(None, max_length=200),
        category: list[str] = Query([]),
        ships_to: str | None = Query(None, min_length=2, max_length=2),
        currency: str | None = Query(None, min_length=3, max_length=3),
        verified: bool | None = Query(None),
        status: VendorStatus | None = Query(None),
        limit: int = Query(20, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        query = DiscoverQuery(q=q, categories=category, ships_to=ships_to, currency=currency, verified=verified,
                              status=status, limit=limit)
        records, total = discover(store.all(), query)
        return {"count": len(records), "total": total, "vendors": [_record_json(r) for r in records]}

    @app.get("/v2/vendors/{vendor_id}")
    async def get_vendor(vendor_id: str) -> dict[str, Any]:
        return _record_json(get_or_404(vendor_id))

    @app.get("/v2/vendors/{vendor_id}/keys")
    async def get_keys(vendor_id: str) -> dict[str, Any]:
        record = store.get(vendor_id)
        if record is None or record.status != VendorStatus.VERIFIED:
            raise AshreError(ErrorCode.NOT_FOUND, f"no verified keys for vendor {vendor_id!r}", {"vendor_id": vendor_id})
        return KeySet(vendor_id=vendor_id, keys=[record.manifest.public_key]).model_dump(mode="json")

    # ------------------------------------------------------------------ refresh & health

    @app.post("/v2/vendors/{vendor_id}/refresh")
    async def refresh(vendor_id: str) -> dict[str, Any]:
        record = get_or_404(vendor_id)
        before = _fingerprint(record.manifest)
        health = await probe_health(record.manifest.mcp_endpoint, http, clock)
        well_known: dict[str, Any] = {"status": "ok", "error": None}
        served = None
        try:
            served = await fetch_well_known(record.manifest, http)
            match_well_known(record.manifest, served)
        except VerificationFailed as failure:
            served = None
            well_known = {"status": "error", "error": str(failure)}
            if (failure.reason in IDENTITY_MISMATCH and record.status == VendorStatus.VERIFIED
                    and not changed_during(vendor_id, before)):
                # The origin no longer serves the verified identity: stop vouching for it.
                store.update(vendor_id, now=now_iso(clock), status=VendorStatus.FAILED, verified_at=None,
                             verification_error=str(failure))
        if changed_during(vendor_id, before):
            current = get_or_404(vendor_id)
            return {**_record_json(current), "refresh": {"well_known": {"status": "skipped",
                                                                         "error": "registration changed during refresh"}}}
        fields: dict[str, Any] = {"health": health}
        if served is not None:
            fields["catalog"] = served.catalog
            fields["manifest"] = record.manifest.model_copy(update={"catalog": served.catalog})
        current = store.update(vendor_id, **fields)
        return {**_record_json(current), "refresh": {"well_known": well_known}}

    @app.get("/v2/vendors/{vendor_id}/health")
    async def health(vendor_id: str) -> dict[str, Any]:
        record = get_or_404(vendor_id)
        report = await probe_health(record.manifest.mcp_endpoint, http, clock)
        current = store.get(vendor_id)
        if current is not None and current.manifest.mcp_endpoint == record.manifest.mcp_endpoint:
            store.update(vendor_id, health=report)
        return report.model_dump(mode="json")

    return app
