"""Regenerate ``docs/assets/exchanges.js`` from REAL protocol exchanges.

Runs the whole ASHRE network in one process (``ashre.stack.InProcessStack``: PSP simulator, registry,
Kestrel Outdoor, Voltline Components), drives one purchase and one catalog refresh, records the actual
HTTP and JSON-RPC messages, trims long fields for display and writes them as an ES module the website's
protocol console imports. Nothing on the site's console is hand-written.

    uv run python scripts/build_site_exchanges.py
"""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from typing import Any

from ashre.mcp.client import McpClient, PaymentRequired
from ashre.payments.psp import PspWallet
from ashre.protocol.clock import FrozenClock
from ashre.protocol.models import PayTo
from ashre.stack import InProcessStack

OUT = Path(__file__).resolve().parent.parent / "docs" / "assets" / "exchanges.js"
SHIPPING = {"name": "Aino Shopper", "line1": "Hämeenkatu 1", "city": "Tampere", "postal_code": "33100", "country": "FI"}


def short(value: str, keep: int = 10) -> str:
    return value if len(value) <= keep + 4 else f"{value[:keep]}…"


def pick(obj: dict[str, Any], keys: list[str]) -> dict[str, Any]:
    return {k: obj[k] for k in keys if k in obj}


def rpc_result(response: dict[str, Any]) -> dict[str, Any]:
    return response["result"]["structuredContent"]


def wrap(result: dict[str, Any], id_: int) -> dict[str, Any]:
    """Show a tools/call response the way it travels: JSON-RPC result with structuredContent."""
    return {"jsonrpc": "2.0", "id": id_, "result": {"structuredContent": result, "isError": False}}


def trim_signature(obj: dict[str, Any]) -> None:
    sig = obj.get("signature")
    if isinstance(sig, dict) and "value" in sig:
        sig["value"] = short(sig["value"], 22)


