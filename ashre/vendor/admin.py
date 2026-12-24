"""Merchant back-office REST API (PLAN §4.11), guarded by the ``X-Admin-Key`` header.

Request and response shapes follow console-ux §12.7 (the console proxies these endpoints):
paged ``{"total", "page", "page_size", "items"}`` listings in SKU order, lifecycle bodies with
``note`` (``reason`` is accepted as an alias), ``{"stock": n}`` stock edits (``set``/``delta``
also accepted), ``{"order", "callback"}`` from order status changes, the ``stats`` dashboard and
``POST /admin/scenarios/{name}`` with ``dry_run``.

Errors use the REST shape ``{"error": {"code", "message", "details"}}`` with the HTTP status of
the ``AshreError`` code (see ``ashre.vendor.app.install_error_handlers``): ``400 invalid_request``,
``404 not_found``, ``409 conflict`` for lifecycle violations (``replaced_by`` cycle, reactivating
a tombstone).
"""

from __future__ import annotations

import hmac
from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field, ValidationError, field_validator, model_validator

from ..protocol.errors import AshreError, ErrorCode
from ..protocol.models import (
    AttributeValue,
    Country,
    Currency,
    HttpUrl,
    Money,
    OrderStatus,
    Params,
    ProductInput,
    ProductStatus,
    Sku,
    Slug,
    Timestamp,
)
from ..seed.models import RefreshPlan
from .catalog import validation_details
from .scenarios import run_scenario
from .service import VendorService


