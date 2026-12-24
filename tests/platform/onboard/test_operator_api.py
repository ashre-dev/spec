"""The operator's HTTP API and the host router (one origin per hosted shop, one port)."""

from __future__ import annotations

import httpx
import pytest

from ashre.onboard.app import HostRouter, create_operator_app
from ashre.onboard.demo_shop import create_demo_shop
from ashre.onboard.operator import Operator
from ashre.protocol.clock import FrozenClock
from ashre.stack import InProcessStack

SHOP = "http://kuura.test"
API = "http://operator.test"


@pytest.fixture
async def world():
    stack = await InProcessStack.start(clock=FrozenClock(), vendors=[])
    shop_app = create_demo_shop(SHOP, "shopify")
    stack.mount(SHOP, shop_app)
    operator = Operator(http=stack.http, registry_url=stack.registry_url, mount=stack.mount, clock=stack.clock)
    stack.mount(API, create_operator_app(operator, admin_key="op-key"))
    yield stack, shop_app.state.shop
    await stack.aclose()


H = {"X-Operator-Key": "op-key"}


async def test_preview_then_onboard_then_verify_over_http(world):
    stack, shop = world
    preview = (await stack.http.post(f"{API}/v1/preview", json={"shop_url": SHOP}, headers=H)).json()
    assert preview["platform"] == "shopify" and preview["product_count"] == 17 and len(preview["sample"]) == 8

    resp = await stack.http.post(f"{API}/v1/shops", json={"shop_url": SHOP, "ships_to": ["FI", "SE"]}, headers=H)
    assert resp.status_code == 201
    result = resp.json()
    assert result["status"] == "awaiting_proof" and result["proof"]["meta_tag"].endswith('content="kuura-knitwear">')

    shop.declare(result["vendor_id"])
    summary = (await stack.http.post(f"{API}/v1/shops/kuura-knitwear/verify", headers=H)).json()
    assert summary["status"] == "live"
    listed = (await stack.http.get(f"{API}/v1/shops", headers=H)).json()["shops"]
    assert [s["vendor_id"] for s in listed] == ["kuura-knitwear"]
    sync = (await stack.http.post(f"{API}/v1/shops/kuura-knitwear/sync", headers=H)).json()
    assert sync["unchanged"] == 17 and sync["deprecated"] == 0


async def test_errors_are_clear_envelopes(world):
    stack, _ = world
    assert (await stack.http.get(f"{API}/v1/shops")).status_code == 401  # operator key required
    bad = await stack.http.post(f"{API}/v1/shops", json={"shop_url": "http://nowhere.test", "ships_to": ["FI"]},
                                headers=H)
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "import_failed"
    assert "product feed URL" in bad.json()["error"]["message"]
    missing = await stack.http.get(f"{API}/v1/shops/nope", headers=H)
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "onboarding_failed"
    await stack.http.post(f"{API}/v1/shops", json={"shop_url": SHOP, "ships_to": ["FI"]}, headers=H)
    dup = await stack.http.post(f"{API}/v1/shops", json={"shop_url": SHOP, "ships_to": ["FI"]}, headers=H)
    assert dup.status_code == 409


async def test_the_host_router_sends_each_shop_origin_to_its_own_vendor_app():
    default_hits: list[str] = []

    async def default(scope, receive, send):
        default_hits.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"operator"})

    async def shop(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"kuura"})

    router = HostRouter(default)
    router.mount("http://kuura-knitwear.shops.localhost:8300", shop)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=router)) as http:
        a = await http.get("http://kuura-knitwear.shops.localhost:8300/.well-known/ashre.json")
        b = await http.get("http://127.0.0.1:8300/v1/shops")
    assert a.text == "kuura" and b.text == "operator" and default_hits == ["/v1/shops"]
