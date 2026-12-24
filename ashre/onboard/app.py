"""HTTP face of the hosted operator, and the host router that serves every hosted shop on one port.

``create_operator_app(operator)`` — the onboarding API (used by the console's "Add your shop" page and by
``ashre onboard``):

=========================================  ===========================================================
``POST /v1/preview``                         import a shop's public catalog and show the mapping
``POST /v1/shops``                           onboard: import → host → register → verify (``live`` or
                                             ``awaiting_proof`` with instructions)
``GET  /v1/shops`` · ``GET /v1/shops/{id}``  hosted shops and their status
``POST /v1/shops/{id}/verify``               re-check after the merchant added the ownership proof
``POST /v1/shops/{id}/sync``                 re-read the shop (upsert, deprecate what is gone)
=========================================  ===========================================================

``HostRouter`` dispatches by ``Host`` header: a hosted shop's own origin (``{vendor_id}.shops.localhost``)
goes to that shop's vendor app, anything else to the operator API. One origin per shop keeps the manifest
at ``{origin}/.well-known/ashre.json`` (ASHRE-MAN-002).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ..protocol.errors import AshreError, ErrorCode
from ..registry.verify import VerificationFailed
from .importers import ImportFailed
from .operator import Operator, OnboardingError


class PreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    shop_url: str = Field(min_length=4, max_length=2048)
    feed_url: str | None = Field(default=None, max_length=2048)
    currency: str | None = Field(default=None, min_length=3, max_length=3)


class OnboardBody(PreviewBody):
    ships_to: list[str] = Field(min_length=1, max_length=60)
    vendor_id: str | None = Field(default=None, max_length=64)
    contact_email: str | None = Field(default=None, max_length=200)


def _error(status: int, code: str, message: str, details: dict[str, Any] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "details": details or {}}}, status_code=status)


def create_operator_app(operator: Operator, *, admin_key: str | None = None) -> FastAPI:
    """The operator API. ``admin_key``, when set, is required (``X-Operator-Key``) on every ``/v1`` route."""
    app = FastAPI(title="ASHRE hosted operator", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.operator = operator

    def denied(key: str | None) -> JSONResponse | None:
        if admin_key and key != admin_key:
            return _error(401, ErrorCode.UNAUTHORIZED.value, "missing or wrong X-Operator-Key")
        return None

    @app.exception_handler(ImportFailed)
    async def _import_failed(_req: Any, exc: ImportFailed) -> JSONResponse:
        return _error(422, "import_failed", str(exc))

    @app.exception_handler(OnboardingError)
    async def _onboarding(_req: Any, exc: OnboardingError) -> JSONResponse:
        status = 404 if str(exc).startswith("no hosted shop") else 409 if "already hosted" in str(exc) else 400
        return _error(status, "onboarding_failed", str(exc))

    @app.exception_handler(VerificationFailed)
    async def _unsafe(_req: Any, exc: VerificationFailed) -> JSONResponse:
        return _error(422, exc.reason, str(exc))

    @app.exception_handler(AshreError)
    async def _ashre(_req: Any, exc: AshreError) -> JSONResponse:
        return _error(exc.http_status, str(exc.code), exc.message, exc.details)

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"ok": True, "shops": len(operator.tenants)}

    @app.post("/v1/preview")
    async def preview(body: PreviewBody, x_operator_key: str | None = Header(None)) -> Any:
        if (resp := denied(x_operator_key)) is not None:
            return resp
        shop = await operator.preview(body.shop_url, feed_url=body.feed_url, currency=body.currency)
        return shop.preview(sample=8)

    @app.post("/v1/shops", status_code=201)
    async def onboard(body: OnboardBody, x_operator_key: str | None = Header(None)) -> Any:
        if (resp := denied(x_operator_key)) is not None:
            return resp
        result = await operator.onboard(body.shop_url, ships_to=body.ships_to, feed_url=body.feed_url,
                                        currency=body.currency, vendor_id=body.vendor_id,
                                        contact_email=body.contact_email)
        return result.to_dict()

    @app.get("/v1/shops")
    async def shops(x_operator_key: str | None = Header(None)) -> Any:
        if (resp := denied(x_operator_key)) is not None:
            return resp
        return {"shops": operator.list()}

    @app.get("/v1/shops/{vendor_id}")
    async def shop(vendor_id: str, x_operator_key: str | None = Header(None)) -> Any:
        if (resp := denied(x_operator_key)) is not None:
            return resp
        return operator._get(vendor_id).summary()

    @app.post("/v1/shops/{vendor_id}/verify")
    async def verify(vendor_id: str, x_operator_key: str | None = Header(None)) -> Any:
        if (resp := denied(x_operator_key)) is not None:
            return resp
        return await operator.verify(vendor_id)

    @app.post("/v1/shops/{vendor_id}/sync")
    async def sync(vendor_id: str, x_operator_key: str | None = Header(None)) -> Any:
        if (resp := denied(x_operator_key)) is not None:
            return resp
        return await operator.resync(vendor_id)

    return app


class HostRouter:
    """ASGI app: requests for a hosted shop's origin go to its vendor app; everything else to ``default``."""

    def __init__(self, default: Any) -> None:
        self.default = default
        self.hosts: dict[str, Any] = {}

    def mount(self, origin: str, app: Any) -> None:
        """Use as the operator's ``mount``: ``origin`` is ``http://{vendor_id}.shops.localhost:8300``."""
        self.hosts[urlparse(origin).netloc.lower()] = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            host = next((v.decode("latin-1").lower() for k, v in scope.get("headers", []) if k == b"host"), "")
            target = self.hosts.get(host)
            if target is None and ":" not in host:
                # Some clients omit the default port; match on the host name alone.
                target = next((a for h, a in self.hosts.items() if h.split(":")[0] == host), None)
            if target is not None:
                await target(scope, receive, send)
                return
        await self.default(scope, receive, send)
