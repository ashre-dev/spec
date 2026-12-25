"""One small webshop, three stages: as it is, prepared for AI assistants, and listed in ASHRE.

Kuura Knitwear (twelve products) is checked with the readiness check at each stage, and each stage is tied to
the platforms that can then reach it: search assistants (ChatGPT, Claude, Perplexity, Google, Bing) through
robots.txt and schema.org data; UCP agents through ``/.well-known/ucp``; MCP clients through
``/.well-known/ai-catalog.json``; and ASHRE agents through the registry. Everything runs in process.
"""

from __future__ import annotations

import pytest

from ashre.mcp import McpClient
from ashre.onboard.demo_shop import create_demo_shop
from ashre.onboard.operator import Operator
from ashre.protocol.clock import FrozenClock
from ashre.readiness import check_shop
from ashre.readiness.check import ASSISTANTS
from ashre.stack import InProcessStack

SHOP = "http://kuura.test"
VENDOR = "kuura-knitwear"


@pytest.fixture
async def world(request):
    stack = await InProcessStack.start(clock=FrozenClock(), vendors=[])
    shop_app = create_demo_shop(SHOP, "shopify", agent_ready=request.param)
    stack.mount(SHOP, shop_app)
    operator = Operator(http=stack.http, registry_url=stack.registry_url, mount=stack.mount, clock=stack.clock)
    yield stack, shop_app.state.shop, operator
    await stack.aclose()


async def check(stack):
    return await check_shop(SHOP, http=stack.http, delay=0)


@pytest.mark.parametrize("world", [False], indirect=True)
async def test_as_it_is_the_shop_is_only_partly_visible_to_assistants(world):
    stack, _, _ = world
    rep = await check(stack)
    s = rep.signals
    assert rep.verdict != "Ready" and not rep.early_adopter
    assert s["product_data"] == "none" and s["ucp"] == "none" and s["mcp_servers"] == 0 and s["llms_txt"] is False
    assert s["catalog"] == "none"  # its /products.json exists, but nothing on its pages points there


@pytest.mark.parametrize("world", [True], indirect=True)
async def test_prepared_then_listed_the_shop_is_reachable_from_every_kind_of_agent(world):
    stack, shop, operator = world

    # Stage 2: prepared for assistants. Search assistants can open and understand every product page.
    rep = await check(stack)
    s = rep.signals
    assert rep.verdict == "Ready", rep.to_dict()
    assert s["assistants_blocked"] == [] and set(s["training_blocked"]) == {"GPTBot", "CCBot"}
    assert s["product_data"] == "complete" and s["organization"] is True and s["llms_txt"] is True
    assert s["ucp"] == "none" and s["mcp_servers"] == 0 and not rep.early_adopter  # no agent endpoint yet
    assert set(ASSISTANTS) >= {"OAI-SearchBot", "Claude-SearchBot", "PerplexityBot", "Googlebot", "Bingbot"}

    # Stage 3: listed in ASHRE. The hosted endpoint is then advertised to UCP and MCP clients as well.
    shop.declare(VENDOR)
    result = await operator.onboard(SHOP, ships_to=["FI", "SE"])
    assert result.status == "live", result.verification_error
    shop.connect_agents(result.mcp_endpoint)

    rep = await check(stack)
    s = rep.signals
    assert rep.verdict == "Ready" and rep.early_adopter
    assert s["ucp"] == "valid" and s["ucp_transports"] == ["mcp"] and s["mcp_servers"] == 1

    # ASHRE agents find it in the registry ...
    found = (await stack.http.get(f"{stack.registry_url}/v2/vendors", params={"profile": "catalog", "ships_to": "SE"})).json()
    assert [v["vendor_id"] for v in found["vendors"]] == [VENDOR]
    # ... and a UCP or MCP client that starts from the shop's own well-known files reaches the same endpoint.
    ucp = (await stack.http.get(f"{SHOP}/.well-known/ucp")).json()["ucp"]
    [service] = ucp["services"]["dev.ucp.shopping"]
    card = (await stack.http.get(f"{SHOP}/.well-known/ai-catalog.json")).json()["entries"][0]
    assert service["endpoint"] == card["url"] == result.mcp_endpoint
    client = McpClient(service["endpoint"], stack.http, clock=stack.clock)
    await client.initialize()
    top = (await client.call("search_products", {"query": "merino beanie"}))["results"][0]
    assert top["url"].startswith(f"{SHOP}/products/kuura-merino-beanie")  # the shopper pays in the shop's own checkout
