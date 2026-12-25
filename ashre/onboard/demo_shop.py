"""Kuura Knitwear — a small, fictional webshop to onboard (tests and the live demo).

It behaves like a real merchant's storefront: an HTML homepage and product pages, and *one* of the public
catalog interfaces real shops expose, chosen with ``platform``:

* ``shopify`` — ``/products.json`` (paged) and ``/cart.js`` (currency), like a Shopify storefront;
* ``woocommerce`` — ``/wp-json/wc/store/v1/products`` (paged, prices in minor units), like WooCommerce;
* ``feed`` — ``/feeds/google.xml`` and ``/feeds/google.tsv`` (Google Merchant Center format) only.

The homepage carries ``<meta name="ashre-vendor" content="...">`` once the merchant adds it
(``declare(vendor_id)``), which is the shop-ownership proof the registry checks. The catalog is mutable
(``app.state.shop``) so tests can change prices and remove products, as a merchant would.

    uv run uvicorn --factory ashre.onboard.demo_shop:create_app_from_env --port 8400
"""

from __future__ import annotations

import copy
import html
import json
import os
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

SHOP_NAME = "Kuura Knitwear"
CURRENCY = "EUR"


def _p(pid: int, handle: str, title: str, ptype: str, tags: list[str], body: str,
       variants: list[tuple[int, str, str, bool]], option: str | None = None) -> dict[str, Any]:
    return {"id": pid, "handle": handle, "title": title, "product_type": ptype, "tags": tags, "vendor": SHOP_NAME,
            "body_html": f"<p>{body}</p>", "option": option,
            "variants": [{"id": vid, "title": vt, "price": price, "available": avail}
                         for vid, vt, price, avail in variants]}


def default_products() -> list[dict[str, Any]]:
    """Twelve products, eighteen variants (one with an unusable price): hats, scarves, mittens, sweaters, socks, yarn."""
    return [
        _p(7001, "kuura-merino-beanie", "Kuura merino beanie", "Hats", ["merino", "wool", "winter"],
           "Rib-knit beanie in soft Finnish merino. Warm without itch.",
           [(70011, "Frost grey", "34.00", True), (70012, "Lingonberry red", "34.00", True),
            (70013, "Midnight blue", "34.00", False)], option="Colour"),
        _p(7002, "pom-pom-hat", "Pom-pom hat", "Hats", ["wool", "kids"], "Chunky knit with a recycled faux-fur pom-pom.",
           [(70021, "Default Title", "29.00", True)]),
        _p(7003, "lapland-scarf", "Lapland long scarf", "Scarves", ["merino", "wool"],
           "Two metres of lofty merino in a traditional Nordic pattern.",
           [(70031, "Default Title", "59.00", True)]),
        _p(7004, "fell-mittens", "Fell mittens", "Mittens", ["wool", "winter", "windproof"],
           "Double-knit mittens with a windproof lining, made for minus twenty.",
           [(70041, "S/M", "39.00", True), (70042, "L/XL", "39.00", True)], option="Size"),
        _p(7005, "aurora-sweater", "Aurora crew-neck sweater", "Sweaters", ["merino", "sweater"],
           "Yoke sweater with an aurora motif, knitted in Finland.",
           [(70051, "S", "149.00", True), (70052, "M", "149.00", True), (70053, "L", "149.00", False)], option="Size"),
        _p(7006, "sauna-socks", "Sauna wool socks", "Socks", ["wool", "socks"], "Thick terry-loop socks for after the sauna.",
           [(70061, "36-39", "19.00", True), (70062, "40-44", "19.00", True)], option="Size"),
        _p(7007, "hiking-socks", "Hiking merino socks", "Socks", ["merino", "hiking", "socks"],
           "Cushioned merino socks with reinforced heels.", [(70071, "Default Title", "24.00", True)]),
        _p(7008, "yarn-pack-grey", "Merino yarn pack, frost grey", "Yarn", ["yarn", "merino", "diy"],
           "Five 50 g skeins of DK-weight merino.", [(70081, "Default Title", "42.00", True)]),
        _p(7009, "yarn-pack-red", "Merino yarn pack, lingonberry", "Yarn", ["yarn", "merino", "diy"],
           "Five 50 g skeins of DK-weight merino.", [(70091, "Default Title", "42.00", True)]),
        _p(7010, "knitting-kit", "Beanie knitting kit", "Kits", ["diy", "gift"],
           "Yarn, bamboo needles and a pattern for the Kuura beanie.", [(70101, "Default Title", "49.00", True)]),
        _p(7011, "gift-card", "Gift card", "Gift cards", ["gift"], "A Kuura gift card, delivered by email.",
           [(70111, "Default Title", "free", True)]),  # not a price: the importer must skip it, not fail
        _p(7012, "headband", "Ear-warmer headband", "Hats", ["merino", "running"],
           "Thin merino band for running in the cold.", [(70121, "Default Title", "22.00", True)]),
    ]


