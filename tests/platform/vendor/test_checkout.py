"""Checkout: payment verification, single-use references, idempotency, receipts, async settlement."""

from __future__ import annotations

import pytest

from ashre.protocol.crypto import verify, verify_or_raise
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import Order, PaymentIntentStatus, Receipt


async def checkout_error(h, params, payer="buyer-1") -> AshreError:
    with pytest.raises(AshreError) as exc:
        await h.service.checkout(params, payer)
    return exc.value


async def test_checkout_with_reservation_confirms_and_issues_a_verifiable_receipt(h):
    quote = h.quote({"STOVE-01": 2, "LAMP-01": 1})
    res = h.service.reserve(quote["quote_id"], "buyer-1")
    intent = h.pay_order(quote)
    order = await h.service.checkout(h.checkout_params(quote, intent.id, reservation_id=res.reservation_id), "buyer-1")
    Order.model_validate(order)
    assert order["status"] == "confirmed" and order["order_id"].startswith("ord_")
    assert order["payer_id"] == "buyer-1" and order["quote_id"] == quote["quote_id"]
    assert order["total"] == quote["total"] == "143.90" and order["lines"] == quote["lines"]
    assert order["payment_reference"] == intent.id
    assert [s["status"] for s in order["status_history"]] == ["confirmed"]
    receipt = order["receipt"]
    Receipt.model_validate(receipt)
    assert receipt["receipt_id"].startswith("rcpt_") and receipt["order_id"] == order["order_id"]
    assert receipt["total"] == "143.90" and receipt["shipping_address"]["city"] == "Helsinki"
    assert verify_or_raise(receipt, h.public_jwk, expected_owner=h.config.vendor_id)
    assert h.service.get_reservation(res.reservation_id, "buyer-1").status == "consumed"
    stove = h.catalog.get_product("STOVE-01")
    assert stove.stock == 18 and stove.available == 18


async def test_checkout_without_reservation_decrements_stock(h):
    order = await h.buy({"TENT-3P-01": 2}, reserve=False)
    assert order["status"] == "confirmed"
    assert h.catalog.get_product("TENT-3P-01").stock == 0


async def test_tampered_receipt_fails_verification(h):
    order = await h.buy({"STOVE-01": 1})
    receipt = order["receipt"]
    assert verify(receipt, h.public_jwk) is True
    assert verify({**receipt, "total": "1.00"}, h.public_jwk) is False
    assert verify({**receipt, "payer_id": "mallory"}, h.public_jwk) is False


@pytest.mark.parametrize(
    "overrides, mismatched",
    [
        ({"amount": "1.00"}, "amount"),
        ({"currency": "USD"}, "currency"),
        ({"purpose": "access"}, "purpose"),
        ({"quote_id": "qt_111111111111111111111111"}, "quote_id"),
        ({"vendor_id": "someone-else"}, "vendor_id"),
    ],
)
async def test_checkout_rejects_mismatched_payment_as_payment_invalid(h, overrides, mismatched):
    quote = h.quote({"STOVE-01": 1})
    intent = h.pay_order(quote, **overrides)
    err = await checkout_error(h, h.checkout_params(quote, intent.id))
    assert err.code == ErrorCode.PAYMENT_INVALID and mismatched in err.details["mismatched"]
    assert h.catalog.get_product("STOVE-01").stock == 20  # nothing taken


async def test_checkout_rejects_payment_to_another_destination_as_payment_invalid(h):
    quote = h.quote({"STOVE-01": 1})
    intent = h.pay_order(quote, destination="acct_somebody_else")
    err = await checkout_error(h, h.checkout_params(quote, intent.id))
    assert err.code == ErrorCode.PAYMENT_INVALID  # the account-scoped gateway cannot even see it


async def test_checkout_rejects_unknown_payment_reference(h):
    quote = h.quote({"STOVE-01": 1})
    err = await checkout_error(h, h.checkout_params(quote, "pi_doesnotexist"))
    assert err.code == ErrorCode.PAYMENT_INVALID