async def capture() -> dict[str, Any]:
    clock = FrozenClock("2027-01-15T10:00:00Z")
    stack = await InProcessStack.start(clock=clock)
    wire: list[Any] = []
    volt = McpClient("http://voltline.test/mcp", stack.http, on_wire=wire.append, clock=clock, redact_wire=False)
    wallet = PspWallet(stack.psp_url, stack.http)

    # 1 · discovery (registry REST)
    disc = (await stack.http.get(f"{stack.registry_url}/v2/vendors", params={"ships_to": "FI", "verified": "true"})).json()
    vendors = []
    for rec in disc["vendors"]:
        m = rec["manifest"]
        vendors.append({
            "vendor_id": rec["vendor_id"], "status": rec["status"], "verified": rec["verified"],
            "manifest": {"name": m["name"], "mcp_endpoint": m["mcp_endpoint"].replace(".test", ".example"),
                         "access": pick(m["access"], ["price", "currency"]),
                         "public_key": {"kty": "OKP", "crv": "Ed25519", "x": short(m["public_key"]["x"], 12),
                                        "kid": m["public_key"]["kid"]}},
            "catalog": pick(rec["catalog"] or {}, ["version", "product_count"]),
        })

    await volt.initialize()
    # 2 · 402 → pay → redeem
    try:
        await volt.call("search_products", {"query": "20000mah power bank"})
    except PaymentRequired:
        pass
    w402 = wire[-1]
    challenge = w402.response["error"]["data"]
    access_pay = await wallet.pay(amount=challenge["price"], currency=challenge["currency"], pay_to=PayTo(**challenge["pay_to"]),
                                  method="card", payer_id="buyer-aino",
                                  metadata={"purpose": "access", "vendor_id": "voltline-components"})
    grant = await volt.call("redeem_access", {"payment_reference": access_pay.id})
    w_redeem = wire[-1]
    volt.access_token = grant["access_token"]

    # 3 · search + signed quote + reserve
    await volt.call("search_products", {"query": "20000mah power bank", "in_stock": True, "page_size": 2})
    w_search = wire[-1]
    quote = await volt.call("create_quote", {"items": [{"sku": "VLT-PB-20000-PD45", "quantity": 1}], "ships_to": "FI"})
    w_quote = wire[-1]
    reservation = await volt.call("reserve", {"quote_id": quote["quote_id"]})
    w_reserve = wire[-1]

    # 4 · pay the vendor directly + checkout → signed receipt
    order_pay = await wallet.pay(amount=quote["total"], currency=quote["currency"], pay_to=PayTo(**quote["pay_to"]),
                                 method="card", payer_id="buyer-aino",
                                 metadata={"purpose": "order", "vendor_id": "voltline-components", "quote_id": quote["quote_id"]})
    await volt.call("checkout", {"quote_id": quote["quote_id"], "reservation_id": reservation["reservation_id"],
                                 "payment_reference": order_pay.id, "shipping": SHIPPING,
                                 "idempotency_key": f"checkout-{quote['quote_id']}"})
    w_checkout = wire[-1]

    # 5 · the merchant refreshes the range; the old SKU is deprecated with a successor
    before = await volt.call("catalog_info")
    refresh = (await stack.admin("voltline-components", "POST", "/admin/scenarios/seasonal-refresh", json={"dry_run": False})).json()
    await volt.call("catalog_changes", {"since_version": before["catalog"]["version"], "limit": 2})
    w_changes = wire[-1]
    await volt.call("get_product", {"sku": "VLT-PB-20000-PD45"})
    w_deprecated = wire[-1]
    successor = await volt.call("get_product", {"sku": rpc_result(w_deprecated.response)["replaced_by"]})
    after = await volt.call("catalog_info")
    await stack.aclose()

    # --------------------------------------------------------------- trim for display
    def req(w: Any) -> dict[str, Any]:
        r = copy.deepcopy(w.request)
        args = r.get("params", {}).get("arguments", {})
        if "payment_reference" in args:
            args["payment_reference"] = short(args["payment_reference"], 8)
        if "quote_id" in args:
            args["quote_id"] = short(args["quote_id"], 9)
        if "reservation_id" in args:
            args["reservation_id"] = short(args["reservation_id"], 10)
        if "idempotency_key" in args:
            args["idempotency_key"] = short(args["idempotency_key"], 18)
        return r

    err402 = copy.deepcopy(w402.response)
    err402["error"]["data"]["pay_to"]["psp_url"] = "https://psp.example"
    err402["error"]["data"].pop("description", None)

    g = pick(rpc_result(w_redeem.response), ["access_token", "token_type", "expires_at", "payer_id"])
    g["access_token"] = short(g["access_token"], 6)

    s = rpc_result(w_search.response)
    search = {"total": s["total"], "catalog_version": s["catalog_version"],
              "results": [pick(p, ["sku", "name", "price", "status", "in_stock", "score"]) for p in s["results"]]}
    for p in search["results"]:
        if isinstance(p.get("score"), float):
            p["score"] = round(p["score"], 2)

    q = copy.deepcopy(rpc_result(w_quote.response))
    q["quote_id"] = short(q["quote_id"], 9)
    q["lines"] = [pick(line, ["sku", "quantity", "unit_price", "line_total", "status"]) for line in q["lines"]]
    q["pay_to"] = pick(q["pay_to"], ["provider", "account_id"])
    trim_signature(q)
    q = pick(q, ["object", "quote_id", "vendor_id", "catalog_version", "lines", "subtotal", "shipping", "total",
                 "currency", "expires_at", "pay_to", "signature"])

    rsv = pick(rpc_result(w_reserve.response), ["reservation_id", "status", "expires_at"])
    rsv["reservation_id"] = short(rsv["reservation_id"], 10)

    o = copy.deepcopy(rpc_result(w_checkout.response))
    receipt = pick(o["receipt"], ["object", "receipt_id", "order_id", "total", "currency", "issued_at", "signature"])
    trim_signature(receipt)
    order = pick(o, ["order_id", "status", "status_sequence", "total", "currency"])
    order["order_token"] = "…redacted…"
    order["receipt"] = receipt

    feed = copy.deepcopy(rpc_result(w_changes.response))
    feed["events"] = [pick(e, ["version", "type", "sku", "changes", "replaced_by"]) for e in feed["events"]]
    feed = pick(feed, ["from_version", "to_version", "current_version", "has_more", "events"])

    dep = pick(rpc_result(w_deprecated.response), ["sku", "name", "status", "price", "replaced_by", "sunset_at",
                                                   "lifecycle_note", "version"])

    demo = {
        "before": {"version": refresh["catalog_before"]["version"], "product_count": refresh["catalog_before"]["product_count"],
                   "digest": short(refresh["catalog_before"]["digest"], 15)},
        "after": {"version": refresh["catalog"]["version"], "product_count": refresh["catalog"]["product_count"],
                  "deprecated": refresh["catalog"]["deprecated_count"], "discontinued": refresh["catalog"]["discontinued_count"],
                  "digest": short(after["catalog"]["digest"], 15)},
        "counts": refresh["counts"],
        "product": pick(dep, ["sku", "name", "price", "replaced_by", "sunset_at", "lifecycle_note"]),
        "successor": pick(successor, ["sku", "name", "price", "status"]),
    }
    return {
        "meta": {"captured_at": "2027-01-15T10:00:00Z (simulated clock)", "source": "scripts/build_site_exchanges.py"},
        "lifecycle_demo": demo,
        "tabs": [
            {"id": "discover", "label": "Discover", "title": "Find verified vendors",
             "text": "The agent asks the registry for vendors that ship to Finland and are verified. Each record carries the "
                     "vendor's MCP endpoint and the public key the agent will check signatures with.",
             "steps": [{"who": "buyer agent → registry", "request": "GET /v2/vendors?ships_to=FI&verified=true",
                        "status": 200, "response": {"count": disc["count"], "vendors": vendors}}]},
            {"id": "access", "label": "Paid access", "title": "HTTP 402, then a token",
             "text": "Catalog tools are paid. Without a token the vendor answers HTTP 402 with a payment challenge; the agent "
                     "checks it against the registry manifest, pays the vendor's account, and redeems the payment for a token.",
             "steps": [{"who": "buyer agent → Voltline", "request": req(w402), "status": 402, "response": err402},
                       {"who": "buyer agent → Voltline", "request": req(w_redeem), "status": 200,
                        "response": wrap(g, w_redeem.request["id"])}]},
            {"id": "quote", "label": "Signed quote", "title": "Search, quote, hold",
             "text": "With access, the agent searches 606 products, asks for a quote, and reserves the stock. The quote is "
                     "signed with the vendor's Ed25519 key and price-locked until it expires.",
             "steps": [{"who": "buyer agent → Voltline", "request": req(w_search), "status": 200,
                        "response": wrap(search, w_search.request["id"])},
                       {"who": "buyer agent → Voltline", "request": req(w_quote), "status": 200,
                        "response": wrap(q, w_quote.request["id"])},
                       {"who": "buyer agent → Voltline", "request": req(w_reserve), "status": 200,
                        "response": wrap(rsv, w_reserve.request["id"])}]},
            {"id": "checkout", "label": "Checkout", "title": "Approved, paid, receipted",
             "text": "After the shopper approves, the agent pays the vendor directly and checks out. The vendor verifies the "
                     "payment with its processor and returns a receipt signed with the same key.",
             "steps": [{"who": "buyer agent → Voltline", "request": req(w_checkout), "status": 200,
                        "response": wrap(order, w_checkout.request["id"])}]},
            {"id": "lifecycle", "label": "Catalog change", "title": "The range changes, the order still resolves",
             "text": f"The merchant runs a seasonal refresh: catalog v{refresh['catalog_before']['version']} → "
                     f"v{refresh['catalog']['version']}, {refresh['counts']['deprecations']} deprecations, "
                     f"{refresh['counts']['additions']} additions. The product the shopper bought now points to its successor.",
             "steps": [{"who": "buyer agent → Voltline", "request": req(w_changes), "status": 200,
                        "response": wrap(feed, w_changes.request["id"])},
                       {"who": "buyer agent → Voltline", "request": req(w_deprecated), "status": 200,
                        "response": wrap(dep, w_deprecated.request["id"])}]},
        ],
    }


def main() -> None:
    data = asyncio.run(capture())
    OUT.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(data, indent=2, ensure_ascii=False)
    OUT.write_text("// Generated by scripts/build_site_exchanges.py from real ASHRE exchanges. Do not edit by hand.\n"
                   f"export default {body};\n", encoding="utf-8")
    print(f"wrote {OUT} ({len(body)} bytes)")


if __name__ == "__main__":
    main()
