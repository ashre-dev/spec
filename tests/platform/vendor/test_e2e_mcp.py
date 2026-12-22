"""End to end over MCP: a buyer drives the vendor purely through ``ashre.mcp.McpClient``.

catalog_info → HTTP 402 → pay the challenge with an ``InMemoryPaymentLedger`` wallet → redeem →
search → quote (verified with the manifest key) → reserve → pay → checkout → verify the receipt →
order_status with the order token → merchant ships → signed callback.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI, Request

from ashre.mcp import PaymentRequired
from ashre.protocol.crypto import verify_signed
from ashre.protocol.models import (
    AccessGrant,
    CatalogInfo,
    OrderCallback,
    Quote,
    Receipt,
    Reservation,
    SearchResult,
    VendorManifest,
)

from .conftest import ADDRESS


async def test_end_to_end_purchase_over_mcp(h):
    callbacks: list[dict] = []
    buyer_app = FastAPI()

    @buyer_app.post("/callbacks")
    async def receive(request: Request):
        callbacks.append(await request.json())
        return {"ok": True}

    h.transport.mount("http://buyer.test", buyer_app)
    wallet = h.ledger.wallet()
    wire: list = []
    payer = "shopper-aino"

    # discovery: manifest + trust anchor (in production the registry serves this key)
    manifest = VendorManifest.model_validate((await h.http.get("http://vendor.test/.well-known/ashre.json")).json())
    key = manifest.public_key

    client = h.mcp(wire=wire)
    init = await client.initialize()
    assert init["capabilities"]["experimental"]["ashre"]["vendor_id"] == manifest.vendor_id
    info = CatalogInfo.model_validate(await client.call("catalog_info"))
    assert info.catalog.digest == manifest.catalog.digest

    # paid access: 402 → pay exactly what the challenge (and manifest) asks → redeem
    with pytest.raises(PaymentRequired) as exc:
        await client.call("search_products", {"query": "waterproof jacket", "ships_to": "FI"})
    challenge = exc.value.challenge
    assert (challenge.price, challenge.currency, challenge.pay_to.account_id) == (
        manifest.access.price, manifest.access.currency, manifest.payment.account_id)
    access_payment = await wallet.pay(amount=challenge.price, currency=challenge.currency, pay_to=challenge.pay_to,
                                      method="card", payer_id=payer,
                                      metadata={"purpose": "access", "vendor_id": challenge.vendor_id})
    grant = AccessGrant.model_validate(await client.call("redeem_access",
                                                         {"payment_reference": access_payment.id}))
    assert grant.payer_id == payer
    client.access_token = grant.access_token

    # search → quote
    found = SearchResult.model_validate(await client.call("search_products", {
        "query": "waterproof jacket", "ships_to": "FI", "max_price": 200, "in_stock": True}))
    best = found.results[0]
    assert best.sku in {"JKT-SHELL-01", "JKT-SHELL-02"} and float(best.price) <= 200
    raw_quote = await client.call("create_quote", {"items": [{"sku": best.sku, "quantity": 1},
                                                             {"sku": "SOCK-WOOL-01", "quantity": 2}],
                                                   "ships_to": "FI", "buyer_ref": "session-1"})
    quote = verify_signed(raw_quote, Quote, key, expected_owner=manifest.vendor_id)
    assert quote.vendor_id == manifest.vendor_id and quote.pay_to.account_id == manifest.payment.account_id

    # reserve → pay the quote total → checkout
    reservation = Reservation.model_validate(await client.call("reserve", {"quote_id": quote.quote_id}))
    assert reservation.status == "held"
    order_payment = await wallet.pay(amount=quote.total, currency=quote.currency, pay_to=quote.pay_to, method="card",
                                     payer_id=payer, metadata={"purpose": "order", "vendor_id": quote.vendor_id,
                                                               "quote_id": quote.quote_id})
    order = await client.call("checkout", {
        "quote_id": quote.quote_id, "reservation_id": reservation.reservation_id,
        "payment_reference": order_payment.id, "shipping": ADDRESS, "idempotency_key": "session-1-checkout",
        "callback_url": "http://buyer.test/callbacks",
    })
    assert order["status"] == "confirmed" and order["total"] == quote.total
    receipt = verify_signed(order["receipt"], Receipt, key, expected_owner=manifest.vendor_id)
    assert receipt.order_id == order["order_id"] and receipt.payer_id == payer
    assert receipt.payment_reference == order_payment.id and receipt.total == quote.total

    # replaying the same checkout (e.g. after a network blip) returns the same order
    again = await client.call("checkout", {
        "quote_id": quote.quote_id, "reservation_id": reservation.reservation_id,
        "payment_reference": order_payment.id, "shipping": ADDRESS, "idempotency_key": "session-1-checkout",
        "callback_url": "http://buyer.test/callbacks",
    })
    assert again == order

    # order_status is free: a fresh client with only the order token can read it
    status = await h.mcp().call("order_status", {"order_id": order["order_id"], "order_token": order["order_token"]})
    assert status["status"] == "confirmed"

    # merchant ships → signed, sequenced callback reaches the buyer
    shipped = await h.admin("POST", f"/admin/orders/{order['order_id']}/status",
                            json={"status": "shipped", "tracking_number": "JJFI0001"})
    assert shipped.status_code == 200
    (callback,) = callbacks
    verified = verify_signed(callback, OrderCallback, key, expected_owner=manifest.vendor_id)
    assert verified.status == "shipped" and verified.sequence == 2 and verified.tracking_number == "JJFI0001"
    assert order["status_sequence"] == 1

    # the wire log saw the whole agent-to-agent conversation, including the 402
    statuses = [(r.tool, r.http_status) for r in wire if r.method == "tools/call"]
    assert ("search_products", 402) in statuses and ("checkout", 200) in statuses
    assert h.catalog.get_product(best.sku).stock == h.catalog.get_product(best.sku).available
