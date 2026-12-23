"""Quotes: signatures, totals, discounts, shipping, per-line rejection reasons, price lock, expiry."""

from __future__ import annotations

import pytest

from ashre.protocol.crypto import verify, verify_or_raise
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.mcp import ToolError
from ashre.protocol.models import CreateQuoteParams, Policies, Quote

from .conftest import product


def rejected_lines(h, items, **kw) -> list[dict]:
    with pytest.raises(AshreError) as exc:
        h.quote(items, **kw)
    assert exc.value.code == ErrorCode.QUOTE_REJECTED
    return exc.value.details["lines"]


async def manifest_key(h) -> dict:
    resp = await h.http.get(f"{h.config.base_url}/.well-known/ashre.json")
    return resp.json()["public_key"]


# ----------------------------------------------------------------- signature


async def test_quote_is_signed_and_verifies_with_the_manifest_key(h):
    quote = h.quote({"STOVE-01": 1})
    key = await manifest_key(h)
    assert verify_or_raise(quote, key, expected_owner=h.config.vendor_id) == key["kid"]
    Quote.model_validate(quote)
    assert quote["signature"]["alg"] == "Ed25519"


async def test_tampered_quote_fails_verification(h):
    quote = h.quote({"STOVE-01": 1})
    key = await manifest_key(h)
    assert verify({**quote, "total": "0.01"}, key) is False
    assert verify({**quote, "lines": [{**quote["lines"][0], "unit_price": "1.00"}]}, key) is False


async def test_quote_over_mcp_verifies_after_the_json_round_trip(h):
    client = h.mcp(await h.token())
    quote = await client.call("create_quote", {"items": [{"sku": "STOVE-01", "quantity": 2}], "ships_to": "SE",
                                               "buyer_ref": "cart-42"})
    assert verify(quote, await manifest_key(h)) is True
    assert quote["buyer_ref"] == "cart-42" and quote["ships_to"] == "SE"


# ----------------------------------------------------------------- pricing


async def test_quote_lines_and_totals_use_current_prices(h):
    quote = h.quote({"STOVE-01": 1, "LAMP-01": 2})
    assert quote["vendor_id"] == h.config.vendor_id and quote["currency"] == "EUR"
    assert quote["catalog_version"] == h.catalog.version()
    lines = {ln["sku"]: ln for ln in quote["lines"]}
    assert lines["LAMP-01"] == {"sku": "LAMP-01", "name": "Nordlys Headlamp", "quantity": 2, "unit_price": "39.00",
                                "line_total": "78.00", "line_discount": "0.00", "product_version": 1,
                                "status": "active", "replaced_by": None, "sunset_at": None, "notice": None}
    assert quote["object"] == "quote"
    assert quote["subtotal"] == "127.00" and quote["discount"] == "0.00"
    assert quote["shipping"] == "6.90" and quote["total"] == "133.90"
    assert quote["pay_to"] == {"provider": "ashre-pay-sim", "account_id": h.config.payment.account_id, "psp_url": None}
    assert quote["created_at"] == "2027-01-15T10:00:00.000Z" and quote["expires_at"] == "2027-01-15T10:15:00.000Z"


async def test_volume_discount_applies_the_best_tier_per_line(h):
    q100 = h.quote({"WARMER-01": 100})  # >= 50 → 12 %
    assert q100["subtotal"] == "10.00" and q100["discount"] == "1.20"
    assert q100["shipping"] == "6.90" and q100["total"] == "15.70"
    q11 = h.quote({"SOCK-WOOL-01": 11})  # >= 10 → 5 % of 163.90 = 8.195 → 8.20 (half-up)
    assert q11["subtotal"] == "163.90" and q11["discount"] == "8.20"
    assert q11["shipping"] == "0.00" and q11["total"] == "155.70"
    mixed = h.quote({"SOCK-WOOL-01": 10, "STOVE-01": 1})  # only the 10-unit line is discounted
    assert mixed["subtotal"] == "198.00" and mixed["discount"] == "7.45"
    assert h.quote({"SOCK-WOOL-01": 9})["discount"] == "0.00"


