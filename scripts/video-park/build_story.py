"""Record the facts behind the "hand it to your assistant" video (scripts/video-park/src/story.json).

The story: a shopper in a park finds a sweater on Kuura Knitwear's webshop, is not ready to buy, and hands the
wish to their AI assistant ("under €130, before my trip, ask me first"). Days later the shop lowers the price,
ASHRE passes the change on, and the assistant asks the shopper.

This runs that on the reference network: the Kuura Knitwear demo shop is onboarded at listing level 1, the
registry lists the checked shops that deliver to Finland, the shop changes the sweater's price, and the change
arrives through the catalog's change feed. The shop name, product, prices and statuses in the video come
from this run.

    uv run python scripts/video-park/build_story.py
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path

from ashre.mcp import McpClient
from ashre.onboard.demo_shop import create_demo_shop
from ashre.onboard.operator import Operator
from ashre.protocol.clock import FrozenClock
from ashre.stack import InProcessStack

OUT = Path(__file__).resolve().parent / "src" / "story.json"
SHOP = "https://kuura-knitwear.example"
HANDLE, SIZE, NEW_PRICE, BUDGET = "aurora-sweater", "M", "125.00", "130"


async def main() -> None:
    clock = FrozenClock("2027-01-15T10:00:00Z")
    stack = await InProcessStack.start(clock=clock)
    shop_app = create_demo_shop(SHOP, "shopify")
    stack.mount(SHOP, shop_app)
    shop = shop_app.state.shop
    shop.declare("kuura-knitwear")
    operator = Operator(http=stack.http, registry_url=stack.registry_url, mount=stack.mount, clock=clock,
                        origin_template="https://{vendor_id}.shops.ashre.example")
    result = await operator.onboard(SHOP, ships_to=["FI", "SE", "EE"])
    assert result.status == "live", result.verification_error

    # the assistant asks ASHRE for checked shops that deliver to Finland
    found = (await stack.http.get(f"{stack.registry_url}/v2/vendors",
                                  params={"verified": "true", "ships_to": "FI"})).json()["vendors"]
    shops = [{"name": v["manifest"]["name"], "checked": v["verified"], "match": v["vendor_id"] == result.vendor_id}
             for v in found]
    assert any(s["match"] for s in shops)

    client = McpClient(result.mcp_endpoint, stack.http, clock=clock)
    await client.initialize()
    hits = (await client.call("search_products", {"query": "merino sweater", "ships_to": "FI", "page_size": 5}))["results"]
    hit = next(h for h in hits if h["url"].split("/products/")[1].startswith(HANDLE) and SIZE in h["name"])
    before = await client.call("catalog_info", {})

    # days later: the shop lowers the price on its own webshop; ASHRE re-syncs and publishes the change
    product = next(p for p in shop.products if p["handle"] == HANDLE)
    old_price = product["variants"][0]["price"]
    for v in product["variants"]:
        v["price"] = NEW_PRICE
    await operator.resync(result.vendor_id)
    feed = await client.call("catalog_changes", {"since_version": before["catalog"]["version"]})
    change = next(e for e in feed["events"] if e["sku"] == hit["sku"])
    now = await client.call("get_product", {"sku": hit["sku"]})
    assert change["type"] == "product.price_changed" and now["price"] == NEW_PRICE
    assert Decimal(now["price"]) <= Decimal(BUDGET) < Decimal(old_price)
    await stack.aclose()

    story = {
        "meta": {"source": "scripts/video-park/build_story.py",
                 "note": "Kuura Knitwear is a fictional demo shop; names, prices and statuses come from a run of the "
                         "ASHRE reference platform."},
        "shop": {"name": "Kuura Knitwear", "address": SHOP.removeprefix("https://")},
        "product": {"name": product["title"], "size": SIZE, "in_stock": now["in_stock"],
                    "price_before": old_price, "price_after": now["price"], "change": change["type"]},
        "wish": {"what": "Merino sweater", "budget": BUDGET, "by": "February", "ask_first": True,
                 "said": f"I want a sweater like this before my Lapland trip in February. Under €{BUDGET}. "
                         "Ask me before you buy."},
        "shops": shops,
    }
    OUT.write_text(json.dumps(story, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    asyncio.run(main())
