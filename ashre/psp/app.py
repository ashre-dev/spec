"""``ashre-pay-sim``: a local, Stripe-like payment processor (PLAN §4.9, milestone M3).

Endpoints::

    POST /v1/accounts                          X-Psp-Admin                   idempotent upsert
    GET  /v1/accounts
    POST /v1/payment_intents?confirm=bool      PaymentIntentCreate           create (and confirm)
    POST /v1/payment_intents/{id}/confirm                                    requires_confirmation → …
    POST /v1/payment_intents/{id}/settle       X-Psp-Admin                   processing → succeeded
    POST /v1/payment_intents/{id}/refund       X-Psp-Account | X-Psp-Admin   succeeded → refunded
    GET  /v1/payment_intents/{id}              X-Psp-Account | X-Psp-Payer   scoped retrieval
    GET  /v1/payment_intents?destination=…     X-Psp-Account                 list own intents
    GET  /healthz

Trust boundary (as in Stripe Connect): a vendor reads and refunds intents only through its own
account scope (``X-Psp-Account``); a buyer reads only its own payments (``X-Psp-Payer``). Anything
else is **404**, indistinguishable from an unknown id. Simulator controls (``settle``, account
admin) need the admin key in ``X-Psp-Admin`` (PLAN §4.13.11, R0-10); a wrong or missing key is 401.
Idempotency keys are scoped per payer. Errors are ``{"error": {code, message, details}}``.

Account scope is a bare account name, not a per-account secret (PLAN §1.1: no multi-tenant auth in
v0.2), so the scope headers model the boundary rather than enforce it against a hostile client.
"""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__
from ..protocol.clock import Clock, SystemClock
from ..protocol.errors import AshreError, ErrorCode
from ..protocol.models import Params, PaymentIntentCreate, PaymentIntentStatus
from .store import PspStore

SERVICE = "ashre-pay-sim"
ACCOUNT_HEADER = "X-Psp-Account"
PAYER_HEADER = "X-Psp-Payer"
REPLAY_HEADER = "Idempotent-Replayed"
ADMIN_HEADER = "X-Psp-Admin"
DEFAULT_ADMIN_KEY = "psp-admin-dev"
"""Dev default; real dev stacks pass their own ``admin_key``."""


class AccountCreate(Params):
    """Body of ``POST /v1/accounts``."""

    account_id: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    display_name: str | None = Field(default=None, min_length=1, max_length=120)


def _error(status: int, code: ErrorCode | str, message: str, details: dict[str, Any] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": {"code": str(code), "message": message,
                                                               "details": details or {}}})


def install_error_handlers(app: FastAPI) -> None:
    """Render every failure as ``{"error": {code, message, details}}``."""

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


def create_psp_app(db_path: str = ":memory:", *, clock: Clock | None = None,
                   admin_key: str = DEFAULT_ADMIN_KEY) -> FastAPI:
    """Build the simulator. State lives in SQLite at ``db_path`` (``":memory:"`` for tests).

    ``admin_key`` guards simulator controls (``settle``, account upsert) via ``X-Psp-Admin``.
    """
    if not admin_key:
        raise ValueError("admin_key must not be empty")
    clock = clock or SystemClock()
    store = PspStore(db_path, clock=clock)

    def is_admin(request: Request) -> bool:
        supplied = request.headers.get(ADMIN_HEADER)
        return supplied is not None and hmac.compare_digest(supplied.encode(), admin_key.encode())

    def require_admin(request: Request) -> None:
        if not is_admin(request):
            raise AshreError(ErrorCode.UNAUTHORIZED, f"this simulator control requires a valid {ADMIN_HEADER} header")

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        store.close()  # runs under a real server; in-process tests close app.state.store themselves

    app = FastAPI(title=SERVICE, version=__version__, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.store = store
    app.state.clock = clock
    install_error_handlers(app)

    def not_found(intent_id: str) -> AshreError:
        return AshreError(ErrorCode.NOT_FOUND, f"payment intent {intent_id!r} not found", {"id": intent_id})

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        return {"status": "ok", "service": SERVICE, "version": __version__}

    # ------------------------------------------------------------------ accounts

    @app.post("/v1/accounts")
    async def upsert_account(body: AccountCreate, request: Request) -> dict[str, str]:
        require_admin(request)
        return store.upsert_account(body.account_id, body.display_name)

    @app.get("/v1/accounts")
    async def list_accounts() -> dict[str, Any]:
        return {"data": store.list_accounts()}

    # ------------------------------------------------------------------ payment intents

    @app.post("/v1/payment_intents")
    async def create_intent(body: PaymentIntentCreate, confirm: bool = Query(False)) -> JSONResponse:
        intent, replayed = store.create_intent(body, confirm=confirm)
        headers = {REPLAY_HEADER: "true"} if replayed else {}
        return JSONResponse(intent.model_dump(mode="json"), headers=headers)

    @app.get("/v1/payment_intents")
    async def list_intents(
        request: Request,
        destination: str | None = Query(None, max_length=64),
        status: PaymentIntentStatus | None = Query(None),
        limit: int = Query(100, ge=1, le=1000),
    ) -> dict[str, Any]:
        scope = request.headers.get(ACCOUNT_HEADER)
        destination = destination or scope
        if not scope or scope != destination:
            raise AshreError(ErrorCode.ACCESS_DENIED,
                             f"listing requires the {ACCOUNT_HEADER} header to equal the destination",
                             {"destination": destination})
        return {"data": [i.model_dump(mode="json") for i in store.list_intents(destination, status=status, limit=limit)]}

    @app.get("/v1/payment_intents/{intent_id}")
    async def retrieve_intent(intent_id: str, request: Request) -> dict[str, Any]:
        intent = store.get_intent(intent_id)
        account = request.headers.get(ACCOUNT_HEADER)
        payer = request.headers.get(PAYER_HEADER)
        visible = intent is not None and (
            (account is not None and account == intent.destination)
            or (payer is not None and payer == intent.payer_id)
        )
        if not visible:
            raise not_found(intent_id)
        return intent.model_dump(mode="json")

    @app.post("/v1/payment_intents/{intent_id}/confirm")
    async def confirm_intent(intent_id: str) -> dict[str, Any]:
        return store.confirm(intent_id).model_dump(mode="json")

    @app.post("/v1/payment_intents/{intent_id}/settle")
    async def settle_intent(intent_id: str, request: Request) -> dict[str, Any]:
        require_admin(request)
        return store.settle(intent_id).model_dump(mode="json")

    @app.post("/v1/payment_intents/{intent_id}/refund")
    async def refund_intent(intent_id: str, request: Request) -> dict[str, Any]:
        if is_admin(request):
            return store.refund(intent_id).model_dump(mode="json")
        account = request.headers.get(ACCOUNT_HEADER)
        if not account:
            raise not_found(intent_id)  # no scope: indistinguishable from an unknown id
        return store.refund(intent_id, account_id=account).model_dump(mode="json")

    return app