async def test_shipping_uses_flat_rate_country_override_and_free_threshold_after_discount(h):
    assert h.quote({"STOVE-01": 1})["shipping"] == "6.90"
    assert h.quote({"STOVE-01": 1}, ships_to="NO")["shipping"] == "19.90"
    assert h.quote({"JKT-SHELL-01": 1})["shipping"] == "0.00"  # 179.00 >= free_over 150.00
    assert h.quote({"JKT-SHELL-01": 1}, ships_to="NO")["shipping"] == "0.00"
    h.catalog.create_product(product("CANDLE-01", "Camp Candle", "camping", "15.50", 100))
    q = h.quote({"CANDLE-01": 10})  # 155.00 − 5 % (7.75) = 147.25 < 150 → shipping charged
    assert (q["subtotal"], q["discount"], q["shipping"], q["total"]) == ("155.00", "7.75", "6.90", "154.15")


async def test_quote_merges_duplicate_skus_into_one_line(h):
    params = CreateQuoteParams(items=[{"sku": "STOVE-01", "quantity": 1}, {"sku": "STOVE-01", "quantity": 2}],
                               ships_to="FI")
    result = h.service.create_quote(params, "buyer-1")
    assert [(ln["sku"], ln["quantity"]) for ln in result["lines"]] == [("STOVE-01", 3)]


async def test_deprecated_line_carries_a_notice_with_successor_and_sunset(h):
    h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02")
    (line,) = h.quote({"JKT-SHELL-01": 1})["lines"]
    assert line["status"] == "deprecated" and line["product_version"] == 2
    assert line["notice"] == "Deprecated; replaced by JKT-SHELL-02; available until 2027-02-14"


async def test_quote_respects_max_lines_and_max_quantity_per_line(make_harness):
    h = make_harness(policies=Policies(max_quote_lines=2, max_quantity_per_line=5))
    with pytest.raises(AshreError) as exc:
        h.quote({"STOVE-01": 1, "LAMP-01": 1, "BOTTLE-01": 1})
    assert exc.value.code == ErrorCode.INVALID_REQUEST and exc.value.details["max_quote_lines"] == 2
    (issue,) = rejected_lines(h, {"STOVE-01": 6, "LAMP-01": 5})
    assert issue["sku"] == "STOVE-01" and issue["reason"] == "quantity_limit" and issue["alternatives"] == []
    assert h.quote({"STOVE-01": 5, "LAMP-01": 5})["subtotal"] == "440.00"


# ----------------------------------------------------------------- rejections


async def test_quote_rejects_unknown_sku_with_reason_not_found(h):
    (issue,) = rejected_lines(h, {"NOPE-0001": 1, "STOVE-01": 1})
    assert issue["sku"] == "NOPE-0001" and issue["reason"] == "not_found"
    assert issue["replaced_by"] is None and issue["alternatives"] == []


async def test_quote_rejects_discontinued_with_successor_hint_and_alternatives(h):
    h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02")
    h.catalog.discontinue("JKT-SHELL-01")
    (issue,) = rejected_lines(h, {"JKT-SHELL-01": 1})
    assert issue["reason"] == "not_purchasable" and "discontinued" in issue["message"]
    assert issue["replaced_by"] == "JKT-SHELL-02"
    # same category, active, in stock, ships to FI; never the product itself, its successor or out-of-stock items
    assert set(issue["alternatives"]) == {"JKT-DOWN-01", "JKT-FLEECE-01"}


async def test_quote_alternatives_are_ranked_by_relevance_and_capped_at_three(h):
    for i in range(4):
        h.catalog.create_product(product(f"TENT-ALT-{i}", f"Lynx {i + 4}-Person Tent", "camping", "399.00", 5,
                                         tags=["tent"]))
    h.catalog.discontinue("TENT-2P-01")
    (issue,) = rejected_lines(h, {"TENT-2P-01": 1})
    assert len(issue["alternatives"]) == 3
    assert "STOVE-01" not in issue["alternatives"]  # same category but less relevant than the other tents
    assert all(a.startswith("TENT-") for a in issue["alternatives"])


async def test_quote_rejects_deprecated_product_past_sunset_as_not_purchasable(h):
    h.catalog.deprecate("STOVE-01", sunset_at="2027-01-15T12:00:00Z")
    assert h.quote({"STOVE-01": 1})["lines"][0]["status"] == "deprecated"
    h.clock.advance(hours=2)
    (issue,) = rejected_lines(h, {"STOVE-01": 1})
    assert issue["reason"] == "not_purchasable" and "sunset" in issue["message"]


