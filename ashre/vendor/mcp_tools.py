"""The ten ASHRE commerce tools on an ``ashre.mcp.McpServer`` (PLAN §4.4–§4.5).

Gated tools require ``Authorization: Bearer <access_token>`` from ``redeem_access``; without a
known, unexpired token the server answers HTTP 402 with a ``PaymentChallenge``. ``catalog_info``,
``redeem_access`` and ``order_status`` (authorized by its ``order_token``) are free.
"""

from __future__ import annotations

from dataclasses import replace

from fastapi import Request

from ..mcp.server import CallContext, McpServer
from ..protocol import models as m
from ..protocol.errors import PaymentRequiredError
from ..protocol.tools import (
    CATALOG_CHANGES,
    CATALOG_INFO,
    CHECKOUT,
    CREATE_QUOTE,
    GET_PRODUCT,
    LIST_PRODUCTS,
    ORDER_STATUS,
    REDEEM_ACCESS,
    RESERVE,
    SEARCH_PRODUCTS,
    TOOLS,
    ToolSpec,
    is_gated,
    tools_for_profile,
)
from ..protocol.version import PROTOCOL_VERSION
from .service import AccessContext, VendorService


def bearer_token(request: Request) -> str | None:
    """The token from ``Authorization: Bearer <token>``, if present."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    token = token.strip()
    return token if scheme.lower() == "bearer" and token else None


def build_mcp_server(service: VendorService) -> McpServer:
    """An ``McpServer`` exposing every tool in ``ashre.protocol.tools.TOOLS`` for ``service``."""
    cfg = service.config

    async def authorizer(request: Request, spec: ToolSpec) -> AccessContext:
        token = bearer_token(request)
        if token is None:
            raise PaymentRequiredError(service.payment_challenge())
        access = service.check_access(token)
        if access is None:
            raise PaymentRequiredError(service.payment_challenge("Access token is unknown or expired"))
        return access

    if cfg.is_catalog:
        instructions = (
            f"ASHRE catalog for {cfg.name} (catalog profile). Every tool is free. Prices are indicative: the "
            f"shopper buys on the merchant's own webshop, at the product's url. Call catalog_info first."
        )
    else:
        instructions = (
            f"ASHRE vendor agent for {cfg.name}. Call catalog_info first (free). Gated tools answer HTTP 402 "
            f"with a payment challenge: pay the access fee, call redeem_access, then send the token as "
            f"'Authorization: Bearer <token>'. Quotes are signed and price-locked until expires_at."
        )
    server = McpServer(
        name=cfg.vendor_id,
        version=PROTOCOL_VERSION,
        instructions=instructions,
        authorizer=authorizer,
        experimental={"ashre": {"version": PROTOCOL_VERSION, "vendor_id": cfg.vendor_id}},
    )

    def caller(ctx: CallContext) -> AccessContext:
        return ctx.access

    async def catalog_info(params: m.CatalogInfoParams, ctx: CallContext) -> m.CatalogInfo:
        return service.catalog_info()

    async def redeem_access(params: m.RedeemAccessParams, ctx: CallContext) -> m.AccessGrant:
        return await service.redeem_access(params.payment_reference)

    async def search_products(params: m.SearchParams, ctx: CallContext) -> m.SearchResult:
        return service.catalog.search(params)

    async def get_product(params: m.GetProductParams, ctx: CallContext) -> m.Product:
        return service.catalog.get_product(params.sku)

    async def list_products(params: m.ListProductsParams, ctx: CallContext) -> m.ProductPage:
        return service.catalog.list_products(params)

    async def catalog_changes(params: m.CatalogChangesParams, ctx: CallContext) -> m.ChangeFeed:
        return service.catalog.changes(params.since_version, params.limit)

    async def create_quote(params: m.CreateQuoteParams, ctx: CallContext) -> dict:
        return service.create_quote(params, caller(ctx))

    async def reserve(params: m.ReserveParams, ctx: CallContext) -> m.Reservation:
        return service.reserve(params.quote_id, caller(ctx))

    async def checkout(params: m.CheckoutParams, ctx: CallContext) -> dict:
        return await service.checkout(params, caller(ctx))

    async def order_status(params: m.OrderStatusParams, ctx: CallContext) -> dict:
        return await service.order_status(params.order_id, params.order_token)

    handlers = {
        CATALOG_INFO: catalog_info,
        REDEEM_ACCESS: redeem_access,
        SEARCH_PRODUCTS: search_products,
        GET_PRODUCT: get_product,
        LIST_PRODUCTS: list_products,
        CATALOG_CHANGES: catalog_changes,
        CREATE_QUOTE: create_quote,
        RESERVE: reserve,
        CHECKOUT: checkout,
        ORDER_STATUS: order_status,
    }
    for name in tools_for_profile(cfg.profile):
        spec = TOOLS[name]
        if spec.gated and not is_gated(name, cfg.profile):
            spec = replace(spec, gated=False)  # catalog profile: the catalog tools are free (ASHRE-CAT-002)
        server.add_tool(spec, handlers[name])
    return server
