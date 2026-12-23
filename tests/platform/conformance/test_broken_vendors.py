"""The kit catches non-conforming vendors: each deliberate break fails its specific check with a useful detail.

Breaks are applied to a running Kestrel (patched service methods or an ASGI wrapper), so everything else
about the vendor stays conforming.
"""

from __future__ import annotations

import hashlib
import secrets
from decimal import Decimal
from typing import Any

from ashre.protocol.clock import utc_iso
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.vendor import lifecycle

from .conftest import KESTREL


def service(network):
    return network.vendors[KESTREL].service


async def test_unsigned_quotes_fail_the_signature_checks(network):
    svc = service(network)
    real = svc.create_quote
    svc.create_quote = lambda p, caller: {k: v for k, v in real(p, caller).items() if k != "signature"}
    report = await network.conformance(KESTREL)
    assert report.status("ASHRE-QT-007") == "fail" and "signature" in report.by_id("ASHRE-QT-007").detail
    assert report.status("ASHRE-SIG-007") == "fail" and "quote" in report.by_id("ASHRE-SIG-007").detail
    assert report.status("ASHRE-MAN-009") == "pass"  # the challenge is still signed


async def test_wrong_quote_arithmetic_fails_qt_004_even_when_properly_signed(network):
    svc = service(network)
    real = svc.create_quote

    def padded(p, caller):
        quote = real(p, caller)
        quote["total"] = f"{Decimal(quote['total']) + Decimal('1.00'):.2f}"
        return svc.keypair.sign(quote)  # valid signature over wrong numbers

    svc.create_quote = padded
    report = await network.conformance(KESTREL)
    detail = report.by_id("ASHRE-QT-004").detail
    assert report.status("ASHRE-QT-004") == "fail" and "total" in detail and "subtotal − discount + shipping" in detail
    assert report.status("ASHRE-QT-007") == "pass"


class InjectBearer:
    """ASGI wrapper that slips a valid access token into every MCP request: gated tools answer 200, not 402."""

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp" and not any(k == b"authorization"
                                                                            for k, _ in scope["headers"]):
            scope = dict(scope, headers=[*scope["headers"], (b"authorization", f"Bearer {self.token}".encode())])
        await self.app(scope, receive, send)


async def test_gated_tools_answering_200_instead_of_402_fail_acc_001(network):
    svc = service(network)
    token = "at_" + secrets.token_urlsafe(32)
    now = network.clock.now()
    svc.store.token_insert(hashlib.sha256(token.encode()).hexdigest(), "free-rider", "pi_free", utc_iso(now),
                           now.timestamp() + 86400, utc_iso(now))
    handle = network.vendors[KESTREL]
    network.transport.mount(handle.origin, InjectBearer(handle.app, token))
    report = await network.conformance(KESTREL, max_get_product=5)
    detail = report.by_id("ASHRE-ACC-001").detail
    assert report.status("ASHRE-ACC-001") == "fail" and "search_products: success" in detail
    assert report.status("ASHRE-MCP-001") == "pass"


async def test_a_malformed_manifest_fails_the_manifest_checks(network):
    svc = service(network)
    real = svc.manifest

    class Doctored:
        def model_dump(self, mode: str | None = None) -> dict[str, Any]:
            body = real().model_dump(mode="json")
            body["verified"] = True
            body["schema_version"] = "0.1.0"
            body["public_key"] = {**body["public_key"], "kid": f"{body['vendor_id']}#0000000000000000"}
            return body

    svc.manifest = lambda: Doctored()
    report = await network.conformance(KESTREL, max_get_product=5)
    assert report.status("ASHRE-MAN-003") == "fail" and "schema_version" in report.by_id("ASHRE-MAN-003").detail
    assert report.status("ASHRE-MAN-004") == "fail" and "kid" in report.by_id("ASHRE-MAN-004").detail
    assert report.status("ASHRE-MAN-005") == "fail" and "verified=True" in report.by_id("ASHRE-MAN-005").detail
    assert report.status("ASHRE-MAN-001") == "pass"