async def test_quote_rejects_insufficient_stock_and_reports_availability(h):
    (issue,) = rejected_lines(h, {"TENT-3P-01": 3})
    assert issue["reason"] == "insufficient_stock" and issue["available"] == 2 and issue["requested"] == 3
    (issue,) = rejected_lines(h, {"JKT-RAIN-01": 1})
    assert issue["reason"] == "insufficient_stock" and issue["available"] == 0
    # the waterproof shells share the most terms with "Drizzle Packable Rain Jacket" + tags
    assert issue["alternatives"][:2] == ["JKT-SHELL-01", "JKT-SHELL-02"] and len(issue["alternatives"]) == 3


async def test_quote_rejects_unsupported_destination(h):
    (issue,) = rejected_lines(h, {"TENT-2P-01": 1}, ships_to="NO")
    assert issue["reason"] == "ships_to_unsupported" and "NO" in issue["message"]
    assert issue["alternatives"] == ["TENT-3P-01", "STOVE-01"]  # ship to NO; the other tent ranks first
    # a country the vendor does not ship to at all is a request-level error (spec §10.1 [ASHRE-QT-001])
    with pytest.raises(AshreError) as exc:
        h.quote({"STOVE-01": 1}, ships_to="DE")
    assert exc.value.code == ErrorCode.SHIPS_TO_UNSUPPORTED and exc.value.details["ships_to"] == "DE"


async def test_quote_reports_every_bad_line_at_once_in_request_order(h):
    h.catalog.discontinue("JKT-DOWN-01")
    lines = rejected_lines(h, {"STOVE-01": 1, "NOPE-0001": 1, "JKT-DOWN-01": 1, "TENT-3P-01": 9, "TENT-2P-01": 1},
                           ships_to="NO")
    assert [(ln["sku"], ln["reason"]) for ln in lines] == [
        ("NOPE-0001", "not_found"), ("JKT-DOWN-01", "not_purchasable"), ("TENT-3P-01", "insufficient_stock"),
        ("TENT-2P-01", "ships_to_unsupported"),
    ]


async def test_rejection_over_mcp_is_a_tool_error_with_line_details(h):
    client = h.mcp(await h.token())
    with pytest.raises(ToolError) as exc:
        await client.call("create_quote", {"items": [{"sku": "NOPE-0001", "quantity": 1}], "ships_to": "FI"})
    assert exc.value.code == "quote_rejected" and exc.value.details["lines"][0]["reason"] == "not_found"


# ----------------------------------------------------------------- price lock & expiry


async def test_price_lock_honours_quoted_price_after_catalog_price_change(h):
    quote = h.quote({"JKT-FLEECE-01": 1})
    assert quote["total"] == "85.90"
    h.catalog.update_product("JKT-FLEECE-01", {"price": "99.00"})
    h.clock.advance(seconds=600)
    order = await h.service.checkout(h.checkout_params(quote, h.pay_order(quote).id), "buyer-1")
    assert order["status"] == "confirmed" and order["total"] == "85.90"
    assert order["lines"][0]["unit_price"] == "79.00" and order["receipt"]["lines"][0]["unit_price"] == "79.00"


async def test_quote_expires_after_ttl_and_a_requote_uses_the_new_price(h):
    quote = h.quote({"JKT-FLEECE-01": 1})
    h.catalog.update_product("JKT-FLEECE-01", {"price": "99.00"})
    h.clock.advance(seconds=h.config.policies.quote_ttl_seconds)
    with pytest.raises(AshreError) as exc:
        h.service.reserve(quote["quote_id"], "buyer-1")
    assert exc.value.code == ErrorCode.QUOTE_EXPIRED
    with pytest.raises(AshreError) as exc:
        await h.service.checkout(h.checkout_params(quote, h.pay_order(quote).id), "buyer-1")
    assert exc.value.code == ErrorCode.QUOTE_EXPIRED
    fresh = h.quote({"JKT-FLEECE-01": 1})
    assert fresh["lines"][0]["unit_price"] == "99.00" and fresh["total"] == "105.90"