async def test_checkout_rejects_a_declined_payment_as_payment_failed(h):
    quote = h.quote({"STOVE-01": 1}, payer="buyer-decline")
    intent = h.pay_order(quote, "buyer-decline")
    assert intent.status == PaymentIntentStatus.FAILED
    err = await checkout_error(h, h.checkout_params(quote, intent.id), "buyer-decline")
    assert err.code == ErrorCode.PAYMENT_FAILED


async def test_checkout_rejects_a_reused_payment_reference(h):
    q1 = h.quote({"STOVE-01": 1})
    intent = h.pay_order(q1)
    await h.service.checkout(h.checkout_params(q1, intent.id), "buyer-1")
    q2 = h.quote({"STOVE-01": 1})
    err = await checkout_error(h, h.checkout_params(q2, intent.id))
    assert err.code == ErrorCode.PAYMENT_REUSED and err.details["used_for"] == "order"


async def test_payment_references_are_single_use_across_access_and_orders(h):
    access = h.pay_access()
    await h.service.redeem_access(access.id)
    quote = h.quote({"STOVE-01": 1})
    err = await checkout_error(h, h.checkout_params(quote, access.id))
    assert err.code == ErrorCode.PAYMENT_REUSED and err.details["used_for"] == "access"
    order_payment = h.pay_order(quote)
    await h.service.checkout(h.checkout_params(quote, order_payment.id), "buyer-1")
    with pytest.raises(AshreError) as exc:
        await h.service.redeem_access(order_payment.id)
    assert exc.value.code == ErrorCode.PAYMENT_REUSED


async def test_idempotent_replay_returns_the_same_order(h):
    quote = h.quote({"STOVE-01": 1})
    params = h.checkout_params(quote, h.pay_order(quote).id, key="idem-replay-1")
    first = await h.service.checkout(params, "buyer-1")
    h.clock.advance(seconds=3600)  # even after the quote expired
    second = await h.service.checkout(params, "buyer-1")
    assert second == first
    assert h.catalog.get_product("STOVE-01").stock == 19  # charged and decremented once


async def test_same_idempotency_key_with_a_different_payload_is_a_conflict(h):
    q1 = h.quote({"STOVE-01": 1})
    await h.service.checkout(h.checkout_params(q1, h.pay_order(q1).id, key="idem-conflict"), "buyer-1")
    q2 = h.quote({"LAMP-01": 1})
    err = await checkout_error(h, h.checkout_params(q2, h.pay_order(q2).id, key="idem-conflict"))
    assert err.code == ErrorCode.IDEMPOTENCY_CONFLICT


async def test_idempotency_keys_are_scoped_per_payer(h):
    q1 = h.quote({"STOVE-01": 1}, payer="buyer-1")
    q2 = h.quote({"STOVE-01": 1}, payer="buyer-2")
    o1 = await h.service.checkout(h.checkout_params(q1, h.pay_order(q1, "buyer-1").id, key="idem-shared"), "buyer-1")
    o2 = await h.service.checkout(h.checkout_params(q2, h.pay_order(q2, "buyer-2").id, key="idem-shared"), "buyer-2")
    assert o1["order_id"] != o2["order_id"]


async def test_bank_transfer_order_is_pending_until_settled_then_confirmed_with_receipt(h):
    quote = h.quote({"STOVE-01": 1})
    intent = h.pay_order(quote, method="bank_transfer")
    assert intent.status == PaymentIntentStatus.PROCESSING
    order = await h.service.checkout(h.checkout_params(quote, intent.id), "buyer-1")
    assert order["status"] == "pending_payment" and order["receipt"] is None
    assert h.catalog.get_product("STOVE-01").stock == 19  # stock is committed to the order
    still = await h.service.order_status(order["order_id"], order["order_token"])
    assert still["status"] == "pending_payment"
    h.clock.advance(hours=4)
    h.ledger.settle(intent.id)
    settled = await h.service.order_status(order["order_id"], order["order_token"])
    assert settled["status"] == "confirmed"
    assert [s["status"] for s in settled["status_history"]] == ["pending_payment", "confirmed"]
    assert verify(settled["receipt"], h.public_jwk) and settled["receipt"]["issued_at"] == "2027-01-15T14:00:00.000Z"
    again = await h.service.order_status(order["order_id"], order["order_token"])
    assert again["receipt"] == settled["receipt"]  # issued once