async def test_purchasable_ignoring_stock_fails_tool_013(network):
    """The bug the kit found in the reference vendor (purchasable must also require available > 0)."""
    cat = service(network).catalog
    real = cat.to_product

    def lifecycle_only(row, holds, now):
        product = real(row, holds, now)
        return product.model_copy(update={"purchasable": lifecycle.is_purchasable(row, now)})

    cat.to_product = lifecycle_only
    report = await network.conformance(KESTREL, max_get_product=5)
    assert report.status("ASHRE-TOOL-013") == "fail" and "purchasable" in report.by_id("ASHRE-TOOL-013").detail


async def test_errors_leaking_internals_fail_mcp_016(network):
    cat = service(network).catalog
    real = cat.get_product

    def leaky(sku):
        if sku.startswith("ZZZ"):
            raise AshreError(ErrorCode.NOT_FOUND, 'Traceback (most recent call last): File "/srv/vendor/catalog.py", '
                             "line 42, in get_product", {"sku": sku})
        return real(sku)

    cat.get_product = leaky
    report = await network.conformance(KESTREL, max_get_product=5)
    assert report.status("ASHRE-MCP-016") == "fail" and "get_product" in report.by_id("ASHRE-MCP-016").detail


async def test_a_wrong_change_feed_fails_the_feed_checks(network):
    cat = service(network).catalog
    real = cat.changes

    def off_by_one(since, limit=500):
        feed = real(since, limit)
        return feed.model_copy(update={"has_more": not feed.has_more}) if feed.events else feed

    cat.changes = off_by_one
    report = await network.conformance(KESTREL, max_get_product=5)
    assert report.status("ASHRE-LC-005") == "fail" and "has_more" in report.by_id("ASHRE-LC-005").detail


# ----------------------------------------------------------------- R2-05: probe_conformance.py


async def test_a_vendor_without_token_binding_fails_qt_014(network):
    """The R1-02 hijack: any token of the same (self-asserted) payer may use the quote."""
    svc = service(network)
    real = svc._quote_for

    def payer_only(quote_id, ctx):
        row = svc.store.quote_get(quote_id)
        if row is None or row["payer_id"] != ctx.payer_id:
            return real(quote_id, ctx)
        return row

    svc._quote_for = payer_only
    report = await network.conformance(KESTREL, max_get_product=5)
    assert not report.ok
    assert report.status("ASHRE-QT-014") == "fail" and "access_denied" in report.by_id("ASHRE-QT-014").detail


async def test_a_vendor_that_never_claims_or_refunds_fails_the_refund_checks(network):
    svc = service(network)

    async def keep_money(exc, intent, *, reason, ref_id):
        return exc  # never claims, never refunds (the R1-03/R1-05 behaviour)

    svc._claim_and_refund = keep_money
    report = await network.conformance(KESTREL, max_get_product=5)
    assert report.status("ASHRE-CHK-015") == "fail" and "not refunded" in report.by_id("ASHRE-CHK-015").detail
    assert report.status("ASHRE-CHK-009") == "fail" and "not refunded" in report.by_id("ASHRE-CHK-009").detail


async def test_a_vendor_that_rejects_a_paid_checkout_over_its_callback_url_fails(network):
    svc = service(network)
    real = svc.checkout

    async def strict(p, caller):
        if p.callback_url and await svc.vet_callback_url(p.callback_url):
            raise AshreError(ErrorCode.INVALID_REQUEST, "callback_url refused", {"callback_url": p.callback_url})
        return await real(p, caller)

    svc.checkout = strict
    report = await network.conformance(KESTREL, max_get_product=5)
    assert report.status("ASHRE-CHK-005") == "fail" and "invalid_request" in report.by_id("ASHRE-CHK-005").detail
    assert report.status("ASHRE-CHK-018") != "pass"