class ProductPatch(Params):
    """Partial product edit. Content fields are versioned; ``stock`` is inventory only."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    category: Slug | None = None
    tags: list[str] | None = Field(default=None, max_length=30)
    brand: str | None = Field(default=None, max_length=80)
    price: Money | None = None
    currency: Currency | None = None
    attributes: dict[str, AttributeValue] | None = None
    ships_to: list[Country] | None = None
    family: str | None = Field(default=None, max_length=80)
    url: HttpUrl | None = Field(default=None, max_length=2048)
    stock: int | None = Field(default=None, ge=0)
    force: bool = False
    """With ``stock``: allow going below the units held by reservations (releases the newest holds)."""

    @field_validator("tags")
    @classmethod
    def _tags_lower(cls, v: list[str] | None) -> list[str] | None:
        return None if v is None else [t.strip().lower() for t in v if t.strip()]

    def changes(self) -> dict[str, Any]:
        """Explicitly set fields. ``null`` clears nullable fields (brand, family, ships_to)."""
        out = self.model_dump(mode="json", exclude_unset=True, exclude={"force"})
        for required in ("name", "category", "price", "currency", "description", "tags", "attributes", "stock"):
            if required in out and out[required] is None:
                raise AshreError(ErrorCode.INVALID_REQUEST, f"{required} cannot be null", {"field": required})
        return out


class _NoteBody(Params):
    """``note`` is shown to buyers as the lifecycle note; ``reason`` is accepted as an alias."""

    note: str | None = Field(default=None, max_length=500)
    reason: str | None = Field(default=None, max_length=500)

    @property
    def text(self) -> str | None:
        return self.note if self.note is not None else self.reason


class DeprecateBody(_NoteBody):
    replaced_by: Sku | None = None
    sunset_at: Timestamp | None = None


class DiscontinueBody(_NoteBody):
    replaced_by: Sku | None = None


class ReactivateBody(_NoteBody):
    pass


class StockBody(Params):
    """``{"stock": n}`` or ``{"set": n}`` (absolute) or ``{"delta": n}`` (relative); exactly one."""

    stock: int | None = Field(default=None, ge=0)
    set_to: int | None = Field(default=None, alias="set", ge=0)
    delta: int | None = None
    force: bool = False
    """Allow stock below the units held by active reservations; releases the newest holds (R1-17)."""

    @model_validator(mode="after")
    def _exactly_one(self) -> "StockBody":
        if sum(v is not None for v in (self.stock, self.set_to, self.delta)) != 1:
            raise ValueError("give exactly one of 'stock', 'set' or 'delta'")
        return self

    @property
    def absolute(self) -> int | None:
        return self.stock if self.stock is not None else self.set_to


class ScenarioBody(Params):
    """``{"dry_run": true}`` reports the plan without changing anything."""

    dry_run: bool = False


class PoliciesPatch(Params):
    """Runtime policy changes (e.g. a shorter ``feed_retention_events``)."""

    quote_ttl_seconds: int | None = None
    reservation_ttl_seconds: int | None = None
    deprecation_notice_days: int | None = None
    feed_retention_events: int | None = None
    max_quote_lines: int | None = None
    max_quantity_per_line: int | None = None
    returns: str | None = None


class OrderStatusBody(Params):
    status: OrderStatus
    note: str | None = Field(default=None, max_length=500)
    tracking_number: str | None = Field(default=None, max_length=100)


def admin_router(service: VendorService) -> APIRouter:
    """The ``/admin`` router for ``service``."""
    expected = service.config.admin_key.encode("utf-8")

    async def require_admin(request: Request) -> None:
        given = request.headers.get("x-admin-key", "").encode("utf-8")
        if not hmac.compare_digest(given, expected):
            raise AshreError(ErrorCode.UNAUTHORIZED, "missing or invalid X-Admin-Key")

    r = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)], tags=["admin"])
    cat = service.catalog

    # ----------------------------------------------------------------- products

    @r.get("/products")
    async def list_products(
        q: str | None = Query(default=None, max_length=200),
        status: ProductStatus | None = None,
        category: str | None = Query(default=None, max_length=64),
        page: int = Query(default=1, ge=1, le=100000),
        page_size: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        return cat.admin_list(q, status.value if status else None, category, page, page_size)

    @r.post("/products", status_code=201)
    async def create_product(body: ProductInput) -> dict[str, Any]:
        return cat.create_product(body).model_dump(mode="json")

    @r.get("/products/{sku}")
    async def get_product(sku: str) -> dict[str, Any]:
        return cat.get_product(sku.upper()).model_dump(mode="json")

    @r.patch("/products/{sku}")
    async def patch_product(sku: str, body: ProductPatch) -> dict[str, Any]:
        return cat.update_product(sku.upper(), body.changes(), force=body.force).model_dump(mode="json")

    @r.post("/products/{sku}/deprecate")
    async def deprecate(sku: str, body: DeprecateBody | None = Body(default=None)) -> dict[str, Any]:
        body = body or DeprecateBody()
        return cat.deprecate(sku.upper(), replaced_by=body.replaced_by, sunset_at=body.sunset_at,
                             reason=body.text).model_dump(mode="json")

    @r.post("/products/{sku}/discontinue")
    async def discontinue(sku: str, body: DiscontinueBody | None = Body(default=None)) -> dict[str, Any]:
        body = body or DiscontinueBody()
        return cat.discontinue(sku.upper(), replaced_by=body.replaced_by, reason=body.text).model_dump(mode="json")

    @r.post("/products/{sku}/reactivate")
    async def reactivate(sku: str, body: ReactivateBody | None = Body(default=None)) -> dict[str, Any]:
        body = body or ReactivateBody()
        return cat.reactivate(sku.upper(), reason=body.text).model_dump(mode="json")

    @r.post("/products/{sku}/stock")
    async def stock(sku: str, body: StockBody) -> dict[str, Any]:
        return cat.set_stock(sku.upper(), set_to=body.absolute, delta=body.delta,
                             force=body.force).model_dump(mode="json")

    @r.post("/import")
    async def import_products(request: Request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except ValueError:
            raise AshreError(ErrorCode.INVALID_REQUEST, "body must be JSON") from None
        items = payload.get("products") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            raise AshreError(ErrorCode.INVALID_REQUEST, "body must be a list of products or {\"products\": [...]}")
        return cat.import_products(items)

    # ----------------------------------------------------------------- catalog feed & plans

    @r.get("/changes")
    async def changes(since: int = Query(default=0, ge=0), limit: int = Query(default=500, ge=1, le=500)) -> dict[str, Any]:
        return cat.changes(since, limit).model_dump(mode="json")

    @r.post("/plans")
    async def apply_plan(request: Request) -> dict[str, Any]:
        try:
            plan = RefreshPlan.model_validate(await request.json())
        except ValueError as exc:
            details = {"errors": validation_details(exc)} if isinstance(exc, ValidationError) else {}
            raise AshreError(ErrorCode.INVALID_REQUEST, "invalid refresh plan", details) from None
        return cat.apply_plan(plan)

    @r.post("/scenarios/{name}")
    async def scenario(name: str, body: ScenarioBody | None = Body(default=None)) -> dict[str, Any]:
        return run_scenario(cat, name, dry_run=(body or ScenarioBody()).dry_run)

    @r.get("/policies")
    async def get_policies() -> dict[str, Any]:
        return service.config.policies.model_dump(mode="json")

    @r.patch("/policies")
    async def patch_policies(body: PoliciesPatch) -> dict[str, Any]:
        return service.update_policies(**body.model_dump(exclude_unset=True)).model_dump(mode="json")

    @r.post("/maintenance/refunds")
    async def refunds_sweep() -> dict[str, Any]:
        return await service.maintenance()

    @r.get("/refunds")
    async def refunds(status: str | None = Query(default=None, max_length=20)) -> dict[str, Any]:
        items = service.store.refunds_list(status)
        return {"total": len(items), "items": items}

    @r.post("/maintenance/sunset")
    async def sunset() -> dict[str, Any]:
        return cat.run_sunset()

    # ----------------------------------------------------------------- orders & stats

    @r.get("/orders")
    async def orders(
        status: OrderStatus | None = None,
        page: int = Query(default=1, ge=1, le=100000),
        page_size: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        return service.admin_orders(status.value if status else None, page, page_size)

    @r.get("/orders/{order_id}")
    async def order(order_id: str) -> dict[str, Any]:
        return service.admin_order(order_id)

    @r.post("/orders/{order_id}/status")
    async def order_status(order_id: str, body: OrderStatusBody) -> dict[str, Any]:
        return await service.set_order_status(order_id, body.status, note=body.note,
                                              tracking_number=body.tracking_number)

    @r.get("/stats")
    async def stats() -> dict[str, Any]:
        return service.stats()

    return r


def error_response(exc: AshreError) -> JSONResponse:
    """REST error body for an ``AshreError``."""
    return JSONResponse({"error": exc.to_dict()}, status_code=exc.http_status)
