"""The hosted operator: from a webshop URL to a verified, discoverable ASHRE listing in seconds.

The customer is Kuura Knitwear (``ashre.onboard.demo_shop``), a small webshop with a Shopify-style public
catalog. Everything runs over in-process HTTP: the shop, the operator's hosted vendor, the registry.
"""

from __future__ import annotations

import pytest

from ashre.mcp import McpClient
from ashre.onboard.demo_shop import create_demo_shop
from ashre.onboard.operator import GONE_NOTE, Operator, OnboardingError
from ashre.protocol.clock import FrozenClock
from ashre.protocol.crypto import KeyPair
from ashre.stack import InProcessStack

SHOP = "http://kuura.test"
VENDOR = "kuura-knitwear"


@pytest.fixture
async def world():
    stack = await InProcessStack.start(clock=FrozenClock(), vendors=[])
    shop_app = create_demo_shop(SHOP, "shopify")
    stack.mount(SHOP, shop_app)
    operator = Operator(http=stack.http, registry_url=stack.registry_url, mount=stack.mount, clock=stack.clock)
    yield stack, shop_app.state.shop, operator
    await stack.aclose()


async def discover(stack, **params):
    return (await stack.http.get(f"{stack.registry_url}/v2/vendors", params=params)).json()["vendors"]


async def test_a_shop_that_already_declares_the_listing_goes_live_in_one_call_within_seconds(world):
    stack, shop, operator = world
    shop.declare(VENDOR)  # e.g. the ASHRE app added the tag
    result = await operator.onboard(SHOP, ships_to=["FI", "SE", "EE"])
    assert result.status == "live", result.verification_error
    assert result.vendor_id == VENDOR and result.mcp_endpoint == "http://kuura-knitwear.shops.test/mcp"
    assert result.preview["product_count"] == 17 and result.preview["skipped_count"] == 1
    assert result.timings["total_s"] < 5.0, result.timings  # "in seconds" (typically well under one)
    [record] = await discover(stack, profile="catalog", ships_to="SE")
    assert record["vendor_id"] == VENDOR and record["verified"] is True
    assert record["manifest"]["operator"] == "ashre-hosted" and record["manifest"]["homepage"] == SHOP


async def test_without_the_proof_the_shop_waits_with_exact_instructions_then_goes_live(world):
    stack, shop, operator = world
    result = await operator.onboard(SHOP, ships_to=["FI"])
    assert result.status == "awaiting_proof" and result.verification_error.startswith("shop_proof_missing")
    assert result.proof == {"meta_tag": f'<meta name="ashre-vendor" content="{VENDOR}">',
                            "dns_name": "_ashre.kuura.test", "dns_value": f"ashre-vendor={VENDOR}"}
    assert await discover(stack, profile="catalog", verified="true") == []  # not public yet
    shop.declare(VENDOR)  # the merchant pastes the tag into the theme
    summary = await operator.verify(VENDOR)
    assert summary["status"] == "live" and summary["products"] == 17
    assert [v["vendor_id"] for v in await discover(stack, verified="true")] == [VENDOR]


async def test_agents_find_products_through_the_hosted_endpoint_and_get_shop_links(world):
    stack, shop, operator = world
    shop.declare(VENDOR)
    result = await operator.onboard(SHOP, ships_to=["FI"])
    client = McpClient(result.mcp_endpoint, stack.http, clock=stack.clock)
    await client.initialize()
    found = await client.call("search_products", {"query": "merino socks"})  # free: no 402, no token
    top = found["results"][0]
    assert top["sku"] == "SHP-70071" and top["url"] == f"{SHOP}/products/hiking-socks" and top["price"] == "24.00"
    page = await stack.http.get(top["url"])
    assert page.status_code == 200 and "Hiking merino socks" in page.text  # the link lands on the real page


async def test_resync_follows_the_shop_prices_new_products_removals_and_returns(world):
    stack, shop, operator = world
    shop.declare(VENDOR)
    await operator.onboard(SHOP, ships_to=["FI"])
    catalog = operator.tenants[VENDOR].catalog
    v0 = catalog.version()

    scarf = next(p for p in shop.products if p["handle"] == "lapland-scarf")
    scarf["variants"][0]["price"] = "49.00"                      # a sale
    removed = shop.products.pop(next(i for i, p in enumerate(shop.products) if p["handle"] == "headband"))
    shop.products.append({**removed, "id": 7013, "handle": "balaclava", "title": "Merino balaclava",
                          "variants": [{"id": 70131, "title": "Default Title", "price": "44.00", "available": True}]})
    sync = await operator.resync(VENDOR)
    assert (sync["created"], sync["updated"], sync["deprecated"], sync["reactivated"]) == (1, 1, 1, 0)
    assert catalog.get_product("SHP-70031").price == "49.00"
    gone = catalog.get_product("SHP-70121")
    assert gone.status == "deprecated" and gone.lifecycle_note == GONE_NOTE  # resolvable, never deleted
    assert sync["catalog_version"] > v0

    shop.products.append(removed)                                # back in stock next season
    again = await operator.resync(VENDOR)
    assert again["reactivated"] == 1 and catalog.get_product("SHP-70121").status == "active"


async def test_the_same_shop_cannot_be_onboarded_twice(world):
    stack, shop, operator = world
    await operator.onboard(SHOP, ships_to=["FI"])
    with pytest.raises(OnboardingError, match="already hosted as 'kuura-knitwear'"):
        await operator.onboard(f"{SHOP}/collections/all", ships_to=["FI"])


async def test_the_merchant_can_take_the_key_to_self_host(world):
    stack, shop, operator = world
    shop.declare(VENDOR)
    await operator.onboard(SHOP, ships_to=["FI"])
    seed = operator.export_key(VENDOR)
    keys = (await stack.http.get(f"{stack.registry_url}/v2/vendors/{VENDOR}/keys")).json()["keys"]
    assert keys[0]["x"] == KeyPair.from_seed_b64(seed, VENDOR).public_jwk()["x"]


async def test_a_thousand_variant_shop_still_onboards_in_seconds(world):
    stack, shop, operator = world
    shop.products[:] = [
        {"id": 9000 + i, "handle": f"item-{i}", "title": f"Knitted item {i}", "product_type": ["Hats", "Socks", "Yarn"][i % 3],
         "tags": ["wool"], "vendor": "Kuura Knitwear", "body_html": f"<p>Item {i}</p>", "option": "Size",
         "variants": [{"id": 900000 + 2 * i + k, "title": size, "price": f"{20 + i % 50}.00", "available": True}
                      for k, size in enumerate(("S", "L"))]}
        for i in range(500)]
    shop.declare(VENDOR)
    result = await operator.onboard(SHOP, ships_to=["FI"])
    assert result.status == "live" and result.preview["product_count"] == 1000
    assert result.timings["total_s"] < 10.0, result.timings
