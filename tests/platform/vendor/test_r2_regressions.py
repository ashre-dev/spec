"""Regression tests for review R2 (vendor findings), turned from the reviewer's probes.

R2-01/02 rule 18 (a paid checkout never fails on its callback URL or a lapsed reservation), R2-03 rule 19
(unclaimed payments are swept), R2-07 order-token secret, R2-09 per-product hold cap, R2-10 rate-limited
maintenance with backoff, R2-11 callback DNS off the event loop, R2-17 no order id in conflict details.
"""

from __future__ import annotations

import hashlib
import hmac
import threading

import pytest

from ashre.buyer.trust import TrustStore
from ashre.buyer.vendor_session import VendorSession, VendorToolError
from ashre.buyer.wallet import Approval, BuyerWallet, QueryBudget
from ashre.protocol.crypto import KeyPair, b64url_decode, b64url_encode
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import PaymentIntentStatus
from ashre.stack import InProcessStack
from ashre.vendor import create_vendor_app

from .conftest import Harness, fake_resolver, make_config
from .test_r1_regressions import SHIP, north_vendor


async def error_of(coro) -> AshreError:
    with pytest.raises(AshreError) as exc:
        await coro
    return exc.value


async def buyer(stack, payer: str = "shopper-aino"):
    trust = TrustStore(stack.registry_url, stack.http, clock=stack.clock)
    wallet = BuyerWallet(stack.wallet(), QueryBudget(limit="0.50"), payer_id=payer, clock=stack.clock)
    session = VendorSession(await trust.get_vendor("north-gear"), stack.http, clock=stack.clock)
    await session.connect()
    await session.ensure_access(wallet)
    return wallet, session


async def psp_status(stack, payment_id: str) -> PaymentIntentStatus:
    return next(i for i in await stack.psp_admin().list_for("acct_north") if i.id == payment_id).status


# ----------------------------------------------------------------- R2-01: callback URL never fails a paid checkout


async def test_a_production_vendor_accepts_the_paid_order_and_drops_a_local_console_callback(clock):
    """probe_new.py n1: allow_private_callbacks=False, the shopper's console listens on 127.0.0.1."""
    stack = await InProcessStack.start(clock=clock,
                                       vendors=[north_vendor().model_copy(update={"allow_private_callbacks": False})])
    try:
        wallet, session = await buyer(stack)
        signed = await session.quote([{"sku": "NG-HL-300", "quantity": 1}], "FI")
        rsv = await session.reserve(signed.quote.quote_id)
        pay = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=clock))
        placed = await session.checkout(signed.quote.quote_id, payment_reference=pay.id, shipping=SHIP,
                                        reservation_id=rsv.reservation_id,
                                        callback_url="http://127.0.0.1:8000/api/callbacks/orders")
        assert placed.order.status == "confirmed"
        assert placed.raw["callback"]["status"] == "refused" and "127.0.0.1" in placed.raw["callback"]["reason"]
        assert await psp_status(stack, pay.id) == PaymentIntentStatus.SUCCEEDED  # paid and fulfilled
    finally:
        await stack.aclose()


# ----------------------------------------------------------------- R2-02: lapsed reservation after paying


@pytest.mark.parametrize("advance, outcome", [(601, "confirmed"), (1000, "quote_expired")])
async def test_a_reservation_that_lapsed_after_paying_is_honoured_or_refunded(clock, advance, outcome):
    """probe_rsv.py: reserve, pay, let the hold lapse (+601 s: quote live; +1000 s: quote expired too)."""
    stack = await InProcessStack.start(clock=clock, vendors=[north_vendor()])
    try:
        wallet, session = await buyer(stack)
        signed = await session.quote([{"sku": "NG-HL-300", "quantity": 1}], "FI")
        rsv = await session.reserve(signed.quote.quote_id)
        pay = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=clock))
        clock.advance(advance)
        try:
            placed = await session.checkout(signed.quote.quote_id, payment_reference=pay.id, shipping=SHIP,
                                            reservation_id=rsv.reservation_id)
            got = placed.order.status.value
            assert placed.order.total == signed.quote.total  # quoted price still locked
        except VendorToolError as exc:
            got = exc.code
            assert exc.refunded
            assert await psp_status(stack, pay.id) == PaymentIntentStatus.REFUNDED
        assert got == outcome
    finally:
        await stack.aclose()


