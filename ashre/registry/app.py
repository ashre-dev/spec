"""Registry v2 (PLAN §4.10, milestone M4): registration, verification, discovery, health.

    POST /v2/vendors                  register or update a VendorManifest
    POST /v2/vendors/{id}/verify      well-known match + key challenge
    GET  /v2/vendors                  discover (q, category*, ships_to, currency, verified, status, limit)
    GET  /v2/vendors/{id}             VendorRecord (+ ``pending_manifest``)
    GET  /v2/vendors/{id}/keys        KeySet, verified vendors only
    POST /v2/vendors/{id}/refresh     re-fetch well-known (catalog snapshot) + health probe
    GET  /v2/vendors/{id}/health      live MCP probe
    GET  /healthz

Trust rules (PLAN §2.3, §4.3, R0-01):

* Caller-supplied ``verified`` is ignored; verification state comes only from ``/verify``.
* A ``vendor_id`` is bound to its first public key; a different key is ``409 conflict``.
* An update to an **unverified** vendor replaces its manifest. An update to a **verified** vendor is
  stored as a *pending manifest*: the served manifest and the verified status stay unchanged until a
  successful ``/verify`` promotes it. A pending update that fails verification is discarded and the
  vendor stays verified. So an unauthenticated caller can neither swap a verified vendor's endpoint
  or payment terms nor knock it out of verified discovery.
* ``/verify`` sends ``{nonce, audience: registry_id}`` and requires the signed response to carry the
  endpoint being verified and this registry's id, which defeats relayed challenges.
* On success the record adopts the manifest the vendor serves from its own origin.
* Only an identity mismatch, a bad or missing signature, or a derivable key demotes a verified vendor
  (PLAN §4.13.17, R1-12). Transient failures (unreachable, timeout, 5xx, parse errors, unsafe-URL
  resolution) during ``/verify`` or ``/refresh`` are recorded in ``health`` and ``verification_error``
  and leave ``verified`` unchanged.
* Every vendor-supplied URL (well-known, challenge, MCP endpoint) passes
  ``ashre.netpolicy.check_outbound_url`` first (``allow_private_urls`` for dev stacks); redirects are
  never followed (§4.13.16, R1-11). Manifests carrying the derivable development key are refused
  unless ``allow_dev_keys`` (§4.13.15, R1-13).

The registry is never in the payment path. Errors are ``{"error": {code, message, details}}``;
verification failures are ``verification_failed`` (422).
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
from ..protocol.models import HealthReport, KeySet, Profile, VendorManifest, VendorRecord, VendorStatus
from .discovery import DiscoverQuery, discover
from .health import probe_health
from .store import RegistryStore
from .verify import (
    DEFAULT_REGISTRY_ID,
    DEMOTING_REASONS,
    Resolver,
    TxtResolver,
    UNREACHABLE_REASONS,
    VerificationFailed,
    check_key_policy,
    fetch_well_known,
    is_dev_key,
    match_well_known,
    same_key,
    url_policy,
    verify_vendor,
)

SERVICE = "ashre-registry"
MAX_LIMIT = 100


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


def _fingerprint(manifest: VendorManifest | None) -> bytes:
    if manifest is None:
        return b"null"
    return canonical_json(manifest.model_dump(mode="json", exclude={"verified"}))


def _state(record: VendorRecord | None) -> bytes:
    """Everything a concurrent registration could change: served + pending manifest."""
    if record is None:
        return b""
    return _fingerprint(record.manifest) + b"|" + _fingerprint(RegistryStore.pending_manifest(record))


def _record_json(record: VendorRecord) -> dict[str, Any]:
    data = record.model_dump(mode="json")
    data.setdefault("pending_manifest", None)
    return data


def create_registry_app(
    db_path: str = ":memory:",
    *,
    clock: Clock | None = None,
    http_client: httpx.AsyncClient | None = None,
    registry_id: str = DEFAULT_REGISTRY_ID,
    allow_private_urls: bool = False,
    allow_dev_keys: bool = False,
    url_resolver: Resolver | None = None,
    txt_resolver: TxtResolver | None = None,
) -> FastAPI:
    """Build the registry.

    * ``http_client`` is used for every outbound call to vendors; it must not follow redirects.
    * ``registry_id`` is the audience this registry puts in key challenges and requires vendors to echo.
    * ``allow_private_urls`` lets vendor URLs point at localhost/private addresses (dev stacks only).
    * ``allow_dev_keys`` accepts the derivable ``KeyPair.deterministic(vendor_id)`` key (dev stacks only).
    * ``url_resolver`` replaces DNS resolution in the URL policy (tests).
    * ``txt_resolver`` looks up DNS TXT records for the catalog profile's shop-ownership proof; without one,
      only the homepage ``<meta name="ashre-vendor">`` proof is checked.
    """
    if not registry_id:
        raise ValueError("registry_id must not be empty")
    if http_client is not None and http_client.follow_redirects:
        raise ValueError("the registry's http_client must not follow redirects (PLAN §4.13.16)")
    clock = clock or SystemClock()
    owns_http = http_client is None
    http = http_client or httpx.AsyncClient(timeout=10.0, follow_redirects=False)
    store = RegistryStore(db_path)
    url_check = url_policy(allow_private=allow_private_urls, resolver=url_resolver)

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
    app.state.registry_id = registry_id
    app.state.allow_private_urls = allow_private_urls
    app.state.allow_dev_keys = allow_dev_keys
    _install_error_handlers(app)

    def transient_health(failure: VerificationFailed) -> HealthReport:
        status = "unreachable" if failure.reason in UNREACHABLE_REASONS else "degraded"
        return HealthReport(status=status, latency_ms=None, checked_at=now_iso(clock), detail=str(failure))

    def get_or_404(vendor_id: str) -> VendorRecord:
        record = store.get(vendor_id)
        if record is None:
            raise AshreError(ErrorCode.NOT_FOUND, f"vendor {vendor_id!r} is not registered", {"vendor_id": vendor_id})
        return record

    def changed_during(vendor_id: str, before: bytes) -> bool:
        return _state(store.get(vendor_id)) != before

    # ------------------------------------------------------------------ health

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", "service": SERVICE, "version": __version__, "registry_id": registry_id,
                "vendors": store.count()}

    # ------------------------------------------------------------------ registration

    @app.post("/v2/vendors")
    async def register(body: VendorManifest) -> JSONResponse:
        manifest = body.model_copy(update={"verified": False})  # caller-supplied flag is ignored
        try:
            public_key_from_jwk(manifest.public_key.model_dump(mode="json"))
        except SignatureInvalid as exc:
            raise AshreError(ErrorCode.INVALID_REQUEST, f"public_key is not usable: {exc}",
                             {"kid": manifest.public_key.kid}) from exc
        if not allow_dev_keys and is_dev_key(manifest):
            raise AshreError(ErrorCode.INVALID_REQUEST,
                             "public_key is the derivable development key for this vendor id; "
                             "configure a real signing seed",
                             {"reason": "dev_key", "kid": manifest.public_key.kid})
        now = now_iso(clock)
        vendor_id = manifest.vendor_id
        existing = store.get(vendor_id)
        if existing is None:
            try:
                record = store.insert(manifest, now)
            except sqlite3.IntegrityError:  # lost a race with a concurrent registration
                existing = store.get(vendor_id)
            else:
                return JSONResponse(_record_json(record), status_code=201)
        assert existing is not None
        if not same_key(existing.manifest.public_key, manifest.public_key):
            raise AshreError(ErrorCode.CONFLICT, f"vendor {vendor_id!r} is registered with a different public key",
                             {"vendor_id": vendor_id, "registered_kid": existing.manifest.public_key.kid,
                              "submitted_kid": manifest.public_key.kid})

        if existing.status == VendorStatus.VERIFIED:
            # Never swap a verified manifest unverified: park the update until /verify promotes it.
            pending = None if _fingerprint(existing.manifest) == _fingerprint(manifest) else manifest
            if _fingerprint(RegistryStore.pending_manifest(existing)) == _fingerprint(pending):
                return JSONResponse(_record_json(existing), status_code=200)
            record = store.update(vendor_id, now=now, pending_manifest=pending)
            return JSONResponse(_record_json(record), status_code=200)

        # Unverified (pending, failed, suspended): the update simply replaces the manifest.
        if _fingerprint(existing.manifest) == _fingerprint(manifest):
            return JSONResponse(_record_json(existing), status_code=200)
        fields: dict[str, Any] = {"manifest": manifest, "pending_manifest": None}
        if existing.status == VendorStatus.FAILED:
            fields.update(status=VendorStatus.PENDING, verification_error=None)
        if existing.manifest.mcp_endpoint != manifest.mcp_endpoint:
            fields["health"] = None
        record = store.update(vendor_id, now=now, **fields)
        return JSONResponse(_record_json(record), status_code=200)

    # ------------------------------------------------------------------ verification

    @app.post("/v2/vendors/{vendor_id}/verify")
    async def verify(vendor_id: str) -> JSONResponse:
        record = get_or_404(vendor_id)
        if record.status == VendorStatus.SUSPENDED:
            raise AshreError(ErrorCode.CONFLICT, f"vendor {vendor_id!r} is suspended", {"vendor_id": vendor_id})
        pending = RegistryStore.pending_manifest(record)
        candidate = pending or record.manifest
        before = _state(record)
        conflict = AshreError(ErrorCode.CONFLICT, "registration changed during verification; retry",
                              {"vendor_id": vendor_id})
        try:
            outcome = await verify_vendor(candidate, http, clock, registry_id=registry_id, url_check=url_check,
                                          allow_dev_keys=allow_dev_keys, txt_resolver=txt_resolver)
        except VerificationFailed as failure:
            if changed_during(vendor_id, before):
                raise conflict
            now = now_iso(clock)
            demoted = False
            if pending is not None:
                # A failed update is discarded; the served manifest and verified status are untouched.
                current = store.update(vendor_id, now=now, pending_manifest=None)
            elif record.status == VendorStatus.VERIFIED and failure.reason not in DEMOTING_REASONS:
                # Transient (vendor restarting, 5xx, timeout, DNS): record it, keep vouching (R1-12).
                current = store.update(vendor_id, verification_error=str(failure), health=transient_health(failure))
            else:
                demoted = record.status == VendorStatus.VERIFIED
                current = store.update(vendor_id, now=now, status=VendorStatus.FAILED, verified_at=None,
                                       verification_error=str(failure))
            raise AshreError(ErrorCode.VERIFICATION_FAILED, f"verification failed: {failure.reason}",
                             {"vendor_id": vendor_id, "reason": failure.reason, "verification_error": str(failure),
                              "pending_update_discarded": pending is not None, "demoted": demoted,
                              "record": _record_json(current)})
        if changed_during(vendor_id, before):
            raise conflict
        now = now_iso(clock)
        served = outcome.well_known
        fields: dict[str, Any] = {"manifest": served, "pending_manifest": None, "status": VendorStatus.VERIFIED,
                                  "verified_at": now, "verification_error": None, "catalog": served.catalog}
        if served.mcp_endpoint != record.manifest.mcp_endpoint:
            fields["health"] = None  # the old probe was for another endpoint
        verified = store.update(vendor_id, now=now, **fields)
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
        profile: Profile | None = Query(None),
        limit: int = Query(20, ge=1, le=MAX_LIMIT),
    ) -> dict[str, Any]:
        query = DiscoverQuery(q=q, categories=category, ships_to=ships_to, currency=currency, verified=verified,
                              status=status, profile=profile, limit=limit)
        records, total = discover(store.all(), query)
        vendors = []
        for r in records:
            data = r.model_dump(mode="json")
            data.pop("pending_manifest", None)  # discovery serves verified/served content only
            vendors.append(data)
        return {"count": len(vendors), "total": total, "vendors": vendors}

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
        before = _state(record)
        health = await probe_health(record.manifest.mcp_endpoint, http, clock, url_check=url_check)
        well_known: dict[str, Any] = {"status": "ok", "error": None}
        served = None
        try:
            check_key_policy(record.manifest, allow_dev_keys=allow_dev_keys)
            served = await fetch_well_known(record.manifest, http, url_check=url_check)
            match_well_known(record.manifest, served)
        except VerificationFailed as failure:
            served = None
            well_known = {"status": "error", "error": str(failure)}
            if record.status == VendorStatus.VERIFIED and not changed_during(vendor_id, before):
                if failure.reason in DEMOTING_REASONS:
                    # The origin no longer serves the verified identity: stop vouching for it.
                    store.update(vendor_id, now=now_iso(clock), status=VendorStatus.FAILED, verified_at=None,
                                 verification_error=str(failure))
                else:  # transient: recorded, verified status unchanged (R1-12)
                    store.update(vendor_id, verification_error=str(failure))
        if changed_during(vendor_id, before):
            current = get_or_404(vendor_id)
            return {**_record_json(current), "refresh": {"well_known": {"status": "skipped",
                                                                         "error": "registration changed during refresh"}}}
        fields: dict[str, Any] = {"health": health}
        if served is not None:
            fields["catalog"] = served.catalog
            fields["manifest"] = record.manifest.model_copy(update={"catalog": served.catalog})
            if record.status == VendorStatus.VERIFIED:
                fields["verification_error"] = None  # an earlier transient failure has cleared
        current = store.update(vendor_id, **fields)
        return {**_record_json(current), "refresh": {"well_known": well_known}}

    @app.get("/v2/vendors/{vendor_id}/health")
    async def health(vendor_id: str) -> dict[str, Any]:
        record = get_or_404(vendor_id)
        report = await probe_health(record.manifest.mcp_endpoint, http, clock, url_check=url_check)
        current = store.get(vendor_id)
        if current is not None and current.manifest.mcp_endpoint == record.manifest.mcp_endpoint:
            store.update(vendor_id, health=report)
        return report.model_dump(mode="json")

    return app
