"""The catalog profile (listing level 1, v0.3 draft): five free catalog tools, product links, no payments.

A catalog-profile vendor is what the operator hosts for a merchant who keeps selling on their own
webshop. It must serve the catalog tools without HTTP 402, link every product to the webshop, and
expose nothing that takes money.
"""

from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from ashre.mcp import McpClient
from ashre.mcp.client import McpProtocolError
from ashre.protocol.clock import FrozenClock
from ashre.protocol.models import CatalogInfo, PaymentTerms, ProductInput, SearchResult, VendorManifest
from ashre.protocol.tools import CATALOG_PROFILE_TOOLS
from ashre.testing import RoutingTransport, test_keypair
from ashre.vendor import VendorConfig, create_vendor_app

ORIGIN = "http://demo-shop.shops.test"
SHOP = "https://demo-shop.example"


def catalog_config(**overrides) -> VendorConfig:
    products = [
        ProductInput(sku="SHP-1001", name="Merino beanie", category="hats", price="29.00", currency="EUR", stock=1,
                     url=f"{SHOP}/products/merino-beanie", tags=["wool"]),
        ProductInput(sku="SHP-1002", name="Rain poncho", category="rainwear", price="45.00", currency="EUR", stock=0,
                     url=f"{SHOP}/products/rain-poncho"),
    ]
    fields = dict(vendor_id="demo-shop", name="Demo Shop", categories=["hats", "rainwear"], ships_to=["FI", "SE"],
                  currency="EUR", base_url=ORIGIN, admin_key="demo-admin-key", profile="catalog", homepage=SHOP,
                  operator="ashre-hosted", seed_products=products)
    fields.update(overrides)
    return VendorConfig(**fields)


@pytest.fixture
async def vendor():
    clock = FrozenClock()
    transport = RoutingTransport()
    http = httpx.AsyncClient(transport=transport)
    config = catalog_config()
    app = create_vendor_app(config, clock=clock, http_client=http, keypair=test_keypair("demo-shop"))
    transport.mount(ORIGIN, app)
    client = McpClient(config.mcp_endpoint, http, clock=clock)
    await client.initialize()
    yield http, client
    await http.aclose()


def test_catalog_profile_needs_a_homepage_and_no_payment_terms():
    with pytest.raises(ValidationError, match="homepage"):
        catalog_config(homepage=None)
    checkout_without_payment = dict(vendor_id="x-shop", name="X", categories=["hats"], ships_to=["FI"],
                                    base_url="http://x.test", admin_key="x-admin-key")
    with pytest.raises(ValidationError, match="payment terms"):
        VendorConfig(**checkout_without_payment)
    VendorConfig(**checkout_without_payment, payment=PaymentTerms(account_id="acct_x"))  # the v0.2 default still works


async def test_manifest_declares_the_catalog_profile_without_access_or_payment(vendor):
    http, _ = vendor
    doc = (await http.get(f"{ORIGIN}/.well-known/ashre.json")).json()
    manifest = VendorManifest.model_validate(doc)
    assert manifest.profile == "catalog" and manifest.access is None and manifest.payment is None
    assert manifest.homepage == SHOP and manifest.operator == "ashre-hosted"


def test_manifest_model_enforces_the_profile_rules():
    base = dict(vendor_id="demo-shop", name="Demo", categories=["hats"], ships_to=["FI"], currency="EUR",
                mcp_endpoint=f"{ORIGIN}/mcp", public_key=test_keypair("demo-shop").public_jwk())
    with pytest.raises(ValidationError, match="needs homepage"):
        VendorManifest(**base, profile="catalog")
    with pytest.raises(ValidationError, match="no access or payment"):
        VendorManifest(**base, profile="catalog", homepage=SHOP, payment={"account_id": "acct_x"})
    with pytest.raises(ValidationError, match="needs access and payment"):
        VendorManifest(**base)  # checkout is the default and still requires its terms


async def test_only_the_five_catalog_tools_are_listed_and_all_are_free(vendor):
    _, client = vendor
    tools = await client.list_tools()
    assert [t["name"] for t in tools] == list(CATALOG_PROFILE_TOOLS)
    assert all(t["_meta"]["ashre/gated"] is False for t in tools)


async def test_catalog_tools_answer_without_payment_and_carry_product_links(vendor):
    _, client = vendor  # no access token anywhere in this test
    info = CatalogInfo.model_validate(await client.call("catalog_info"))
    assert info.profile == "catalog" and info.access is None and info.payment is None and info.homepage == SHOP
    found = SearchResult.model_validate(await client.call("search_products", {"query": "beanie"}))
    assert [h.sku for h in found.results] == ["SHP-1001"]
    assert found.results[0].url == f"{SHOP}/products/merino-beanie"
    product = await client.call("get_product", {"sku": "SHP-1002"})
    assert product["url"] == f"{SHOP}/products/rain-poncho" and product["in_stock"] is False
    page = await client.call("list_products", {})
    assert {p["sku"] for p in page["items"]} == {"SHP-1001", "SHP-1002"}
    feed = await client.call("catalog_changes", {"since_version": 0})
    assert feed["events"], "seeding the catalog is in the change feed"


@pytest.mark.parametrize("tool, args", [
    ("redeem_access", {"payment_reference": "pi_x"}),
    ("create_quote", {"items": [{"sku": "SHP-1001", "quantity": 1}], "ships_to": "FI"}),
    ("reserve", {"quote_id": "qt_000000000000000000000000"}),
    ("checkout", {}),
    ("order_status", {"order_id": "ord_000000000000000000000000", "order_token": "x" * 43}),
])
async def test_tools_that_take_money_do_not_exist(vendor, tool, args):
    _, client = vendor
    with pytest.raises(McpProtocolError) as err:
        await client.call(tool, args)
    assert err.value.code == -32602 and "Unknown tool" in str(err.value)


async def test_a_changed_product_link_bumps_the_product_version(vendor):
    http, client = vendor
    before = await client.call("get_product", {"sku": "SHP-1001"})
    resp = await http.patch(f"{ORIGIN}/admin/products/SHP-1001", headers={"X-Admin-Key": "demo-admin-key"},
                            json={"url": f"{SHOP}/products/merino-beanie-v2"})
    assert resp.status_code == 200, resp.text
    after = await client.call("get_product", {"sku": "SHP-1001"})
    assert after["version"] == before["version"] + 1 and after["url"].endswith("merino-beanie-v2")