async def test_a_lapsed_reservation_whose_stock_is_gone_refunds_the_payment(make_harness):
    h = make_harness(max_held_share_per_product=1.0)
    quote = h.quote({"TENT-3P-01": 2})
    res = h.service.reserve(quote["quote_id"], "buyer-1")
    pay = h.pay_order(quote)
    h.clock.advance(seconds=601)
    await h.buy({"TENT-3P-01": 2}, payer="buyer-2")  # someone else takes the stock once the hold lapsed
    err = await error_of(h.service.checkout(h.checkout_params(quote, pay.id, reservation_id=res.reservation_id),
                                            "buyer-1"))
    assert err.code == ErrorCode.INSUFFICIENT_STOCK and err.details["refunded"] is True
    assert h.ledger.intents[pay.id].status == PaymentIntentStatus.REFUNDED


# ----------------------------------------------------------------- R2-03: unclaimed payments are swept


async def test_unclaimed_order_payments_are_refunded_after_the_quote_and_grace_expire(h):
    quote = h.quote({"STOVE-01": 1})
    stranded = h.pay_order(quote)  # paid, then the buyer vanished (crash, lost response, refused checkout)
    used_quote = h.quote({"LAMP-01": 1})
    used = h.pay_order(used_quote)
    await h.service.checkout(h.checkout_params(used_quote, used.id), "buyer-1")
    stranger = h.pay_order(quote, quote_id="qt_" + "f" * 24)  # names a quote this vendor never issued

    out = (await h.admin("POST", "/admin/maintenance/refunds")).json()
    assert out["unclaimed"] == {"supported": True, "refunded": [], "skipped": 2}  # quote still live: hands off
    h.clock.advance(seconds=900 + 600 + 1)  # quote TTL + reservation TTL grace
    out = (await h.admin("POST", "/admin/maintenance/refunds")).json()
    assert sorted(out["unclaimed"]["refunded"]) == sorted([stranded.id, stranger.id])
    assert h.ledger.intents[stranded.id].status == PaymentIntentStatus.REFUNDED
    assert h.ledger.intents[used.id].status == PaymentIntentStatus.SUCCEEDED  # fulfilled orders are untouched
    late = await error_of(h.service.checkout(h.checkout_params(quote, stranded.id), "buyer-1"))
    assert late.code == ErrorCode.PAYMENT_REUSED  # claimed: never both refunded and fulfilled
    assert {r["reason"] for r in h.service.store.refunds_list()} == {"unclaimed_payment"}


async def test_the_sweep_runs_lazily_at_most_once_per_interval(h):
    quote = h.quote({"STOVE-01": 1})
    stranded = h.pay_order(quote)
    calls = {"n": 0}
    real = h.service.gateway.list_payments

    async def counting(**kw):
        calls["n"] += 1
        return await real(**kw)

    h.service.gateway.list_payments = counting
    h.clock.advance(seconds=1600)
    for _ in range(5):  # buyer traffic: only the first call in the interval runs maintenance
        await h.buy({"LAMP-01": 1})
    assert calls["n"] == 1 and h.ledger.intents[stranded.id].status == PaymentIntentStatus.REFUNDED
    h.clock.advance(seconds=61)
    await h.buy({"LAMP-01": 1})
    assert calls["n"] == 2


async def test_the_sweep_is_reachable_through_the_real_psp(clock):
    stack = await InProcessStack.start(clock=clock, vendors=[north_vendor()])
    try:
        wallet, session = await buyer(stack)
        signed = await session.quote([{"sku": "NG-HL-300", "quantity": 1}], "FI")
        pay = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=clock))
        clock.advance(1600)
        out = (await stack.admin("north-gear", "POST", "/admin/maintenance/refunds")).json()
        assert out["unclaimed"]["refunded"] == [pay.id]
        assert await psp_status(stack, pay.id) == PaymentIntentStatus.REFUNDED
    finally:
        await stack.aclose()


# ----------------------------------------------------------------- R2-10: refund retries back off


