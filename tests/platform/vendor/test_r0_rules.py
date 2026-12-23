"""Contract M1.1 / review R0 rules on the vendor (PLAN §4.6, §4.8, §4.13)."""

from __future__ import annotations

from decimal import Decimal

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import ValidationError

from ashre.mcp import ToolError
from ashre.protocol.crypto import verify_or_raise
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import (
    CheckoutParams,
    OrderCallback,
    PaymentIntentStatus,
    PaymentTerms,
    Quote,
    QuoteRejection,
)

from .conftest import ADDRESS, ACCOUNT


async def checkout_error(h, params, payer="buyer-1") -> AshreError:
    with pytest.raises(AshreError) as exc:
        await h.service.checkout(params, payer)
    return exc.value


def receiver(received: list[dict]) -> FastAPI:
    app = FastAPI()

    @app.post("/cb")
    async def cb(request: Request):
        received.append(await request.json())
        return JSONResponse({"ok": True})

    return app


# ----------------------------------------------------------------- §4.13.1 quote arithmetic


async def test_quote_lines_carry_line_discount_and_totals_satisfy_the_invariants(h):
    h.catalog.deprecate("SOCK-WOOL-01", replaced_by="BOTTLE-01")
    for items in ({"WARMER-01": 100, "SOCK-WOOL-01": 11, "STOVE-01": 1}, {"SOCK-WOOL-01": 10}, {"LAMP-01": 1}):
        quote = h.quote(items)
        Quote.model_validate(quote)
        for line in quote["lines"]:
            assert Decimal(line["line_total"]) == line["quantity"] * Decimal(line["unit_price"])
        assert Decimal(quote["subtotal"]) == sum(Decimal(ln["line_total"]) for ln in quote["lines"])
        assert Decimal(quote["discount"]) == sum(Decimal(ln["line_discount"]) for ln in quote["lines"])
        assert Decimal(quote["total"]) == (Decimal(quote["subtotal"]) - Decimal(quote["discount"])
                                           + Decimal(quote["shipping"]))
    lines = {ln["sku"]: ln for ln in h.quote({"WARMER-01": 100, "SOCK-WOOL-01": 11, "STOVE-01": 1})["lines"]}
    assert lines["WARMER-01"]["line_discount"] == "1.20"  # 12 % of 10.00
    assert lines["SOCK-WOOL-01"]["line_discount"] == "8.20"  # 5 % of 163.90 = 8.195 → half-up
    assert lines["STOVE-01"]["line_discount"] == "0.00"
    assert lines["SOCK-WOOL-01"]["replaced_by"] == "BOTTLE-01"
    assert lines["SOCK-WOOL-01"]["sunset_at"] == "2027-02-14T10:00:00.000Z"
    assert lines["STOVE-01"]["replaced_by"] is None and lines["STOVE-01"]["sunset_at"] is None


async def test_quote_rejected_details_are_a_quote_rejection_with_available_for_stock_issues(h):
    with pytest.raises(AshreError) as exc:
        h.quote({"TENT-3P-01": 5, "NOPE-0001": 1})
    rejection = QuoteRejection.model_validate(exc.value.details)
    by_sku = {i.sku: i for i in rejection.lines}
    assert by_sku["TENT-3P-01"].reason == "insufficient_stock" and by_sku["TENT-3P-01"].available == 2
    assert by_sku["NOPE-0001"].reason == "not_found" and by_sku["NOPE-0001"].available is None


# ----------------------------------------------------------------- §4.8 change feed


async def test_change_feed_reports_oldest_retained_version(make_harness):
    from ashre.protocol.models import Policies

    h = make_harness(policies=Policies(feed_retention_events=10))
    feed = h.catalog.changes(10)
    assert feed.oldest_retained_version == 5 and feed.current_version == 14
    assert [e.version for e in feed.events] == [11, 12, 13, 14]
    assert h.catalog.changes(14).resync_required is False  # caught up, nothing missing


