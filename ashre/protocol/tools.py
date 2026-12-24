"""The ASHRE commerce tool set exposed by every vendor agent over MCP."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import models as m

CATALOG_INFO = "catalog_info"
REDEEM_ACCESS = "redeem_access"
SEARCH_PRODUCTS = "search_products"
GET_PRODUCT = "get_product"
LIST_PRODUCTS = "list_products"
CATALOG_CHANGES = "catalog_changes"
CREATE_QUOTE = "create_quote"
RESERVE = "reserve"
CHECKOUT = "checkout"
ORDER_STATUS = "order_status"


@dataclass(frozen=True)
class ToolSpec:
    """Name, schemas and gating for one tool. ``gated`` tools require a paid access token."""

    name: str
    title: str
    description: str
    params: type[m.Params]
    result: type[m.Model]
    gated: bool
    read_only: bool

    def input_schema(self) -> dict[str, Any]:
        return self.params.model_json_schema()

    def output_schema(self) -> dict[str, Any]:
        return self.result.model_json_schema()


_SPECS = [
    ToolSpec(CATALOG_INFO, "Catalog info",
             "Free. Vendor identity, catalog version/digest/size, categories with counts, access price, "
             "payment terms and policies. Call first.",
             m.CatalogInfoParams, m.CatalogInfo, gated=False, read_only=True),
    ToolSpec(REDEEM_ACCESS, "Redeem paid access",
             "Free. Exchange the reference of a succeeded access payment (from the HTTP 402 challenge) "
             "for a Bearer access token. Each payment reference is redeemable once.",
             m.RedeemAccessParams, m.AccessGrant, gated=False, read_only=False),
    ToolSpec(SEARCH_PRODUCTS, "Search products",
             "Ranked full-text search with filters (category, price range, stock, destination country). "
             "Deprecated products are hidden unless include_deprecated; discontinued never appear.",
             m.SearchParams, m.SearchResult, gated=True, read_only=True),
    ToolSpec(GET_PRODUCT, "Get product",
             "Full product by SKU, including lifecycle status and replaced_by. Resolves every SKU the "
             "vendor ever published, including discontinued ones.",
             m.GetProductParams, m.Product, gated=True, read_only=True),
    ToolSpec(LIST_PRODUCTS, "List products",
             "Cursor-paged listing of the whole catalog in SKU order, for building and re-syncing mirrors.",
             m.ListProductsParams, m.ProductPage, gated=True, read_only=True),
    ToolSpec(CATALOG_CHANGES, "Catalog changes",
             "Change feed since a catalog version. If since_version is older than retained history, "
             "returns resync_required=true; re-sync with list_products.",
             m.CatalogChangesParams, m.ChangeFeed, gated=True, read_only=True),
    ToolSpec(CREATE_QUOTE, "Create quote",
             "Signed, price-locked quote for items shipped to a country. Prices hold until expires_at. "
             "Lines that cannot be sold fail with quote_rejected and per-line reasons and successor hints.",
             m.CreateQuoteParams, m.Quote, gated=True, read_only=False),
    ToolSpec(RESERVE, "Reserve stock",
             "Hold stock for a quote until the reservation expires.",
             m.ReserveParams, m.Reservation, gated=True, read_only=False),
    ToolSpec(CHECKOUT, "Checkout",
             "Place the order for a quote, paid by a succeeded order payment to the quote's pay_to account. "
             "Idempotent per idempotency_key. Returns the order with a signed receipt.",
             m.CheckoutParams, m.Order, gated=True, read_only=False),
    ToolSpec(ORDER_STATUS, "Order status",
             "Free. Current state of an order, authorized by the order_token that checkout returned.",
             m.OrderStatusParams, m.Order, gated=False, read_only=True),
]

TOOLS: dict[str, ToolSpec] = {s.name: s for s in _SPECS}
TOOL_NAMES: tuple[str, ...] = tuple(TOOLS)
GATED_TOOLS: frozenset[str] = frozenset(s.name for s in _SPECS if s.gated)

CATALOG_PROFILE_TOOLS: tuple[str, ...] = (CATALOG_INFO, SEARCH_PRODUCTS, GET_PRODUCT, LIST_PRODUCTS, CATALOG_CHANGES)
"""The five tools a catalog-profile vendor serves, all free (v0.3 draft, ASHRE-CAT-001/002)."""


def tools_for_profile(profile: str) -> tuple[str, ...]:
    """Tool names a vendor of ``profile`` serves, in ``TOOLS`` order."""
    return CATALOG_PROFILE_TOOLS if profile == "catalog" else TOOL_NAMES


def is_gated(name: str, profile: str) -> bool:
    """Whether ``name`` needs a paid access token for a vendor of ``profile``."""
    return profile != "catalog" and TOOLS[name].gated