async def test_failing_refunds_back_off_and_lazy_maintenance_is_rate_limited(h):
    order = await h.buy({"STOVE-01": 1})
    real = h.service.gateway.refund
    attempts = {"n": 0}

    async def down(ref):
        attempts["n"] += 1
        raise AshreError(ErrorCode.UNAVAILABLE, "PSP down")

    h.service.gateway.refund = down
    out = (await h.admin("POST", f"/admin/orders/{order['order_id']}/status", json={"status": "cancelled"})).json()
    assert out["refund"]["refund_pending"] is True and attempts["n"] == 1
    for _ in range(10):  # buyer traffic right after: no refund storm
        await h.service.order_status(order["order_id"], order["order_token"])
    assert attempts["n"] <= 2
    row = h.service.store.refund_get(order["payment_reference"])
    assert row["status"] == "pending" and row["next_attempt_at"] > row["updated_at"]
    h.service.gateway.refund = real
    h.clock.advance(seconds=3600)
    await h.service.order_status(order["order_id"], order["order_token"])
    assert h.ledger.intents[order["payment_reference"]].status == PaymentIntentStatus.REFUNDED


# ----------------------------------------------------------------- R2-07: order tokens


async def test_order_tokens_do_not_derive_from_the_signing_key_and_survive_key_rotation(clock, tmp_path):
    """probe_token.py: with dev keys, the old HMAC-of-the-seed token was computable by anyone."""
    db = str(tmp_path / "v.db")
    h = Harness(make_config(db_path=db), clock)
    order = await h.buy({"STOVE-01": 1})
    seed_key = hmac.new(b64url_decode(KeyPair.deterministic(h.config.vendor_id).seed_b64), b"ashre-order-token-v1",
                        hashlib.sha256).digest()
    forged = b64url_encode(hmac.new(seed_key, order["order_id"].encode(), hashlib.sha256).digest())
    assert forged != order["order_token"]
    with pytest.raises(AshreError):
        await h.service.order_status(order["order_id"], forged)
    await h.close()
    # restart with a different signing key: the persisted order-token secret still validates old tokens
    rotated = make_config(db_path=db, signing_seed_b64=KeyPair.generate("test-outdoor").seed_b64)
    app = create_vendor_app(rotated, clock=clock, gateway=h.ledger.gateway(rotated.payment.account_id))
    again = await app.state.service.order_status(order["order_id"], order["order_token"])
    assert again["order_id"] == order["order_id"]
    app.state.service.close()


async def test_a_configured_order_token_secret_is_used(make_harness):
    secret = b64url_encode(b"k" * 32)
    h = make_harness(order_token_secret=secret)
    order = await h.buy({"STOVE-01": 1})
    expected = b64url_encode(hmac.new(b"k" * 32, order["order_id"].encode(), hashlib.sha256).digest())
    assert order["order_token"] == expected and h.service.store.meta_get("order_token_secret") is None


# ----------------------------------------------------------------- R2-09: per-product hold cap


async def test_one_token_cannot_hold_a_products_whole_stock(make_harness):
    """probe_minor.py: 'griefer' reserving 50 of 50 units with one access token."""
    h = make_harness()
    h.catalog.set_stock("STOVE-01", set_to=50)
    with pytest.raises(AshreError) as exc:
        h.service.reserve(h.quote({"STOVE-01": 50}, payer="griefer")["quote_id"], "griefer")
    assert exc.value.code == ErrorCode.RATE_LIMITED and exc.value.details["lines"][0]["max_held"] == 25
    assert h.service.reserve(h.quote({"STOVE-01": 25}, payer="griefer")["quote_id"], "griefer").status == "held"
    honest = h.quote({"STOVE-01": 1}, payer="honest")
    assert h.service.reserve(honest["quote_id"], "honest").status == "held"
    small = make_harness()  # small orders are always reservable (floor of 10 units)
    assert small.service.reserve(small.quote({"TENT-3P-01": 2})["quote_id"], "buyer-1").status == "held"


# ----------------------------------------------------------------- R2-11, R2-17


async def test_callback_dns_is_resolved_off_the_event_loop(h):
    seen: list[bool] = []

    def resolver(host, port):
        seen.append(threading.current_thread() is threading.main_thread())
        return fake_resolver(host, port)

    h.service.url_resolver = resolver
    assert await h.service.vet_callback_url("http://buyer.test/cb") is None
    assert seen == [False]


async def test_idempotency_conflicts_do_not_reveal_the_order_id(h):
    quote = h.quote({"STOVE-01": 1})
    params = h.checkout_params(quote, h.pay_order(quote).id, key="conflict-key-1")
    order = await h.service.checkout(params, "buyer-1")
    other = params.model_copy(update={"shipping": params.shipping.model_copy(update={"line1": "Elsewhere 2"})})
    err = await error_of(h.service.checkout(other, "buyer-1"))
    assert err.code == ErrorCode.IDEMPOTENCY_CONFLICT and order["order_id"] not in str(err.to_dict())
