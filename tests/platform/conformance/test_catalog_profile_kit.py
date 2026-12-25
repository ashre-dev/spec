"""The conformance kit on catalog-profile vendors (listing level 1, v0.3 draft).

Paid-access, quote, checkout, payment, callback and order requirements are reported as not applicable;
the rest of v0.2 still runs, plus ASHRE-CAT-001…006.
"""

from __future__ import annotations

from typing import Any

import pytest

from ashre.conformance import REQUIREMENTS, run_conformance
from ashre.conformance.catalog_profile import CATALOG_REQUIREMENTS, NA_REASON
from ashre.protocol.clock import FrozenClock
from ashre.protocol.models import ProductInput
from ashre.stack import InProcessStack

from ..registry.test_catalog_profile_verification import META, SHOP, catalog_vendor, shop_app


async def run_kit(config, html: str = META) -> Any:
    stack = await InProcessStack.start(clock=FrozenClock(), vendors=[])
    try:
        stack.mount(SHOP, shop_app({"html": html}))
        handle = stack.add_vendor_app(config)
        return await run_conformance(handle.mcp_endpoint, stack.http, clock=stack.clock)
    finally:
        await stack.aclose()


async def test_a_correct_catalog_vendor_passes_with_payment_requirements_not_applicable():
    report = await run_kit(catalog_vendor())
    assert report.ok, report.to_markdown()
    for rid, *_ in CATALOG_REQUIREMENTS:
        assert report.status(rid) == "pass", (rid, report.by_id(rid).detail)
    for rid in ("ASHRE-ACC-001", "ASHRE-QT-001", "ASHRE-CHK-001", "ASHRE-PAY-002", "ASHRE-TOOL-004"):
        assert report.status(rid) == "skip" and report.by_id(rid).detail == NA_REASON, rid
    for rid in ("ASHRE-MAN-001", "ASHRE-MAN-009", "ASHRE-MCP-011", "ASHRE-TOOL-001", "ASHRE-TOOL-012",
                "ASHRE-LC-004", "ASHRE-LC-008"):
        assert report.status(rid) == "pass", (rid, report.by_id(rid).detail)
    assert len(report.results) == len(REQUIREMENTS) + len(CATALOG_REQUIREMENTS)
    assert "ASHRE-CAT-004" in report.to_markdown()


async def test_a_product_without_a_webshop_link_fails_cat_005():
    config = catalog_vendor()
    config.seed_products.append(ProductInput(sku="SHP-2", name="Wool socks", category="hats", price="12.00",
                                             currency="EUR", stock=3))  # no url
    report = await run_kit(config)
    assert not report.ok
    assert report.status("ASHRE-CAT-005") == "fail" and "SHP-2" in report.by_id("ASHRE-CAT-005").detail


async def test_a_missing_meta_tag_is_skipped_not_failed_because_dns_may_carry_the_proof():
    report = await run_kit(catalog_vendor(), html="<html><head></head></html>")
    assert report.status("ASHRE-CAT-004") == "skip" and "DNS TXT" in report.by_id("ASHRE-CAT-004").detail


@pytest.mark.parametrize("vendor_id", ["kestrel-outdoor"])
async def test_checkout_profile_reports_are_unchanged(vendor_id):
    stack = await InProcessStack.start(clock=FrozenClock(), vendors=[vendor_id])
    try:
        report = await run_conformance(stack.vendors[vendor_id].mcp_endpoint, stack.http, clock=stack.clock)
    finally:
        await stack.aclose()
    assert len(report.results) == len(REQUIREMENTS)  # no CAT rows for a checkout-profile vendor
    assert not any(r.id.startswith("ASHRE-CAT") for r in report.results)
