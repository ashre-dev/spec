"""Paid access over MCP: HTTP 402 challenges, redeem → token, expiry, single use, payer scoping."""

from __future__ import annotations

import pytest

from ashre.mcp import PaymentRequired, ToolError
from ashre.protocol.models import AccessGrant, PaymentChallenge
from ashre.protocol.tools import GATED_TOOLS, TOOL_NAMES


async def rpc(h, method: str, params: dict, headers: dict | None = None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return await h.http.post(h.config.mcp_endpoint, json=body, headers=headers or {})


async def test_initialize_advertises_the_ashre_vendor_extension(h):
    result = await h.mcp().initialize()
    assert result["capabilities"]["experimental"]["ashre"] == {"version": "0.2.0", "vendor_id": h.config.vendor_id}
    assert result["serverInfo"]["name"] == h.config.vendor_id and "catalog_info" in result["instructions"]


async def test_tools_list_exposes_all_ten_tools_with_gating(h):
    client = h.mcp()
    await client.initialize()
    tools = {t["name"]: t for t in await client.list_tools()}
    assert set(tools) == set(TOOL_NAMES) and len(tools) == 10
    for name, tool in tools.items():
        assert tool["_meta"]["ashre/gated"] is (name in GATED_TOOLS)
    assert {n for n, t in tools.items() if not t["_meta"]["ashre/gated"]} == {"catalog_info", "redeem_access",
                                                                              "order_status"}


async def test_gated_tool_without_token_returns_http_402_with_a_payment_challenge(h):
    resp = await rpc(h, "tools/call", {"name": "search_products", "arguments": {"query": "tent"}})
    assert resp.status_code == 402
    error = resp.json()["error"]
    assert error["code"] == -32040 and error["message"] == "Payment Required"
    challenge = PaymentChallenge.model_validate(error["data"])
    assert challenge.vendor_id == h.config.vendor_id and challenge.purpose == "access"
    assert challenge.price == "0.05" and challenge.currency == "EUR"
    assert challenge.pay_to.account_id == h.config.payment.account_id
    # access fees are instant-only (PLAN §4.13.14, R1-09): bank_transfer is accepted for orders, not access
    assert challenge.methods == ["card", "upi"] and challenge.token_ttl_seconds == 3600
    assert challenge.redeem_tool == "redeem_access"


@pytest.mark.parametrize("tool", sorted(GATED_TOOLS))
async def test_every_gated_tool_requires_paid_access(h, tool):
    args = {
        "search_products": {}, "get_product": {"sku": "STOVE-01"}, "list_products": {},
        "catalog_changes": {"since_version": 0}, "reserve": {"quote_id": "qt_x"},
        "create_quote": {"items": [{"sku": "STOVE-01", "quantity": 1}], "ships_to": "FI"},
        "checkout": {"quote_id": "qt_x", "payment_reference": "pi_x", "idempotency_key": "idem-xxxxx",
                     "shipping": {"name": "A", "line1": "B", "city": "C", "postal_code": "1", "country": "FI"}},
    }[tool]
    with pytest.raises(PaymentRequired):
        await h.mcp().call(tool, args)


async def test_catalog_info_and_redeem_access_are_free(h):
    client = h.mcp()
    info = await client.call("catalog_info")
    assert info["vendor_id"] == h.config.vendor_id and info["catalog"]["product_count"] == 14
    assert {"name": "camping", "count": 3} in info["categories"]
    assert info["access"] == {"price": "0.05", "currency": "EUR", "token_ttl_seconds": 3600}
    grant = await client.call("redeem_access", {"payment_reference": h.pay_access().id})
    AccessGrant.model_validate(grant)


async def test_redeem_access_issues_a_bearer_token_bound_to_the_payer(h):
    client = h.mcp()
    grant = await client.call("redeem_access", {"payment_reference": h.pay_access("buyer-7").id})
    assert grant["token_type"] == "Bearer" and grant["access_token"].startswith("at_")
    assert grant["payer_id"] == "buyer-7" and grant["expires_at"] == "2027-01-15T11:00:00.000Z"
    client.access_token = grant["access_token"]
    result = await client.call("search_products", {"query": "tent"})
    assert result["total"] == 2


async def test_expired_token_gets_402_again(h):
    client = h.mcp(await h.token())
    await client.call("search_products", {})
    h.clock.advance(seconds=3600)
    with pytest.raises(PaymentRequired) as exc:
        await client.call("search_products", {})
    assert "expired" in exc.value.challenge.description


async def test_unknown_or_malformed_token_gets_402(h):
    for header in ({"Authorization": "Bearer at_forged"}, {"Authorization": "Basic Zm9vOmJhcg=="}):
        resp = await rpc(h, "tools/call", {"name": "search_products", "arguments": {}}, header)
        assert resp.status_code == 402


async def test_access_payment_reference_redeems_only_once(h):
    ref = h.pay_access().id
    client = h.mcp()
    await client.call("redeem_access", {"payment_reference": ref})
    with pytest.raises(ToolError) as exc:
        await client.call("redeem_access", {"payment_reference": ref})
    assert exc.value.code == "payment_reused"


@pytest.mark.parametrize("kwargs", [{"amount": "0.04"}, {"purpose": "order"}, {"vendor_id": "other-vendor"}])
async def test_redeem_rejects_payments_that_do_not_match_the_access_price(h, kwargs):
    with pytest.raises(ToolError) as exc:
        await h.mcp().call("redeem_access", {"payment_reference": h.pay_access(**kwargs).id})
    assert exc.value.code == "payment_invalid"


async def test_redeem_rejects_non_instant_and_declined_payments(h):
    # access is instant-only (PLAN §4.13.14, R1-09): a bank transfer is the wrong method, not "unsettled"
    with pytest.raises(ToolError) as exc:
        await h.mcp().call("redeem_access", {"payment_reference": h.pay_access(method="bank_transfer").id})
    assert exc.value.code == "payment_invalid" and exc.value.details["mismatched"] == ["method"]
    with pytest.raises(ToolError) as exc:
        await h.mcp().call("redeem_access", {"payment_reference": h.pay_access("buyer-decline").id})
    assert exc.value.code == "payment_failed"


async def test_order_status_is_free_and_authorized_only_by_the_order_token(h):
    order = await h.buy({"STOVE-01": 1}, payer="buyer-1")
    other = await h.buy({"LAMP-01": 1}, payer="buyer-2")
    token = order["order_token"]
    assert isinstance(token, str) and len(token) >= 43  # 32 random bytes, urlsafe
    anonymous = h.mcp()  # no access token: order_status is not gated
    seen = await anonymous.call("order_status", {"order_id": order["order_id"], "order_token": token})
    assert seen["order_id"] == order["order_id"] and seen["status"] == "confirmed"
    for wrong in ("x" * 43, other["order_token"]):
        with pytest.raises(ToolError) as exc:
            await anonymous.call("order_status", {"order_id": order["order_id"], "order_token": wrong})
        assert exc.value.code == "not_found"
    with pytest.raises(ToolError) as exc:
        await anonymous.call("order_status", {"order_id": "ord_000000000000000000000000", "order_token": token})
    assert exc.value.code == "not_found"


async def test_quotes_are_scoped_to_the_tokens_payer_over_mcp(h):
    buyer = h.mcp(await h.token("buyer-1"))
    quote = await buyer.call("create_quote", {"items": [{"sku": "STOVE-01", "quantity": 1}], "ships_to": "FI"})
    stranger = h.mcp(await h.token("buyer-2"))
    with pytest.raises(ToolError) as exc:
        await stranger.call("reserve", {"quote_id": quote["quote_id"]})
    assert exc.value.code == "quote_not_found"
