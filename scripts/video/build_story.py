"""Record the facts behind the plain-language explainer video (scripts/video/story.json).

Runs the reference network in one process: the reference vendors, the Kuura Knitwear demo webshop, the
hosted operator and the registry. It then plays the story the video tells:

1. a shop owner adds their webshop to ASHRE and it is checked and listed;
2. a shopper's AI assistant finds a product through ASHRE and is sent to the shop's own page;
3. the owner changes a price and ASHRE's listing follows.

Every shop name, product, price and status shown in the video comes from this run. The video shows no
protocol details; it is meant for people who have never heard of AI agents.

    uv run python scripts/video/build_story.py
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from ashre.mcp import McpClient
from ashre.onboard.demo_shop import create_demo_shop
from ashre.onboard.operator import Operator
from ashre.protocol.clock import FrozenClock
from ashre.stack import InProcessStack

OUT = Path(__file__).resolve().parent / "story.json"
SHOP = "https://kuura-knitwear.example"
COUNTRIES = {"FI": "Finland", "SE": "Sweden", "EE": "Estonia"}
WINDOW = {"kuura-merino-beanie": "beanie", "hiking-socks": "socks", "fell-mittens": "mittens", "aurora-sweater": "sweater"}
ASK = "Warm merino wool socks for hiking, delivered to Finland, please."


def words(slugs: list[str], n: int = 3) -> str:
    return " · ".join(s.replace("-", " ") for s in slugs[:n])


async def main() -> None:
    clock = FrozenClock("2027-01-15T10:00:00Z")
    stack = await InProcessStack.start(clock=clock)  # the reference vendors are already listed
    shop_app = create_demo_shop(SHOP, "shopify")
    stack.mount(SHOP, shop_app)
    shop = shop_app.state.shop
    operator = Operator(http=stack.http, registry_url=stack.registry_url, mount=stack.mount, clock=clock,
                        origin_template="https://{vendor_id}.shops.ashre.example")

    # ---- Part 1: the owner adds the shop; ASHRE copies it, checks it, lists it -------------------
    shop.declare("kuura-knitwear")  # the owner pasted the one line onto the homepage
    result = await operator.onboard(SHOP, ships_to=list(COUNTRIES))
    assert result.status == "live", result.verification_error
    client = McpClient(result.mcp_endpoint, stack.http, clock=clock)
    await client.initialize()

    window = []
    for handle, icon in WINDOW.items():
        p = next(p for p in shop.products if p["handle"] == handle)
        listed = (await client.call("search_products", {"query": p["title"], "page_size": 1}))["results"][0]
        assert listed["name"].startswith(p["title"]) and listed["price"] == p["variants"][0]["price"], listed
        window.append({"name": p["title"], "price": p["variants"][0]["price"], "icon": icon})

    found = (await stack.http.get(f"{stack.registry_url}/v2/vendors", params={"verified": "true"})).json()["vendors"]
    info = await client.call("catalog_info", {})
    directory = [{"name": v["manifest"]["name"], "sells": words(v["manifest"].get("categories") or []),
                  "checked": v["verified"], "new": v["vendor_id"] == result.vendor_id}
                 for v in sorted(found, key=lambda v: v["vendor_id"] == result.vendor_id)]
    assert directory[-1]["new"] and directory[-1]["checked"]
    cats = sorted(info["categories"], key=lambda c: (-c["count"], c["name"]))
    directory[-1]["sells"] = words([c["name"].lower() for c in cats])

    # ---- Part 2: a shopper's assistant finds the shop through ASHRE ------------------------------
    near = (await stack.http.get(f"{stack.registry_url}/v2/vendors",
                                 params={"verified": "true", "ships_to": "FI"})).json()["vendors"]
    assert any(v["vendor_id"] == result.vendor_id for v in near)
    hit = (await client.call("search_products", {"query": "warm merino socks", "ships_to": "FI", "page_size": 3}))["results"][0]
    page = await stack.http.get(hit["url"])
    assert page.status_code == 200

    # ---- Part 3: the owner changes a price; ASHRE follows ----------------------------------------
    sock = next(p for p in shop.products if p["handle"] == "hiking-socks")
    before = sock["variants"][0]["price"]
    sock["variants"][0]["price"] = "19.00"
    await operator.resync(result.vendor_id)
    after = await client.call("get_product", {"sku": hit["sku"]})
    await stack.aclose()

    story = {
        "meta": {"source": "scripts/video/build_story.py",
                 "note": "Kuura Knitwear is a fictional demo shop. Shop names, products, prices and statuses come "
                         "from a run of the ASHRE reference platform."},
        "shop": {"name": directory[-1]["name"],
                 "address": SHOP.removeprefix("https://"), "delivers_to": list(COUNTRIES.values()),
                 "window": window},
        "listing": {"status": result.status, "directory": directory},
        "shopper": {"ask": ASK, "suggestion": {"name": hit["name"], "price": hit["price"], "in_stock": hit["in_stock"],
                                               "shop": directory[-1]["name"],
                                               "page": hit["url"].removeprefix("https://").split("?")[0]}},
        "update": {"name": sock["title"], "before": before, "after": after["price"]},
    }
    OUT.write_text(json.dumps(story, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes)")


if __name__ == "__main__":
    asyncio.run(main())
