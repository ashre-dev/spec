"""Catalog importers: Shopify storefront JSON, WooCommerce Store API, Google Merchant Center feeds.

Every case runs against the Kuura Knitwear demo shop (``ashre.onboard.demo_shop``) over in-process HTTP:
eighteen variants, one of which has an unusable price and must be reported, not fatal.
"""

from __future__ import annotations

import httpx
import pytest

from ashre.onboard import ImportFailed, import_shop
from ashre.onboard.demo_shop import create_demo_shop
from ashre.onboard.importers import map_shopify, mint_sku, slugify, strip_html
from ashre.protocol.models import SKU_RE
from ashre.testing import RoutingTransport

SHOP = "http://kuura.test"
CATEGORIES = ["hats", "kits", "mittens", "scarves", "socks", "sweaters", "yarn"]


def client_for(platform: str) -> tuple[httpx.AsyncClient, object]:
    transport = RoutingTransport()
    app = create_demo_shop(SHOP, platform)
    transport.mount(SHOP, app)
    return httpx.AsyncClient(transport=transport), app


async def test_shopify_storefront_json_maps_every_variant():
    http, _ = client_for("shopify")
    shop = await import_shop(http, f"{SHOP}/some/page")
    assert (shop.platform, shop.name, shop.currency, shop.homepage) == ("shopify", "Kuura Knitwear", "EUR", SHOP)
    assert len(shop.products) == 17 and shop.categories == CATEGORIES
    beanie = {p.sku: p for p in shop.products}["SHP-70011"]
    assert beanie.name == "Kuura merino beanie — Frost grey" and beanie.price == "34.00"
    assert beanie.attributes == {"colour": "Frost grey"} and beanie.family == "kuura-merino-beanie"
    assert beanie.url == f"{SHOP}/products/kuura-merino-beanie?variant=70011" and beanie.brand == "Kuura Knitwear"
    assert {p.sku: p.stock for p in shop.products}["SHP-70013"] == 0  # sold out
    single = {p.sku: p for p in shop.products}["SHP-70031"]
    assert single.name == "Lapland long scarf" and single.url == f"{SHOP}/products/lapland-scarf" and single.family is None
    assert shop.skipped == [{"id": "70111", "reason": "price 'free' is not a number"}]


async def test_woocommerce_store_api_maps_minor_units_and_permalinks():
    http, _ = client_for("woocommerce")
    shop = await import_shop(http, SHOP)
    assert shop.platform == "woocommerce" and shop.currency == "EUR" and len(shop.products) == 17
    sweater = {p.sku: p for p in shop.products}["WOO-70051"]
    assert sweater.price == "149.00" and sweater.category == "sweaters"
    assert sweater.url == f"{SHOP}/products/aurora-sweater" and sweater.description.startswith("Yoke sweater")
    assert [s["id"] for s in shop.skipped] == ["70111"]


@pytest.mark.parametrize("feed", ["/feeds/google.xml", "/feeds/google.tsv"])
async def test_google_merchant_center_feeds_xml_and_tsv(feed):
    http, _ = client_for("feed")
    shop = await import_shop(http, SHOP, feed_url=feed)
    assert shop.platform == "feed" and shop.name == "Kuura Knitwear" and shop.currency == "EUR"
    assert len(shop.products) == 17 and shop.categories == CATEGORIES
    mittens = {p.sku: p for p in shop.products}["GMC-KUURA-70041"]
    assert mittens.name == "Fell mittens (S/M)" and mittens.family == "fell-mittens" and mittens.price == "39.00"
    assert all(p.url and p.url.startswith(f"{SHOP}/products/") for p in shop.products)


async def test_a_shop_without_a_public_catalog_asks_for_a_feed():
    http, _ = client_for("feed")  # no products.json, no Store API
    with pytest.raises(ImportFailed, match="product feed URL"):
        await import_shop(http, SHOP)


async def test_the_preview_is_what_the_merchant_checks():
    http, _ = client_for("shopify")
    preview = (await import_shop(http, SHOP)).preview(sample=3)
    assert preview["product_count"] == 17 and preview["in_stock"] == 15 and preview["skipped_count"] == 1
    assert {c["name"]: c["count"] for c in preview["categories"]}["socks"] == 3
    assert len(preview["sample"]) == 3 and preview["sample"][0]["url"].startswith(SHOP)


async def test_every_outbound_request_passes_the_url_policy():
    http, _ = client_for("shopify")
    seen: list[str] = []

    async def check(url: str) -> None:
        seen.append(url)
        if "cart.js" in url:
            raise PermissionError("blocked by policy")

    with pytest.raises(PermissionError):
        await import_shop(http, SHOP, url_check=check)
    assert seen[0] == f"{SHOP}/products.json?limit=250&page=1"


async def test_the_merchant_can_set_the_currency_and_unsupported_ones_are_refused_clearly():
    http, _ = client_for("shopify")
    shop = await import_shop(http, SHOP, currency="usd")  # overrides /cart.js
    assert shop.currency == "USD" and all(p.currency == "USD" for p in shop.products)
    with pytest.raises(ImportFailed, match="prices in SEK, which ASHRE does not support yet"):
        await import_shop(http, SHOP, currency="SEK")


def test_minted_product_codes_are_stable_valid_and_never_collide():
    assert mint_sku("SHP", 44512345678) == "SHP-44512345678"
    long_id = "x" * 80
    a, b = mint_sku("GMC", long_id), mint_sku("GMC", long_id + "y")
    assert a != b and len(a) <= 48 and SKU_RE.match(a) and mint_sku("GMC", long_id) == a
    assert mint_sku("GMC", "kn_01") != mint_sku("GMC", "kn-01")  # characters replaced: hashed, so no collision
    assert SKU_RE.match(mint_sku("GMC", "ä/ö ü"))


def test_text_helpers():
    assert strip_html("<p>Warm &amp; <b>soft</b></p>\n<br>") == "Warm & soft"
    assert slugify("Apparel & Accessories") == "apparel-accessories" and slugify("") == "general"


def test_unmappable_items_are_reported_not_fatal():
    products, skipped = map_shopify([{"id": 1, "handle": "x", "title": "", "variants": [{"id": 9, "price": "5"}]}],
                                    SHOP, "EUR")
    assert products == [] and skipped[0]["id"] == "9" and "name" in skipped[0]["reason"]