async def test_change_feed_of_an_empty_catalog(make_harness):
    h = make_harness(seed_products=None)
    feed = h.catalog.changes(0)
    assert feed.events == [] and feed.resync_required is False
    assert feed.current_version == 0 and feed.oldest_retained_version == 1  # current_version + 1


async def test_catalog_changes_ahead_of_vendor_is_a_tool_error_over_mcp(h):
    client = h.mcp(await h.token())
    with pytest.raises(ToolError) as exc:
        await client.call("catalog_changes", {"since_version": 999})
    assert exc.value.code == "invalid_request"


# ----------------------------------------------------------------- §4.13.3 reservation honour rule


async def test_held_reservation_honours_its_quote_after_the_quote_expires(h):
    quote = h.quote({"STOVE-01": 2})  # expires at +900 s
    h.clock.advance(seconds=800)
    res = h.service.reserve(quote["quote_id"], "buyer-1")  # held until +1400 s
    h.clock.advance(seconds=200)  # quote expired at +900 s, reservation still held
    assert h.service.reserve(quote["quote_id"], "buyer-1").reservation_id == res.reservation_id
    order = await h.service.checkout(
        h.checkout_params(quote, h.pay_order(quote).id, reservation_id=res.reservation_id), "buyer-1")
    assert order["status"] == "confirmed" and order["total"] == quote["total"]


async def test_held_reservation_honours_lines_deprecated_or_discontinued_after_reserving(h):
    quote = h.quote({"STOVE-01": 1, "LAMP-01": 1})
    res = h.service.reserve(quote["quote_id"], "buyer-1")
    h.catalog.discontinue("STOVE-01")
    h.catalog.deprecate("LAMP-01", sunset_at="2027-01-15T10:01:00.000Z")
    h.clock.advance(seconds=120)
    order = await h.service.checkout(
        h.checkout_params(quote, h.pay_order(quote).id, reservation_id=res.reservation_id), "buyer-1")
    assert order["status"] == "confirmed"


# ----------------------------------------------------------------- §4.13.4 refund backstop


async def test_checkout_refunds_a_valid_payment_when_the_quote_expired_without_a_reservation(h):
    quote = h.quote({"STOVE-01": 1})
    intent = h.pay_order(quote)
    h.clock.advance(seconds=900)
    err = await checkout_error(h, h.checkout_params(quote, intent.id))
    assert err.code == ErrorCode.QUOTE_EXPIRED and err.details["refunded"] is True
    assert h.ledger.intents[intent.id].status == PaymentIntentStatus.REFUNDED


async def test_checkout_refunds_when_a_line_was_discontinued_after_quoting(h):
    quote = h.quote({"STOVE-01": 1})
    intent = h.pay_order(quote)
    h.catalog.discontinue("STOVE-01")
    err = await checkout_error(h, h.checkout_params(quote, intent.id))
    assert err.code == ErrorCode.NOT_PURCHASABLE and err.details["refunded"] is True
    assert h.ledger.intents[intent.id].status == PaymentIntentStatus.REFUNDED


async def test_checkout_refunds_when_stock_ran_out_after_quoting(h):
    mine = h.quote({"TENT-3P-01": 2}, payer="buyer-1")
    await h.buy({"TENT-3P-01": 2}, payer="buyer-2")
    intent = h.pay_order(mine)
    err = await checkout_error(h, h.checkout_params(mine, intent.id))
    assert err.code == ErrorCode.INSUFFICIENT_STOCK and err.details["refunded"] is True
    assert h.ledger.intents[intent.id].status == PaymentIntentStatus.REFUNDED


async def test_checkout_refunds_a_second_payment_for_an_already_ordered_quote(h):
    quote = h.quote({"STOVE-01": 1})
    await h.service.checkout(h.checkout_params(quote, h.pay_order(quote).id), "buyer-1")
    second = h.pay_order(quote)
    err = await checkout_error(h, h.checkout_params(quote, second.id))
    assert err.code == ErrorCode.CONFLICT and err.details["refunded"] is True