async def test_pending_order_is_cancelled_and_stock_restored_when_the_payment_fails(h):
    quote = h.quote({"STOVE-01": 2})
    intent = h.pay_order(quote, method="bank_transfer")
    order = await h.service.checkout(h.checkout_params(quote, intent.id), "buyer-1")
    h.ledger.tamper(intent.id, status=PaymentIntentStatus.FAILED, failure_reason="insufficient_funds")
    cancelled = await h.service.order_status(order["order_id"], order["order_token"])
    assert cancelled["status"] == "cancelled" and cancelled["receipt"] is None
    assert h.catalog.get_product("STOVE-01").stock == 20


async def test_an_expired_reservation_falls_back_to_the_no_reservation_path(h):  # rule 18, R2-02
    quote = h.quote({"STOVE-01": 1})
    res = h.service.reserve(quote["quote_id"], "buyer-1")
    h.clock.advance(seconds=601)  # reservation (600 s) gone, quote (900 s) still valid
    order = await h.service.checkout(h.checkout_params(quote, h.pay_order(quote).id, reservation_id=res.reservation_id),
                                     "buyer-1")
    assert order["status"] == "confirmed" and order["total"] == quote["total"]
    assert h.service.get_reservation(res.reservation_id, "buyer-1").status == "expired"


async def test_checkout_rejects_unknown_or_mismatched_reservation(h):
    q1 = h.quote({"STOVE-01": 1})
    q2 = h.quote({"LAMP-01": 1})
    res2 = h.service.reserve(q2["quote_id"], "buyer-1")
    pay = h.pay_order(q1)
    err = await checkout_error(h, h.checkout_params(q1, pay.id, reservation_id="rsv_000000000000000000000000"))
    assert err.code == ErrorCode.RESERVATION_NOT_FOUND
    err = await checkout_error(h, h.checkout_params(q1, pay.id, reservation_id=res2.reservation_id))
    assert err.code == ErrorCode.RESERVATION_NOT_FOUND


async def test_checkout_rejects_a_product_discontinued_after_quoting(h):
    quote = h.quote({"STOVE-01": 1})
    h.catalog.discontinue("STOVE-01")
    err = await checkout_error(h, h.checkout_params(quote, h.pay_order(quote).id))
    assert err.code == ErrorCode.NOT_PURCHASABLE


async def test_checkout_rejects_another_payers_quote(h):
    quote = h.quote({"STOVE-01": 1}, payer="buyer-1")
    err = await checkout_error(h, h.checkout_params(quote, h.pay_order(quote, "buyer-2").id), "buyer-2")
    assert err.code == ErrorCode.QUOTE_NOT_FOUND


async def test_checkout_rejects_a_shipping_country_different_from_the_quote(h):
    quote = h.quote({"STOVE-01": 1}, ships_to="FI")
    intent = h.pay_order(quote)
    err = await checkout_error(h, h.checkout_params(quote, intent.id, country="SE"))
    assert err.code == ErrorCode.SHIPS_TO_UNSUPPORTED
    order = await h.service.checkout(h.checkout_params(quote, intent.id), "buyer-1")  # the payment is still usable
    assert order["status"] == "confirmed"


async def test_a_quote_can_be_ordered_only_once(h):
    quote = h.quote({"STOVE-01": 1})
    await h.service.checkout(h.checkout_params(quote, h.pay_order(quote).id), "buyer-1")
    err = await checkout_error(h, h.checkout_params(quote, h.pay_order(quote).id))
    assert err.code == ErrorCode.CONFLICT


async def test_checkout_stores_the_callback_url(h):
    order = await h.buy({"STOVE-01": 1}, callback_url="http://buyer.test/callbacks")
    view = h.service.admin_order(order["order_id"])
    assert view["callback_url"] == "http://buyer.test/callbacks" and view["callbacks"] == []