@dataclass
class ShopState:
    base_url: str
    platform: str
    products: list[dict[str, Any]] = field(default_factory=default_products)
    declared: set[str] = field(default_factory=set)
    agent_ready: bool = False
    mcp_endpoint: str | None = None

    def connect_agents(self, mcp_endpoint: str) -> None:
        """The merchant advertises its agent endpoint (e.g. the hosted one from onboarding) in UCP and ai-catalog."""
        self.mcp_endpoint = mcp_endpoint

    def declare(self, vendor_id: str) -> None:
        """The merchant adds the ASHRE ownership tag to the homepage."""
        self.declared.add(vendor_id)

    def product_url(self, p: dict[str, Any]) -> str:
        return f"{self.base_url}/products/{p['handle']}"


def _shopify_item(p: dict[str, Any]) -> dict[str, Any]:
    opt = p.get("option")
    item = {k: copy.deepcopy(p[k]) for k in ("id", "handle", "title", "product_type", "tags", "vendor", "body_html")}
    item["options"] = [{"name": opt or "Title"}]
    item["variants"] = [{"id": v["id"], "title": v["title"], "price": v["price"], "available": v["available"],
                         "option1": v["title"]} for v in p["variants"]]
    return item


def _woo_items(state: ShopState) -> list[dict[str, Any]]:
    out = []
    for p in state.products:
        for v in p["variants"]:
            name = p["title"] if v["title"] == "Default Title" else f"{p['title']} - {v['title']}"
            try:
                minor = str(int(round(float(v["price"]) * 100)))
            except ValueError:
                minor = v["price"]
            out.append({
                "id": v["id"], "name": name, "slug": p["handle"], "permalink": state.product_url(p),
                "short_description": p["body_html"], "description": p["body_html"], "is_in_stock": v["available"],
                "prices": {"price": minor, "currency_code": CURRENCY, "currency_minor_unit": 2},
                "categories": [{"id": 1, "name": p["product_type"], "slug": p["product_type"].lower().replace(" ", "-")}],
                "tags": [{"id": i, "name": t} for i, t in enumerate(p["tags"])],
            })
    return out


def _feed_items(state: ShopState) -> list[dict[str, str]]:
    rows = []
    for p in state.products:
        for v in p["variants"]:
            title = p["title"] if v["title"] == "Default Title" else f"{p['title']} ({v['title']})"
            rows.append({
                "id": f"kuura-{v['id']}", "title": title, "description": html.unescape(p["body_html"][3:-4]),
                "link": state.product_url(p), "price": f"{v['price']} {CURRENCY}",
                "availability": "in stock" if v["available"] else "out of stock", "brand": SHOP_NAME,
                "product_type": f"Apparel & Accessories > {p['product_type']}",
                "item_group_id": p["handle"] if len(p["variants"]) > 1 else "",
            })
    return rows


UCP_VERSION = "2026-08-25"
TRAINING_BLOCKED = ("GPTBot", "CCBot")  # a common choice: let assistants in, keep model-training crawlers out


def _jsonld(obj: dict[str, Any]) -> str:
    return '<script type="application/ld+json">' + json.dumps(obj).replace("</", "<\\/") + "</script>"