async def test_processing_payment_rejected_at_checkout_is_refunded_when_it_settles(h):  # R1-05 (was R1-26)
    quote = h.quote({"STOVE-01": 1})
    intent = h.pay_order(quote, method="bank_transfer")
    h.clock.advance(seconds=900)
    err = await checkout_error(h, h.checkout_params(quote, intent.id))
    assert err.code == ErrorCode.QUOTE_EXPIRED
    assert err.details["refunded"] is False and err.details["refund_on_settle"] is True
    assert h.service.store.refund_get(intent.id)["status"] == "on_settle"
    h.ledger.settle(intent.id)
    out = await h.service.process_refunds()
    assert out["refunded"] == [intent.id] and h.ledger.intents[intent.id].status == PaymentIntentStatus.REFUNDED
    again = await checkout_error(h, h.checkout_params(h.quote({"STOVE-01": 1}), intent.id))
    assert again.code == ErrorCode.PAYMENT_REUSED  # the claimed reference can never pay an order


async def test_invalid_payments_for_own_quotes_are_refunded_and_reused_ones_never(h):  # R1-06 (was R1-26)
    quote = h.quote({"STOVE-01": 1})
    wrong = h.pay_order(quote, amount="1.00")
    err = await checkout_error(h, h.checkout_params(quote, wrong.id))
    assert err.code == ErrorCode.PAYMENT_INVALID and err.details["refunded"] is True
    assert h.ledger.intents[wrong.id].status == PaymentIntentStatus.REFUNDED
    paid = h.pay_order(quote)
    await h.service.checkout(h.checkout_params(quote, paid.id), "buyer-1")
    other = h.quote({"STOVE-01": 1})
    err = await checkout_error(h, h.checkout_params(other, paid.id))
    assert err.code == ErrorCode.PAYMENT_REUSED
    assert h.ledger.intents[paid.id].status == PaymentIntentStatus.SUCCEEDED  # the first order stays paid


# ----------------------------------------------------------------- §4.13.5 payer binding and methods


async def test_checkout_requires_the_order_payment_payer_to_match_the_token_payer(h):
    quote = h.quote({"STOVE-01": 1}, payer="buyer-1")
    paid_by_someone_else = h.pay_order(quote, "buyer-2")
    err = await checkout_error(h, h.checkout_params(quote, paid_by_someone_else.id), "buyer-1")
    assert err.code == ErrorCode.PAYMENT_INVALID and "payer_id" in err.details["mismatched"]


async def test_payments_with_a_method_the_vendor_does_not_accept_are_invalid(make_harness):
    h = make_harness(payment=PaymentTerms(account_id=ACCOUNT, methods=["card"]))
    quote = h.quote({"STOVE-01": 1})
    err = await checkout_error(h, h.checkout_params(quote, h.pay_order(quote, method="upi").id))
    assert err.code == ErrorCode.PAYMENT_INVALID and "method" in err.details["mismatched"]
    with pytest.raises(AshreError) as exc:
        await h.service.redeem_access(h.pay_access(method="upi").id)
    assert exc.value.code == ErrorCode.PAYMENT_INVALID and "method" in exc.value.details["mismatched"]


# ----------------------------------------------------------------- §4.13.7 reservation caps


