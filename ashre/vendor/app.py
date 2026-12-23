"""FastAPI factory for a vendor agent: MCP tools, well-known endpoints and the admin API.

    app = create_vendor_app(config, clock=clock, http_client=http, gateway=ledger.gateway("acct_x"))
    service = app.state.service

Everything is initialised eagerly in the factory (lifespan events do not run under
``httpx.ASGITransport``); nothing happens at import time.
"""

from __future__ import annotations

import os
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from ..payments.base import PaymentGateway
from ..protocol.clock import Clock, SystemClock
from ..protocol.crypto import KeyPair
from ..protocol.errors import AshreError, ErrorCode
from ..protocol.version import PROTOCOL_VERSION
from .admin import admin_router, error_response
from .config import DevKeyRefused, VendorConfig
from .mcp_tools import build_mcp_server
from .service import VendorService, default_gateway
from .well_known import well_known_router


def _json_safe_errors(errors: list[Any]) -> list[dict[str, Any]]:
    return [
        {"loc": [str(p) for p in e.get("loc", ())], "msg": str(e.get("msg", "")), "type": str(e.get("type", ""))}
        for e in errors
    ]


def install_error_handlers(app: FastAPI) -> None:
    """REST errors as ``{"error": {code, message, details}}``; validation failures → 400 ``invalid_request``."""

    @app.exception_handler(AshreError)
    async def _ashre_error(request: Request, exc: AshreError) -> JSONResponse:
        return error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(AshreError(ErrorCode.INVALID_REQUEST, "request validation failed",
                                         {"errors": _json_safe_errors(list(exc.errors()))}))


def create_vendor_app(
    config: VendorConfig,
    *,
    clock: Clock | None = None,
    http_client: httpx.AsyncClient | None = None,
    gateway: PaymentGateway | None = None,
    keypair: KeyPair | None = None,
    url_resolver: Any = None,
) -> FastAPI:
    """Build a vendor agent app. ``app.state.service`` is the ``VendorService``.

    ``gateway`` defaults to the PSP at ``config.payment.psp_url`` (imported lazily); ``keypair``
    defaults to ``config.keypair()``; ``http_client`` is used for PSP calls and order callbacks;
    ``url_resolver`` replaces DNS resolution in the callback URL policy (tests).

    Raises ``DevKeyRefused`` when the signing key would be the development key derivable from the
    vendor id (no ``signing_seed_b64``) and ``config.dev_mode`` is false (PLAN §4.13.15). A key
    injected explicitly with ``keypair=`` is the caller's responsibility and always accepted.
    """
    effective = keypair or config.keypair()
    if keypair is None and not config.dev_mode and config.is_dev_key(effective):
        raise DevKeyRefused(
            f"{config.vendor_id}: refusing to sign with the development key derivable from the vendor id; "
            "configure signing_seed_b64 (SIGNING_SEED) or set dev_mode=True (ASHRE_DEV_MODE=1) for local use")
    service = VendorService(
        config,
        clock=clock or SystemClock(),
        keypair=effective,
        gateway=gateway or default_gateway(config, http_client),
        http_client=http_client,
        url_resolver=url_resolver,
    )
    docs = {} if config.dev_mode else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    app = FastAPI(title=f"ASHRE vendor agent: {config.name}", version=PROTOCOL_VERSION,
                  description=f"MCP endpoint at {config.mcp_path}; admin API under /admin.", **docs)
    app.state.service = service
    app.state.config = config
    install_error_handlers(app)
    app.include_router(build_mcp_server(service).router(config.mcp_path))
    app.include_router(well_known_router(service))
    app.include_router(admin_router(service))
    return app


def create_app_from_env() -> FastAPI:
    """App for ``uvicorn --factory ashre.vendor.app:create_app_from_env``.

    Environment: ``VENDOR`` (seed vendor id, required), ``ASHRE_ADMIN_KEY`` (required),
    ``BASE_URL`` (default ``http://localhost:$PORT``), ``PORT`` (default 8201), ``DB_PATH``
    (default ``var/<vendor>.db``), ``PSP_URL``, ``PSP_SECRET_KEY`` (the vendor's PSP account secret),
    ``SIGNING_SEED`` (base64url; required unless ``ASHRE_DEV_MODE=1``), ``ORDER_TOKEN_SECRET`` (base64url; a
    random secret persisted in the store when unset),
    ``ALLOW_PRIVATE_CALLBACKS=1`` (dev stack: allow callbacks to localhost).
    """
    vendor_id = os.environ["VENDOR"]
    port = os.environ.get("PORT", "8201")
    db_path = os.environ.get("DB_PATH", f"var/{vendor_id}.db")
    if db_path != ":memory:":
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
    config = VendorConfig.from_seed(
        vendor_id,
        os.environ.get("BASE_URL", f"http://localhost:{port}"),
        admin_key=os.environ["ASHRE_ADMIN_KEY"],
        db_path=db_path,
        signing_seed_b64=os.environ.get("SIGNING_SEED") or None,
        psp_url=os.environ.get("PSP_URL") or None,
        allow_private_callbacks=os.environ.get("ALLOW_PRIVATE_CALLBACKS", "") in ("1", "true", "yes"),
        dev_mode=os.environ.get("ASHRE_DEV_MODE", "") in ("1", "true", "yes"),
        psp_secret_key=os.environ.get("PSP_SECRET_KEY") or None,
        order_token_secret=os.environ.get("ORDER_TOKEN_SECRET") or None,
    )
    return create_vendor_app(config)