def _product_ld(state: "ShopState", p: dict[str, Any]) -> dict[str, Any]:
    offers = []
    for v in p["variants"]:
        try:
            price = f"{float(v['price']):.2f}"
        except ValueError:
            continue
        offers.append({"@type": "Offer", "sku": f"kuura-{v['id']}", "price": price, "priceCurrency": CURRENCY,
                       "availability": "https://schema.org/" + ("InStock" if v["available"] else "OutOfStock"),
                       "url": state.product_url(p)})
    return {"@context": "https://schema.org", "@type": "Product", "name": p["title"], "sku": p["handle"],
            "description": html.unescape(p["body_html"][3:-4]), "image": f"{state.base_url}/img/{p['handle']}.jpg",
            "brand": {"@type": "Brand", "name": SHOP_NAME}, "category": p["product_type"], "offers": offers}


def create_demo_shop(base_url: str = "http://kuura.test", platform: str = "shopify", *, agent_ready: bool = False) -> FastAPI:
    """``agent_ready`` adds what a well-prepared shop publishes for AI assistants and agents: robots.txt that lets
    assistants in, a product sitemap, schema.org JSON-LD, ``/llms.txt``, and, once ``connect_agents`` is called,
    a UCP profile at ``/.well-known/ucp`` and an MCP server card in ``/.well-known/ai-catalog.json``."""
    if platform not in ("shopify", "woocommerce", "feed"):
        raise ValueError("platform must be shopify, woocommerce or feed")
    state = ShopState(base_url.rstrip("/"), platform, agent_ready=agent_ready)
    app = FastAPI(title=SHOP_NAME, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.shop = state

    def page(title: str, body: str, ld: dict[str, Any] | None = None) -> HTMLResponse:
        if state.agent_ready and ld is not None:
            body += _jsonld(ld)
        metas = "".join(f'<meta name="ashre-vendor" content="{html.escape(v)}">' for v in sorted(state.declared))
        return HTMLResponse(
            f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f'<meta property="og:site_name" content="{SHOP_NAME}">{metas}'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            "<style>body{font:16px/1.5 system-ui;margin:2rem auto;max-width:760px;padding:0 1rem;color:#222}"
            "a{color:#8a2a2a}li{margin:.3rem 0}.price{font-weight:600}</style></head>"
            f"<body><header><a href=\"/\"><strong>{SHOP_NAME}</strong></a> · Finnish knitwear</header>{body}</body></html>")

    @app.get("/")
    async def home() -> HTMLResponse:
        items = "".join(
            f'<li><a href="/products/{p["handle"]}">{html.escape(p["title"])}</a> '
            f'<span class="price">€{html.escape(p["variants"][0]["price"])}</span></li>' for p in state.products)
        return page(SHOP_NAME, f"<h1>{SHOP_NAME}</h1><p>Warm things, knitted in Finland.</p><ul>{items}</ul>",
                    {"@context": "https://schema.org", "@type": "Organization", "name": SHOP_NAME, "url": state.base_url})

    @app.get("/products/{handle}")
    async def product_page(handle: str) -> HTMLResponse:
        p = next((p for p in state.products if p["handle"] == handle), None)
        if p is None:
            raise HTTPException(404, "no such product")
        variants = "".join(f"<li>{html.escape(v['title'])}: €{html.escape(v['price'])}"
                           f"{'' if v['available'] else ' (sold out)'}</li>" for v in p["variants"])
        return page(f"{p['title']} — {SHOP_NAME}",
                    f"<h1>{html.escape(p['title'])}</h1>{p['body_html']}<ul>{variants}</ul>"
                    f"<p><button>Add to cart</button></p>", _product_ld(state, p))

    if platform == "shopify":
        @app.get("/products.json")
        async def products_json(limit: int = Query(30, ge=1, le=250), page: int = Query(1, ge=1)) -> dict[str, Any]:
            start = (page - 1) * limit
            return {"products": [_shopify_item(p) for p in state.products[start:start + limit]]}

        @app.get("/cart.js")
        async def cart_js() -> dict[str, Any]:
            return {"token": "demo", "items": [], "item_count": 0, "currency": CURRENCY}

    if platform == "woocommerce":
        @app.get("/wp-json/wc/store/v1/products")
        async def woo_products(per_page: int = Query(10, ge=1, le=100), page: int = Query(1, ge=1)) -> list[dict[str, Any]]:
            start = (page - 1) * per_page
            return _woo_items(state)[start:start + per_page]

    if agent_ready:
        @app.get("/robots.txt")
        async def robots() -> PlainTextResponse:
            groups = "".join(f"User-agent: {b}\nDisallow: /\n\n" for b in TRAINING_BLOCKED)
            return PlainTextResponse(f"{groups}User-agent: *\nDisallow: /admin/\nDisallow: /cart\n\n"
                                     f"Sitemap: {state.base_url}/sitemap.xml\n")

        @app.get("/sitemap.xml")
        async def sitemap() -> Response:
            return Response('<?xml version="1.0"?><sitemapindex><sitemap>'
                            f"<loc>{state.base_url}/sitemap_products_1.xml</loc></sitemap></sitemapindex>",
                            media_type="application/xml")

        @app.get("/sitemap_products_1.xml")
        async def sitemap_products() -> Response:
            urls = "".join(f"<url><loc>{state.product_url(p)}</loc></url>" for p in state.products)
            return Response(f'<?xml version="1.0"?><urlset>{urls}</urlset>', media_type="application/xml")

        @app.get("/llms.txt")
        async def llms_txt() -> PlainTextResponse:
            lines = [f"# {SHOP_NAME}", "> Merino knitwear knitted in Finland. Prices in EUR, shipping to the Nordics.", "",
                     "## Products"] + [f"- [{p['title']}]({state.product_url(p)})" for p in state.products]
            return PlainTextResponse("\n".join(lines) + "\n", media_type="text/markdown")

        @app.get("/.well-known/ucp")
        async def ucp() -> dict[str, Any]:
            if not state.mcp_endpoint:
                raise HTTPException(404, "not published")
            return {"ucp": {"version": UCP_VERSION,
                            "services": {"dev.ucp.shopping": [{"version": UCP_VERSION, "transport": "mcp",
                                                               "endpoint": state.mcp_endpoint}]},
                            "capabilities": {"dev.ucp.shopping.catalog": [{"version": UCP_VERSION}]},
                            "payment_handlers": {}}}

        @app.get("/.well-known/ai-catalog.json")
        async def ai_catalog() -> dict[str, Any]:
            if not state.mcp_endpoint:
                raise HTTPException(404, "not published")
            return {"entries": [{"type": "application/mcp-server-card+json", "name": SHOP_NAME,
                                 "url": state.mcp_endpoint}]}

    # Dev/demo only: what the merchant does in their shop admin.
    @app.post("/admin/declare/{vendor_id}")
    async def admin_declare(vendor_id: str) -> dict[str, Any]:
        state.declare(vendor_id)  # pastes <meta name="ashre-vendor" content="..."> into the theme
        return {"declared": sorted(state.declared)}

    @app.post("/admin/price/{handle}")
    async def admin_price(handle: str, price: str = Query(..., pattern=r"^\d{1,6}\.\d{2}$")) -> dict[str, Any]:
        p = next((p for p in state.products if p["handle"] == handle), None)
        if p is None:
            raise HTTPException(404, "no such product")
        for v in p["variants"]:
            v["price"] = price
        return {"handle": handle, "price": price}

    @app.get("/feeds/google.xml")
    async def feed_xml() -> Response:
        items = "".join(
            "<item>" + "".join(f"<g:{k}>{html.escape(str(v))}</g:{k}>" for k, v in row.items() if v) + "</item>"
            for row in _feed_items(state))
        body = ('<?xml version="1.0"?><rss version="2.0" xmlns:g="http://base.google.com/ns/1.0"><channel>'
                f"<title>{SHOP_NAME}</title><link>{state.base_url}</link>{items}</channel></rss>")
        return Response(body, media_type="application/xml")

    @app.get("/feeds/google.tsv")
    async def feed_tsv() -> PlainTextResponse:
        rows = _feed_items(state)
        cols = list(rows[0]) if rows else ["id"]
        lines = ["\t".join(cols)] + ["\t".join(str(r.get(c, "")).replace("\t", " ") for c in cols) for r in rows]
        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/tab-separated-values")

    return app


def create_app_from_env() -> FastAPI:
    """``DEMO_SHOP_URL`` (default ``http://127.0.0.1:8400``), ``DEMO_SHOP_PLATFORM`` (default ``shopify``)."""
    return create_demo_shop(os.environ.get("DEMO_SHOP_URL", "http://127.0.0.1:8400"),
                            os.environ.get("DEMO_SHOP_PLATFORM", "shopify"))