async def test_at_most_five_held_reservations_per_payer(h):
    quotes = [h.quote({"SOCK-WOOL-01": 1}) for _ in range(6)]
    held = [h.service.reserve(q["quote_id"], "buyer-1") for q in quotes[:5]]
    with pytest.raises(AshreError) as exc:
        h.service.reserve(quotes[5]["quote_id"], "buyer-1")
    assert exc.value.code == ErrorCode.RATE_LIMITED
    assert h.service.reserve(quotes[0]["quote_id"], "buyer-1").reservation_id == held[0].reservation_id
    other = h.quote({"SOCK-WOOL-01": 1}, payer="buyer-2")
    h.service.reserve(other["quote_id"], "buyer-2")  # the cap is per payer
    await h.service.checkout(h.checkout_params(quotes[1], h.pay_order(quotes[1]).id,
                                               reservation_id=held[1].reservation_id), "buyer-1")
    assert h.service.reserve(quotes[5]["quote_id"], "buyer-1").status == "held"  # consumed one freed a slot


async def test_reservation_cap_is_configurable(make_harness):
    h = make_harness(max_held_reservations_per_payer=1)
    q1, q2 = h.quote({"STOVE-01": 1}), h.quote({"LAMP-01": 1})
    h.service.reserve(q1["quote_id"], "buyer-1")
    with pytest.raises(AshreError) as exc:
        h.service.reserve(q2["quote_id"], "buyer-1")
    assert exc.value.code == ErrorCode.RATE_LIMITED
    h.clock.advance(seconds=601)
    assert h.service.reserve(q2["quote_id"], "buyer-1").status == "held"


# ----------------------------------------------------------------- §4.13.10 callbacks


async def test_callbacks_carry_event_id_and_the_order_status_sequence(h):
    received: list[dict] = []
    h.transport.mount("http://buyer.test", receiver(received))
    order = await h.buy({"STOVE-01": 1}, callback_url="http://buyer.test/cb")
    assert order["status_sequence"] == 1 == len(order["status_history"])  # checkout status is sequence 1
    for status in ("packed", "shipped", "delivered"):
        out = await h.service.set_order_status(order["order_id"], status)
        assert out["order"]["status_sequence"] == len(out["order"]["status_history"])
    for body in received:
        OrderCallback.model_validate(body)
        assert verify_or_raise(body, h.public_jwk) and body["object"] == "order_callback"
    # the first callback reports the first change after checkout: sequence 2
    assert [(b["status"], b["sequence"]) for b in received] == [("packed", 2), ("shipped", 3), ("delivered", 4)]
    assert len({b["event_id"] for b in received}) == 3 and all(b["event_id"].startswith("evt_") for b in received)
    polled = await h.service.order_status(order["order_id"], order["order_token"])
    assert polled["status_sequence"] == received[-1]["sequence"] == 4  # polling and callbacks share one counter


async def test_payment_settlement_counts_as_a_status_change_and_sends_a_sequenced_callback(h):
    received: list[dict] = []
    h.transport.mount("http://buyer.test", receiver(received))
    quote = h.quote({"STOVE-01": 1})
    intent = h.pay_order(quote, method="bank_transfer")
    order = await h.service.checkout(h.checkout_params(quote, intent.id, callback_url="http://buyer.test/cb"),
                                     "buyer-1")
    assert order["status"] == "pending_payment" and order["status_sequence"] == 1
    h.ledger.settle(intent.id)
    confirmed = await h.service.order_status(order["order_id"], order["order_token"])
    assert confirmed["status"] == "confirmed" and confirmed["status_sequence"] == 2
    await h.service.set_order_status(order["order_id"], "shipped")
    assert [(b["status"], b["sequence"]) for b in received] == [("confirmed", 2), ("shipped", 3)]


async def test_payment_failure_cancels_with_the_next_sequence(h):
    received: list[dict] = []
    h.transport.mount("http://buyer.test", receiver(received))
    quote = h.quote({"STOVE-01": 1})
    intent = h.pay_order(quote, method="bank_transfer")
    order = await h.service.checkout(h.checkout_params(quote, intent.id, callback_url="http://buyer.test/cb"),
                                     "buyer-1")
    h.ledger.tamper(intent.id, status=PaymentIntentStatus.FAILED)
    cancelled = await h.service.order_status(order["order_id"], order["order_token"])
    assert cancelled["status"] == "cancelled" and cancelled["status_sequence"] == 2
    assert [(b["status"], b["sequence"]) for b in received] == [("cancelled", 2)]


