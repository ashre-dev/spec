"""Registry verification of catalog-profile (listing level 1) vendors: shop-ownership proof (ASHRE-CAT-004).

Reading a shop's public catalog is easy for anyone, so the registry only lists a hosted catalog when the
shop itself declares the listing: a ``<meta name="ashre-vendor">`` tag on its homepage, or a DNS TXT record.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, RedirectResponse

from ashre.protocol.clock import FrozenClock
from ashre.protocol.crypto import KeyPair
from ashre.protocol.models import ProductInput
from ashre.registry.verify import declared_vendor_ids
from ashre.stack import VENDOR_ADMIN_KEY, InProcessStack
from ashre.vendor import VendorConfig

SHOP = "http://shop.test"
VENDOR = "demo-shop"


def shop_app(state: dict[str, Any]) -> FastAPI:
    """A merchant's webshop whose homepage HTML (and redirects) the test controls."""
    app = FastAPI()

    @app.get("/")
    async def home():
        if state.get("redirect"):
            return RedirectResponse(state["redirect"], status_code=301)
        return HTMLResponse(state.get("html", "<html><head><title>Shop</title></head><body>Hi</body></html>"),
                            status_code=state.get("status", 200))

    @app.get("/en")
    async def home_en():
        return HTMLResponse(state.get("html", ""))

    return app


def catalog_vendor(homepage: str = SHOP) -> VendorConfig:
    return VendorConfig(
        vendor_id=VENDOR, name="Demo Shop", categories=["hats"], ships_to=["FI"], currency="EUR",
        base_url="http://demo-shop.shops.test", admin_key=VENDOR_ADMIN_KEY, profile="catalog", homepage=homepage,
        operator="ashre-hosted", signing_seed_b64=KeyPair.generate(VENDOR).seed_b64,
        seed_products=[ProductInput(sku="SHP-1", name="Merino beanie", category="hats", price="29.00", currency="EUR",
                                    stock=1, url=f"{homepage}/products/merino-beanie")],
    )


META = f'<html><head><meta charset="utf-8"><meta content="{VENDOR}" name="ashre-vendor"></head><body></body></html>'


@pytest.fixture
async def net():
    state: dict[str, Any] = {}
    txt: dict[str, list[str]] = {}

    async def resolver(name: str) -> list[str]:
        return txt.get(name, [])

    stack = await InProcessStack.start(clock=FrozenClock(), vendors=[], txt_resolver=resolver)
    stack.mount(SHOP, shop_app(state))
    stack.add_vendor_app(catalog_vendor())
    yield stack, state, txt
    await stack.aclose()


async def register(stack: InProcessStack) -> Any:
    manifest = (await stack.http.get("http://demo-shop.shops.test/.well-known/ashre.json")).json()
    assert (await stack.http.post(f"{stack.registry_url}/v2/vendors", json=manifest)).status_code in (200, 201)
    return await stack.http.post(f"{stack.registry_url}/v2/vendors/{VENDOR}/verify")


def test_meta_tag_parsing_is_tolerant_of_attribute_order_quotes_and_case():
    assert declared_vendor_ids(META) == {VENDOR}
    assert declared_vendor_ids("<META NAME='ashre-vendor' CONTENT='a-shop, b-shop'>") == {"a-shop", "b-shop"}
    assert declared_vendor_ids('<meta name="description" content="demo-shop">') == set()


async def test_a_shop_that_declares_the_listing_is_verified_and_discoverable_by_profile(net):
    stack, state, _ = net
    state["html"] = META
    resp = await register(stack)
    assert resp.status_code == 200, resp.text
    record = resp.json()
    assert record["verified"] is True and record["manifest"]["profile"] == "catalog"
    assert record["manifest"]["operator"] == "ashre-hosted" and record["manifest"]["access"] is None
    found = (await stack.http.get(f"{stack.registry_url}/v2/vendors", params={"profile": "catalog"})).json()
    assert [v["vendor_id"] for v in found["vendors"]] == [VENDOR]
    none = (await stack.http.get(f"{stack.registry_url}/v2/vendors", params={"profile": "checkout"})).json()
    assert none["vendors"] == []
    keys = await stack.http.get(f"{stack.registry_url}/v2/vendors/{VENDOR}/keys")
    assert keys.status_code == 200


async def test_a_dns_txt_record_is_an_alternative_proof(net):
    stack, _, txt = net
    txt["_ashre.shop.test"] = ["v=spf1 -all", f"ashre-vendor={VENDOR}"]
    resp = await register(stack)
    assert resp.status_code == 200, resp.text
    assert resp.json()["verified"] is True


async def test_without_a_declaration_the_listing_is_refused_with_instructions(net):
    stack, _, _ = net
    resp = await register(stack)
    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["code"] == "verification_failed"
    detail = error["details"]["verification_error"]
    assert detail.startswith("shop_proof_missing") and f'content="{VENDOR}"' in detail
    record = (await stack.http.get(f"{stack.registry_url}/v2/vendors/{VENDOR}")).json()
    assert record["status"] == "failed" and record["verified"] is False


async def test_same_site_redirects_are_followed_but_other_sites_are_not(net):
    stack, state, _ = net
    state.update(html=META, redirect=f"{SHOP}/en")
    assert (await register(stack)).status_code == 200
    state["redirect"] = "http://elsewhere.test/"
    resp = await stack.http.post(f"{stack.registry_url}/v2/vendors/{VENDOR}/verify")
    assert resp.status_code == 422 and "another site" in resp.json()["error"]["details"]["verification_error"]


async def test_removing_the_declaration_demotes_a_verified_listing(net):
    stack, state, _ = net
    state["html"] = META
    assert (await register(stack)).status_code == 200
    state["html"] = "<html><head></head></html>"  # the merchant withdrew consent
    resp = await stack.http.post(f"{stack.registry_url}/v2/vendors/{VENDOR}/verify")
    assert resp.status_code == 422
    record = (await stack.http.get(f"{stack.registry_url}/v2/vendors/{VENDOR}")).json()
    assert record["verified"] is False


async def test_a_temporarily_unreachable_shop_does_not_demote_a_verified_listing(net):
    stack, state, _ = net
    state["html"] = META
    assert (await register(stack)).status_code == 200
    state["status"] = 503  # shop down for maintenance
    resp = await stack.http.post(f"{stack.registry_url}/v2/vendors/{VENDOR}/verify")
    assert resp.status_code == 422 and "shop_http_error" in resp.json()["error"]["details"]["verification_error"]
    record = (await stack.http.get(f"{stack.registry_url}/v2/vendors/{VENDOR}")).json()
    assert record["verified"] is True
