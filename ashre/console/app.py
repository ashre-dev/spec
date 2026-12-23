"""The ASHRE console app: the static single-page GUI at ``/`` and the console API at ``/api/*``.

    app = create_console_app(ConsoleConfig(registry_url=..., psp_url=..., merchants={...}),
                             clock=clock, http_client=http, buyer_agent=agent)

Every route implements console-ux §12 (``planning/design/console-ux.md``). Errors use the ASHRE
envelope ``{"error": {code, message, details}}``. The secrets rule (§12.1) is enforced on every
response: admin keys, access tokens and order tokens never reach the browser.

Everything is created eagerly in the factory (lifespan events do not run under
``httpx.ASGITransport``); nothing happens at import time. ``create_app_from_env`` is the
``uvicorn --factory`` entry point used by the dev stack.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from contextlib import asynccontextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, AsyncIterator

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..buyer.events import AgentEvent
from ..buyer.orders import OrderBook
from ..buyer.trust import TrustStore
from ..protocol.clock import Clock, SystemClock
from ..protocol.version import PROTOCOL_VERSION
from .agent_host import AgentHost
from .config import ConsoleConfig
from .errors import HostError
from .merchants import MerchantProxy
from .redaction import payer_hint, scrub, scrub_text
from .registry_view import RegistryView
from .views import TERMINAL_STATES, TERMINAL_TYPES, console_order, session_view

STATIC_DIR = Path(__file__).parent / "static"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
}

CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")

BUDGET_RE = re.compile(r"^\d{1,3}(\.\d{1,2})?$")
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")
ACTIVE_ORDER_STATUSES = ("pending_payment", "confirmed", "packed", "shipped")


def _invalid(fields: dict[str, str], message: str | None = None) -> HostError:
    first = next(iter(fields.items()))
    return HostError("invalid_request", message or f"{first[0]} {first[1]}", {"fields": fields})


def create_console_app(
    config: ConsoleConfig,
    *,
    clock: Clock | None = None,
    http_client: httpx.AsyncClient | None = None,
    buyer_agent: Any | None = None,
) -> FastAPI:
    """Build the console. ``buyer_agent`` defaults to a real ``BuyerAgent`` sharing the console's
    order book (if ``ashre.buyer.agent`` is installed); ``http_client`` is used for every outbound call."""
    clock = clock or SystemClock()
    owns_http = http_client is None
    http = http_client or httpx.AsyncClient(timeout=30.0, follow_redirects=False)
    if config.db_path not in (":memory:", ""):
        os.makedirs(os.path.dirname(config.db_path) or ".", exist_ok=True)
    if config.mirror_db_path and config.mirror_db_path != ":memory:":
        os.makedirs(os.path.dirname(config.mirror_db_path) or ".", exist_ok=True)
    order_book = OrderBook(config.db_path, clock=clock)
    trust = TrustStore(config.registry_url, http, clock=clock)
    host = AgentHost.build(config, http=http, clock=clock, order_book=order_book, trust=trust, buyer_agent=buyer_agent)
    registry = RegistryView(config, http, clock)
    merchants = MerchantProxy(config, http)
    secrets = config.secret_values()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await host.aclose()
        order_book.close()  # runs under a real server; in-process tests close app.state.order_book themselves
        if owns_http:
            await http.aclose()

    app = FastAPI(title="ASHRE console", version=config.console_version, docs_url=None, redoc_url=None,
                  openapi_url=None, lifespan=lifespan)
    app.state.config = config
    app.state.host = host
    app.state.order_book = order_book
    app.state.trust = trust
    app.state.http = http
    app.state.clock = clock

    # ------------------------------------------------------------------ responses and errors

    def respond(data: Any, status: int = 200, *, mask_references: bool = False,
                headers: dict[str, str] | None = None) -> JSONResponse:
        return JSONResponse(scrub(data, mask_references=mask_references, secrets=secrets), status_code=status,
                            headers=headers)

    def error_response(err: HostError) -> JSONResponse:
        body = err.body()
        body["error"]["message"] = scrub_text(body["error"]["message"], secrets)
        return respond(body, err.status)

    @app.exception_handler(HostError)
    async def _host_error(request: Request, exc: HostError) -> JSONResponse:
        return error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        fields = {".".join(str(p) for p in e.get("loc", ())[1:]) or "body": str(e.get("msg", "invalid"))
                  for e in exc.errors()}
        return error_response(HostError("invalid_request", "request validation failed", {"fields": fields}))

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "invalid_request", 401: "unauthorized"}.get(exc.status_code, "internal_error")
        return error_response(HostError(code, str(exc.detail), status=exc.status_code))

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        return error_response(HostError("internal_error", f"unexpected console error: {type(exc).__name__}",
                                        status=500))

    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if not request.url.path.startswith("/api/"):
            response.headers.setdefault("Content-Security-Policy", CSP)
            response.headers.setdefault("X-Frame-Options", "DENY")
        return response

    async def json_body(request: Request, *, required: bool = True) -> dict[str, Any]:
        raw = await request.body()
        if not raw.strip():
            if required:
                raise HostError("invalid_request", "request body must be a JSON object")
            return {}
        try:
            body = json.loads(raw)
        except ValueError as exc:
            raise HostError("invalid_request", "request body is not valid JSON") from exc
        if not isinstance(body, dict):
            raise HostError("invalid_request", "request body must be a JSON object")
        return body

    def check_budget(value: Any, field: str = "query_budget") -> str:
        text = str(value).strip() if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""
        lo, hi = config.budget_min, config.budget_max
        if not BUDGET_RE.fullmatch(text):
            raise _invalid({field: "must be a decimal amount like 0.50"})
        try:
            amount = Decimal(text)
        except InvalidOperation as exc:
            raise _invalid({field: "must be a decimal amount like 0.50"}) from exc
        if not Decimal(lo) <= amount <= Decimal(hi):
            raise _invalid({field: f"must be between {lo} and {hi}"},
                           f"{field} must be between {lo} and {hi}")
        return f"{amount.quantize(Decimal('0.01'))}"

    async def session_json(session: Any, *, floor: str | None = None) -> dict[str, Any]:
        view = session_view(session)
        if floor and view["state"] not in TERMINAL_STATES:
            if floor == "cancelled" or view["state"] in ("discovering", "connecting", "paying_access", "searching",
                                                         "quoting", "awaiting_approval"):
                view["state"] = floor
        return view

    # ------------------------------------------------------------------ config & health

    @app.get("/api/healthz")
    async def healthz() -> JSONResponse:
        return respond({"status": "ok", "service": "ashre-console", "version": config.console_version,
                        "agent": host.available})

    @app.get("/api/config")
    async def get_config() -> JSONResponse:
        countries = await registry.countries()
        return respond({
            "console_version": config.console_version,
            "protocol_version": PROTOCOL_VERSION,
            "registry_url": config.registry_url,
            "psp_url": config.psp_url,
            "currency": config.currency,
            "defaults": {"ships_to": config.default_ships_to, "query_budget": config.default_query_budget},
            "budget_limits": {"min": config.budget_min, "max": config.budget_max},
            "countries": countries,
            "payer_hint": payer_hint(config.payer_id),
            "llm_enabled": config.llm_enabled,
            "merchants_enabled": bool(config.merchants),
            "agent_available": host.available,
        })

    # ------------------------------------------------------------------ sessions

    @app.post("/api/sessions")
    async def start_session(request: Request) -> JSONResponse:
        body = await json_body(request)
        fields: dict[str, str] = {}
        intent = body.get("intent")
        text = intent.strip() if isinstance(intent, str) else ""
        if not text:
            fields["intent"] = "is required"
        elif len(text) < 3:
            fields["intent"] = "must be at least 3 characters"
        elif len(text) > 300:
            fields["intent"] = "must be at most 300 characters"
        ships_to = body.get("ships_to", config.default_ships_to)
        ships_to = ships_to.strip().upper() if isinstance(ships_to, str) else ""
        if not COUNTRY_RE.fullmatch(ships_to):
            fields["ships_to"] = "must be an ISO 3166-1 alpha-2 country code"
        else:
            served = {c["code"] for c in await registry.countries()}
            if ships_to not in served:
                fields["ships_to"] = "is not served by any verified vendor"
        try:
            budget = check_budget(body.get("query_budget", config.default_query_budget))
        except HostError as err:
            fields.update(err.details["fields"])
            budget = ""
        if fields:
            raise _invalid(fields)
        session = await host.start(text=text, ships_to=ships_to, query_budget=budget)
        view = await session_json(session)
        return respond(view, 201, mask_references=True, headers={"Location": f"/api/sessions/{view['session_id']}"})

    @app.get("/api/sessions")
    async def list_sessions() -> JSONResponse:
        views = [session_view(s) for s in host.sessions()]
        views.sort(key=lambda v: str(v.get("created_at") or ""), reverse=True)
        return respond({"sessions": views, "count": len(views)}, mask_references=True)

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str) -> JSONResponse:
        return respond(await session_json(host.require(session_id)), mask_references=True)

    def session_secrets(session: Any) -> set[str]:
        """Admin keys plus the order tokens of this session's orders (never shown, even inside text)."""
        extra = set(secrets)
        for ev in session.bus.history:
            order_id = (ev.data or {}).get("order_id") if str(getattr(ev.type, "value", ev.type)) == "order.placed" else None
            if isinstance(order_id, str):
                token = order_book.order_token(order_id)
                if token:
                    extra.add(token)
        return extra

    def sse_frame(event: AgentEvent | dict[str, Any], extra_secrets: set[str] | None = None) -> str:
        data = event.model_dump(mode="json") if isinstance(event, AgentEvent) else dict(event)
        data = scrub(data, mask_references=True, secrets=extra_secrets if extra_secrets is not None else secrets)
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        return f"id: {data['seq']}\nevent: {data['type']}\ndata: {payload}\n\n"

    async def event_stream(session: Any, since: int) -> AsyncIterator[str]:
        """History with ``seq > since``, then live events, ending after a terminal event."""
        bus = session.bus
        iterator = bus.subscribe(since=since).__aiter__()
        pending: asyncio.Future[Any] | None = None
        last_seq = since
        ended = False
        try:
            while True:
                if pending is None:
                    pending = asyncio.ensure_future(iterator.__anext__())
                done, _ = await asyncio.wait({pending}, timeout=config.sse_heartbeat_seconds)
                if not done:
                    yield ": keep-alive\n\n"
                    continue
                task, pending = pending, None
                try:
                    event = task.result()
                except StopAsyncIteration:
                    break
                last_seq = max(last_seq, int(event.seq))
                yield sse_frame(event, session_secrets(session))
                if str(getattr(event.type, "value", event.type)) in TERMINAL_TYPES:
                    ended = True
                    break
            if not ended:
                # The bus closed without a terminal event (an agent that ends cancelled sessions with
                # ``bus.close()``): tell the GUI how the session ended so it can stop listening.
                state = AgentHost.state_of(session)
                kind = {"completed": "session.completed", "failed": "session.failed"}.get(state, "session.cancelled")
                view = session_view(session)
                yield sse_frame({
                    "seq": max(last_seq, bus.last_seq) + 1, "ts": view.get("updated_at"), "session_id": view["session_id"],
                    "type": kind, "actor": "buyer-agent",
                    "summary": "The session ended." if kind != "session.cancelled" else "Session cancelled. Nothing was bought.",
                    "data": {"reason": "cancelled", "access_spent": view["spent"]["access"], "synthetic": True},
                    "wire": None,
                })
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            try:
                await iterator.aclose()
            except RuntimeError:
                pass

    @app.get("/api/sessions/{session_id}/events")
    async def session_events(session_id: str, request: Request, since: int | None = None) -> StreamingResponse:
        session = host.require(session_id)
        header = request.headers.get("last-event-id", "").strip()
        start = since if since is not None else 0
        if header.isdigit():
            start = max(start, int(header))
        return StreamingResponse(
            event_stream(session, max(0, start)), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
        )

    @app.post("/api/sessions/{session_id}/decision")
    async def decide(session_id: str, request: Request) -> JSONResponse:
        body = await json_body(request)
        approve = body.get("approve")
        if not isinstance(approve, bool):
            raise _invalid({"approve": "must be true or false"})
        offer_id = body.get("offer_id")
        if offer_id is not None and not isinstance(offer_id, str):
            raise _invalid({"offer_id": "must be a string or null"})
        session = await host.decide(session_id, approve=approve, offer_id=offer_id)
        view = await session_json(session, floor="purchasing" if approve else "cancelled")
        return respond(view, mask_references=True)

    @app.post("/api/sessions/{session_id}/resume-checkout")
    async def resume_checkout(session_id: str) -> JSONResponse:
        """Finish a session whose order payment succeeded but whose checkout did not complete (R2-03)."""
        session = await host.resume_checkout(session_id)
        return respond(await session_json(session), mask_references=True)

    @app.post("/api/sessions/{session_id}/reorder-choices")
    async def reorder_choices(session_id: str, request: Request) -> JSONResponse:
        body = await json_body(request)
        choices = body.get("choices")
        if not isinstance(choices, dict) or not all(
                isinstance(k, str) and (v is None or isinstance(v, str)) for k, v in choices.items()):
            raise _invalid({"choices": "must map SKUs to an alternative SKU or null"})
        session = host.require(session_id)
        view = session_view(session)
        if view["mode"] != "reorder":
            raise HostError("conflict", "this session is not a reorder", {"state": view["state"]}, status=409)
        allowed = {sub["sku"]: {a["sku"] for a in sub["alternatives"]}
                   for sub in view["substitutions"] if sub["kind"] == "alternatives"}
        for sku, choice in choices.items():
            if sku in allowed and choice is not None and choice not in allowed[sku]:
                raise _invalid({f"choices.{sku}": "is not one of the offered alternatives"})
        # The agent has no separate choice step: every alternative is its own signed offer in
        # approval.required, so the shopper "chooses" by approving that offer. Return the plan.
        return respond({"session": view, "substitutions": view["substitutions"], "needs_choice": False},
                       mask_references=True)

    # ------------------------------------------------------------------ orders

    async def order_json(record: Any) -> dict[str, Any]:
        return console_order(record, vendor_name=await registry.vendor_name(record.vendor_id))

    @app.get("/api/orders")
    async def list_orders(status: str | None = None, vendor_id: str | None = None, limit: int = 100) -> JSONResponse:
        limit = max(1, min(int(limit), 500))
        if status == "active":
            records = [r for r in order_book.list(vendor_id=vendor_id or None, limit=limit)
                       if r.status.value in ACTIVE_ORDER_STATUSES]
        else:
            records = order_book.list(vendor_id=vendor_id or None, status=status or None, limit=limit)
        orders = [await order_json(r) for r in records]
        return respond({"orders": orders, "count": len(orders)})

    @app.get("/api/orders/{order_id}")
    async def get_order(order_id: str) -> JSONResponse:
        record = order_book.get(order_id)
        if record is None:
            raise HostError("not_found", f"no order {order_id}", {"order_id": order_id}, status=404)
        return respond(await order_json(record))

    @app.post("/api/orders/{order_id}/refresh")
    async def refresh_order(order_id: str) -> JSONResponse:
        before = order_book.get(order_id)
        if before is None:
            raise HostError("not_found", f"no order {order_id}", {"order_id": order_id}, status=404)
        await host.refresh_order(order_id)
        after = order_book.get(order_id)
        assert after is not None
        out = await order_json(after)
        out["changed"] = after.status != before.status or after.tracking_number != before.tracking_number
        return respond(out)

    @app.post("/api/orders/{order_id}/reorder")
    async def reorder(order_id: str, request: Request) -> JSONResponse:
        body = await json_body(request, required=False)
        budget = check_budget(body.get("query_budget", config.default_query_budget))
        if order_book.get(order_id) is None:
            raise HostError("not_found", f"no order {order_id}", {"order_id": order_id}, status=404)
        session = await host.reorder(order_id, query_budget=budget)
        await host.wait_for(session, frozenset({"awaiting_approval"}), config.reorder_plan_timeout)
        view = await session_json(session)
        # Alternatives are separate signed offers (approve the one you want), so no choice step.
        return respond({"session": view, "substitutions": view["substitutions"], "needs_choice": False}, 201,
                       mask_references=True, headers={"Location": f"/api/sessions/{view['session_id']}"})

    # ------------------------------------------------------------------ registry

    @app.get("/api/registry/vendors")
    async def registry_vendors() -> JSONResponse:
        return respond(await registry.vendors())

    @app.post("/api/registry/vendors/{vendor_id}/verify")
    async def registry_verify(vendor_id: str) -> JSONResponse:
        out = await registry.verify(vendor_id)
        trust.invalidate(vendor_id)
        return respond(out)

    @app.post("/api/registry/vendors/{vendor_id}/refresh")
    async def registry_refresh(vendor_id: str) -> JSONResponse:
        return respond(await registry.refresh(vendor_id))

    # ------------------------------------------------------------------ merchants

    @app.get("/api/merchants")
    async def merchants_list() -> JSONResponse:
        return respond(await merchants.list())

    @app.api_route("/api/merchants/{vendor_id}/{path:path}", methods=["GET", "POST", "PATCH"])
    async def merchant_proxy(vendor_id: str, path: str, request: Request) -> JSONResponse:
        body: Any = None
        if request.method in ("POST", "PATCH"):
            body = await json_body(request, required=False)
        params = [(k, v) for k, v in request.query_params.multi_items()]
        status, data = await merchants.forward(vendor_id, request.method, path, params=params, body=body)
        return respond(data, status)

    # ------------------------------------------------------------------ vendor callbacks

    @app.post("/api/callbacks/orders")
    async def order_callback(request: Request) -> JSONResponse:
        raw = await json_body(request)
        return respond(await host.handle_callback(raw))

    @app.api_route("/api/{path:path}", methods=["GET", "POST", "PATCH", "PUT", "DELETE"])
    async def api_not_found(path: str) -> JSONResponse:
        raise HostError("not_found", f"/api/{path} is not a console route", status=404)

    # ------------------------------------------------------------------ static GUI

    def static_file(rel: str) -> FileResponse:
        target = (STATIC_DIR / rel).resolve()
        if STATIC_DIR.resolve() not in target.parents or not target.is_file():
            raise HostError("not_found", f"/{rel} not found", status=404)
        media = CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        return FileResponse(target, media_type=media, headers={"Cache-Control": "no-cache"})

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return static_file("index.html")

    @app.get("/{path:path}", include_in_schema=False)
    async def static(path: str) -> FileResponse:
        return static_file(path)

    return app


def create_app_from_env() -> FastAPI:
    """App for ``uvicorn --factory ashre.console.app:create_app_from_env`` (see ``ConsoleConfig.from_env``)."""
    return create_console_app(ConsoleConfig.from_env())
