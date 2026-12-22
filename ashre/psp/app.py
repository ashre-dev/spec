"""``ashre-pay-sim``: a local, Stripe-like payment processor (PLAN §4.9, §4.13.11, milestone M3).

Endpoints and credentials::

    POST /v1/accounts                       admin                  upsert; returns {account_id, display_name, secret_key}
    GET  /v1/accounts                       admin                  list accounts (never secrets)
    POST /v1/payment_intents?confirm=bool   —                      create (and confirm) a PaymentIntentCreate
    POST /v1/payment_intents/{id}/confirm   admin                  requires_confirmation → …
    POST /v1/payment_intents/{id}/settle    admin                  processing → succeeded
    POST /v1/payment_intents/{id}/fail      admin                  processing | requires_confirmation → failed
    POST /v1/payment_intents/{id}/refund    account secret | admin succeeded → refunded
    GET  /v1/payment_intents/{id}           account secret | payer read one intent
    GET  /v1/payment_intents?destination=…  account secret | admin list an account's intents
    GET  /healthz

* **Account secret**: ``Authorization: Bearer <secret_key>`` of the intent's destination account. The
  secret is issued when the admin creates the account (R1-01). Account ids are public (they appear in
  manifests and quotes) and are never credentials; ``X-Psp-Account`` is not accepted.
* **Admin**: ``X-Psp-Admin: <admin_key>``. A wrong or missing key on an admin control is 401.
* **Payer**: ``X-Psp-Payer: <payer_id>`` reads only intents whose payer is exactly that id.

A read or refund the caller is not entitled to is **404**, indistinguishable from an unknown id; an
unauthorized listing is 401. Idempotency keys are scoped per payer. Errors are
``{"error": {code, message, details}}``.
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
PAYER_HEADER = "X-Psp-Payer"
REPLAY_HEADER = "Idempotent-Replayed"
ADMIN_HEADER = "X-Psp-Admin"
DEFAULT_ADMIN_KEY = "psp-admin-dev"
"""Dev default; real dev stacks pass their own ``admin_key``."""
DEFAULT_FAILURE_REASON = "payment_failed"


class AccountCreate(Params):
    """Body of ``POST /v1/accounts``."""

    account_id: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9_\-]+$")
    display_name: str | None = Field(default=None, min_length=1, max_length=120)


class FailRequest(Params):
    """Optional body of ``POST /v1/payment_intents/{id}/fail``."""

    failure_reason: str = Field(default=DEFAULT_FAILURE_REASON, min_length=1, max_length=64,
                                pattern=r"^[a-z0-9_]+$")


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


def bearer_token(request: Request) -> str | None:
    """The token from ``Authorization: Bearer <token>``, if any."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None


def create_psp_app(db_path: str = ":memory:", *, clock: Clock | None = None,
                   admin_key: str = DEFAULT_ADMIN_KEY) -> FastAPI:
    """Build the simulator. State lives in SQLite at ``db_path`` (``":memory:"`` for tests).

    ``admin_key`` (sent as ``X-Psp-Admin``) guards account management and the simulator controls.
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

    def is_destination(request: Request, destination: str) -> bool:
        return store.authenticates(destination, bearer_token(request))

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

    # ------------------------------------------------------------------ accounts (admin)

    @app.post("/v1/accounts")
    async def upsert_account(body: AccountCreate, request: Request) -> dict[str, str]:
        require_admin(request)
        return store.upsert_account(body.account_id, body.display_name)

    @app.get("/v1/accounts")
    async def list_accounts(request: Request) -> dict[str, Any]:
        require_admin(request)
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
        account = destination or store.account_for_secret(bearer_token(request))
        if account is None or not (is_destination(request, account) or is_admin(request)):
            raise AshreError(ErrorCode.UNAUTHORIZED,
                             "listing requires the destination account's secret key (Authorization: Bearer)",
                             {"destination": destination})
        return {"data": [i.model_dump(mode="json") for i in store.list_intents(account, status=status, limit=limit)]}

    @app.get("/v1/payment_intents/{intent_id}")
    async def retrieve_intent(intent_id: str, request: Request) -> dict[str, Any]:
        intent = store.get_intent(intent_id)
        payer = request.headers.get(PAYER_HEADER)
        visible = intent is not None and (
            is_destination(request, intent.destination) or (payer is not None and payer == intent.payer_id)
        )
        if not visible:
            raise not_found(intent_id)
        return intent.model_dump(mode="json")

    @app.post("/v1/payment_intents/{intent_id}/confirm")
    async def confirm_intent(intent_id: str, request: Request) -> dict[str, Any]:
        require_admin(request)
        return store.confirm(intent_id).model_dump(mode="json")

    @app.post("/v1/payment_intents/{intent_id}/settle")
    async def settle_intent(intent_id: str, request: Request) -> dict[str, Any]:
        require_admin(request)
        return store.settle(intent_id).model_dump(mode="json")

    @app.post("/v1/payment_intents/{intent_id}/fail")
    async def fail_intent(intent_id: str, request: Request, body: FailRequest | None = None) -> dict[str, Any]:
        require_admin(request)
        reason = body.failure_reason if body is not None else DEFAULT_FAILURE_REASON
        return store.fail(intent_id, reason).model_dump(mode="json")

    @app.post("/v1/payment_intents/{intent_id}/refund")
    async def refund_intent(intent_id: str, request: Request) -> dict[str, Any]:
        if is_admin(request):
            return store.refund(intent_id).model_dump(mode="json")
        intent = store.get_intent(intent_id)
        if intent is None or not is_destination(request, intent.destination):
            raise not_found(intent_id)  # no credential: indistinguishable from an unknown id
        return store.refund(intent_id, account_id=intent.destination).model_dump(mode="json")

    return app