@pytest.mark.parametrize("url", [
    "http://localhost/cb", "http://foo.localhost/cb", "http://127.0.0.1/cb", "http://10.0.0.5/cb",
    "http://192.168.1.10:8080/cb", "http://172.16.0.1/cb", "http://169.254.169.254/latest/meta-data",
    "http://[::1]/cb", "http://[::ffff:127.0.0.1]/cb", "http://0.0.0.0/cb", "http://[fe80::1]/cb",
])
async def test_private_or_loopback_callback_urls_are_dropped_and_the_paid_order_still_succeeds(h, url):  # rule 18
    quote = h.quote({"STOVE-01": 1})
    intent = h.pay_order(quote)
    order = await h.service.checkout(h.checkout_params(quote, intent.id, callback_url=url), "buyer-1")
    assert order["status"] == "confirmed" and order["callback"]["status"] == "refused"
    assert "callback_url refused" in order["callback"]["reason"]
    assert h.service.store.order_get(order["order_id"])["callback_url"] is None  # never called back
    out = (await h.admin("POST", f"/admin/orders/{order['order_id']}/status", json={"status": "packed"})).json()
    assert out["callback"]["attempted"] is False


@pytest.mark.parametrize("url", ["ftp://buyer.test/cb", "http://user:secret@buyer.test/cb", "file:///etc/passwd"])
async def test_callback_urls_must_be_http_without_credentials(url):
    with pytest.raises(ValidationError):
        CheckoutParams(quote_id="qt_x", payment_reference="pi_x", shipping=ADDRESS, idempotency_key="idem-00001",
                       callback_url=url)


async def test_private_callbacks_are_allowed_when_configured(make_harness):
    h = make_harness(allow_private_callbacks=True)
    received: list[dict] = []
    h.transport.mount("http://localhost:9000", receiver(received))
    order = await h.buy({"STOVE-01": 1}, callback_url="http://localhost:9000/cb")
    out = await h.service.set_order_status(order["order_id"], "shipped")
    assert out["callback"]["delivered"] is True and received[0]["status"] == "shipped"


async def test_callback_delivery_does_not_follow_redirects(h):
    landed: list[dict] = []
    bouncer = FastAPI()

    @bouncer.post("/cb")
    async def bounce():
        return RedirectResponse("http://elsewhere.test/cb", status_code=307)

    h.transport.mount("http://buyer.test", bouncer)
    h.transport.mount("http://elsewhere.test", receiver(landed))
    order = await h.buy({"STOVE-01": 1}, callback_url="http://buyer.test/cb")
    out = await h.service.set_order_status(order["order_id"], "packed")
    assert out["callback"]["delivered"] is False and out["callback"]["http_status"] == 307
    assert landed == []


async def test_admin_order_views_never_expose_the_order_token(h):
    order = await h.buy({"STOVE-01": 1})
    assert "order_token" not in h.service.admin_order(order["order_id"])
    assert all("order_token" not in o for o in h.service.admin_orders(None, 1, 50)["items"])
    out = await h.service.set_order_status(order["order_id"], "packed")
    assert "order_token" not in out["order"]


# ----------------------------------------------------------------- §4.6 unavailable dependencies


class _DownGateway:
    account_id = ACCOUNT

    async def retrieve(self, payment_reference):
        raise ConnectionError("psp is down")

    async def refund(self, payment_reference):
        raise ConnectionError("psp is down")


async def test_unreachable_payment_processor_is_reported_as_unavailable(h):
    h.service.gateway = _DownGateway()
    with pytest.raises(AshreError) as exc:
        await h.service.redeem_access("pi_whatever")
    assert exc.value.code == ErrorCode.UNAVAILABLE and exc.value.http_status == 503
