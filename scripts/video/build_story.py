"""Record the real messages behind the vendor explainer video (scripts/video/story.json).

Runs the reference network in one process — the Kuura Knitwear demo webshop, the hosted operator, the
registry — and drives the whole story: a merchant onboards their webshop, a shopper's AI agent finds a
product through ASHRE and is sent to the merchant's own product page, then the merchant changes a price
and ASHRE follows. Every message shown in the video is captured here from the wire; long values are
shortened with "…", nothing is invented.

    uv run python scripts/video/build_story.py
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from ashre.mcp import McpClient
from ashre.onboard.demo_shop import create_demo_shop
from ashre.onboard.operator import Operator
from ashre.protocol.clock import FrozenClock
from ashre.stack import InProcessStack

OUT = Path(__file__).resolve().parent / "story.json"
SHOP = "https://kuura-knitwear.example"


def short(v: Any, keep: int = 14) -> Any:
    if isinstance(v, str) and len(v) > keep + 3:
        return v[:keep] + "…"
    return v


async def main() -> None:
    clock = FrozenClock("2027-01-15T10:00:00Z")
    stack = await InProcessStack.start(clock=clock, vendors=[])
    shop_app = create_demo_shop(SHOP, "shopify")
    stack.mount(SHOP, shop_app)
    shop = shop_app.state.shop
    operator = Operator(http=stack.http, registry_url=stack.registry_url, mount=stack.mount, clock=clock,
                        origin_template="https://{vendor_id}.shops.ashre.example")

    wire: list[dict[str, Any]] = []

    async def on_response(resp):  # every HTTP exchange in the network passes here
        await resp.aread()
        req = resp.request
        wire.append({"method": req.method, "url": str(req.url), "status": resp.status_code,
                     "request": req.content.decode() if req.content else "", "response": resp.text})

    stack.http.event_hooks["response"].append(on_response)

    # ---- Act 1: the merchant onboards ----------------------------------------------------------
    shop.declare("kuura-knitwear")  # the ASHRE tag is already in the shop's theme
    wire.clear()
    result = await operator.onboard(SHOP, ships_to=["FI", "SE", "EE"])
    act1 = list(wire)

    def find(rows, method, pattern):
        return next(r for r in rows if r["method"] == method and re.search(pattern, r["url"]))

    products_json = json.loads(find(act1, "GET", r"/products\.json")["response"])["products"][4]
    registration = json.loads(find(act1, "POST", r"/v2/vendors$")["request"])
    challenge = json.loads(find(act1, "POST", r"/challenge$")["response"])
    home = find(act1, "GET", r"kuura-knitwear\.example/$")["response"]
    meta = re.search(r'<meta name="ashre-vendor"[^>]*>', home).group(0)

    # ---- Act 2: a shopper's agent finds a product ----------------------------------------------
    wire.clear()
    found = (await stack.http.get(f"{stack.registry_url}/v2/vendors",
                                  params={"ships_to": "FI", "verified": "true", "q": "knitwear"})).json()
    client = McpClient(result.mcp_endpoint, stack.http, clock=clock)
    await client.initialize()
    search = await client.call("search_products", {"query": "warm merino socks", "ships_to": "FI", "page_size": 3})
    top = search["results"][0]
    page = await stack.http.get(top["url"])

    # ---- Act 3: the merchant changes a price; ASHRE follows ---------------------------------------
    for p in shop.products:
        if p["handle"] == "hiking-socks":
            p["variants"][0]["price"] = "19.00"
    sync = await operator.resync("kuura-knitwear")
    feed = await client.call("catalog_changes", {"since_version": sync["catalog_version"] - 1})
    after = await client.call("get_product", {"sku": top["sku"]})
    await stack.aclose()

    rec = found["vendors"][0]
    story = {
        "meta": {"captured_at": "2027-01-15T10:00:00Z (simulated clock)", "source": "scripts/video/build_story.py",
                 "note": "Kuura Knitwear is a fictional demo shop. Timings measured in-process on the reference "
                         "platform; real networks add latency."},
        "shop": {"name": "Kuura Knitwear", "url": SHOP, "platform": "Shopify-style storefront"},
        "onboard": {
            "request": {"shop_url": SHOP, "ships_to": ["FI", "SE", "EE"]},
            "catalog_sample": {k: products_json[k] for k in ("title", "product_type")} | {
                "variants": [{"id": v["id"], "price": v["price"], "available": v["available"]}
                             for v in products_json["variants"][:2]]},
            "mapped_sample": next(p for p in result.preview["sample"] if "socks" not in p["name"].lower()),
            "registration": {k: registration[k] for k in ("vendor_id", "profile", "homepage", "operator", "mcp_endpoint")},
            "challenge": {"object": challenge["object"], "vendor_id": challenge["vendor_id"],
                          "nonce": short(challenge["nonce"]), "signature": {
                              "alg": challenge["signature"]["alg"], "value": short(challenge["signature"]["value"], 18)}},
            "meta_tag": meta,
            "status": result.status, "timings": result.timings,
        },
        "shopper": {
            "ask": "Warm merino socks for hiking, delivered to Finland.",
            "discover_request": "GET /v2/vendors?ships_to=FI&verified=true&q=knitwear",
            "discovered": {"vendor_id": rec["vendor_id"], "verified": rec["verified"], "profile": rec["manifest"]["profile"],
                           "operator": rec["manifest"]["operator"], "mcp_endpoint": rec["manifest"]["mcp_endpoint"]},
            "search_request": {"name": "search_products",
                               "arguments": {"query": "warm merino socks", "ships_to": "FI", "page_size": 3}},
            "results": [{k: r[k] for k in ("sku", "name", "price", "currency", "in_stock", "url")}
                        for r in search["results"][:3]],
            "answer": f"{top['name']} — €{top['price']} at Kuura Knitwear",
            "landing": {"url": top["url"], "status": page.status_code,
                        "title": re.search(r"<title>([^<]+)</title>", page.text).group(1)},
        },
        "sync": {
            "change": "Hiking merino socks: €24.00 → €19.00 on the webshop",
            "result": {k: sync[k] for k in ("updated", "created", "deprecated", "catalog_version")},
            "event": {k: feed["events"][-1][k] for k in ("type", "sku", "version")} | {
                "changes": feed["events"][-1].get("changes")},
            "agent_sees": {"sku": after["sku"], "price": after["price"], "version": after["version"]},
        },
    }
    OUT.write_text(json.dumps(story, indent=2, ensure_ascii=False) + "\n")
    print(f"wrote {OUT} ({OUT.stat().st_size} bytes); status={result.status} timings={result.timings}")


if __name__ == "__main__":
    asyncio.run(main())
