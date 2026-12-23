"""Regression tests for review R1 (vendor findings), turned from the reviewer's probes.

R1-02 order hijack, R1-03 refund race (threaded), R1-04/05/06 refund policy, R1-09 instant-only access,
R1-10 callback URL policy, R1-16 unit cap, R1-17 stock below holds, R1-28 order tokens never stored.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from ashre.buyer.trust import TrustStore
from ashre.buyer.vendor_session import VendorSession, VendorToolError
from ashre.buyer.wallet import Approval, BuyerWallet, QueryBudget
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import PaymentIntentStatus, PaymentTerms, ProductInput
from ashre.stack import VENDOR_ADMIN_KEY, InProcessStack
from ashre.vendor import VendorConfig
from ashre.vendor.service import AccessContext

from .conftest import ACCOUNT

SHIP = {"name": "Aino Shopper", "line1": "Hameenkatu 1", "city": "Tampere", "postal_code": "33100", "country": "FI"}


async def error_of(coro) -> AshreError:
    with pytest.raises(AshreError) as exc:
        await coro
    return exc.value


# ----------------------------------------------------------------- R1-02: quotes are bound to the access token


def north_vendor() -> VendorConfig:
    products = [ProductInput(sku="NG-HL-300", name="Ridge 300 Headlamp", category="headlamps", price="29.00",
                             currency="EUR", stock=50, tags=["headlamp"])]
    return VendorConfig(
        vendor_id="north-gear", name="North Gear", description="fixture vendor", categories=["headlamps"],
        ships_to=["FI", "SE", "DE"], currency="EUR", base_url="http://north.test",
        payment=PaymentTerms(account_id="acct_north", methods=["card", "bank_transfer"], psp_url="http://psp.test"),
        admin_key=VENDOR_ADMIN_KEY, allow_private_callbacks=True, seed_products=products,
    )


async def test_an_attacker_with_the_victims_payer_id_cannot_check_out_the_victims_paid_quote(clock):
    """probe_hijack_order.py: the attacker knows quote id, payment reference and payer id (all leaked) and
    buys access under the victim's self-asserted payer id. The quote is bound to the victim's token."""
    stack = await InProcessStack.start(clock=clock, vendors=[north_vendor()])
    try:
        trust = TrustStore(stack.registry_url, stack.http, clock=clock)
        record = await trust.get_vendor("north-gear")
        victim_wallet = BuyerWallet(stack.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-aino", clock=clock)
        victim = VendorSession(record, stack.http, clock=clock)
        await victim.connect()
        await victim.ensure_access(victim_wallet)
        signed = await victim.quote([{"sku": "NG-HL-300", "quantity": 1}], "FI")
        payment = await victim_wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=clock))

        mallory = VendorSession(record, stack.http, clock=clock)
        await mallory.connect()
        await mallory.ensure_access(BuyerWallet(stack.wallet(), QueryBudget(limit="0.10"), payer_id="buyer-aino",
                                                clock=clock))
        drop = dict(SHIP, name="Mallory", line1="Drop address 13")
        for attempt in (mallory.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=drop,
                                         idempotency_key="mallory-0001"),
                        mallory.reserve(signed.quote.quote_id)):
            with pytest.raises(VendorToolError) as exc:
                await attempt
            assert exc.value.code == "access_denied"

        placed = await victim.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP)
        assert placed.order.status == "confirmed" and placed.order.shipping_address.name == "Aino Shopper"
        # an identical replay by the attacker (same key and arguments) is refused too
        with pytest.raises(VendorToolError) as exc:
            await mallory.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP)
        assert exc.value.code == "access_denied"
    finally:
        await stack.aclose()


async def test_same_payer_with_a_new_token_must_requote(h):
    old = AccessContext("buyer-1", "", "pi_a", token_hash="a" * 64)
    new = AccessContext("buyer-1", "", "pi_b", token_hash="b" * 64)
    quote = h.quote({"STOVE-01": 1}, payer=old)
    err = await error_of(h.service.checkout(h.checkout_params(quote, h.pay_order(quote).id), new))
    assert err.code == ErrorCode.ACCESS_DENIED
    with pytest.raises(AshreError) as exc:
        h.service.reserve(quote["quote_id"], new)
    assert exc.value.code == ErrorCode.ACCESS_DENIED
    fresh = h.quote({"STOVE-01": 1}, payer=new)
    assert h.service.reserve(fresh["quote_id"], new).status == "held"


# ----------------------------------------------------------------- R1-03: claim before refund (threaded)


def _checkout_in_thread(h, params, caller, results, barrier=None):
    if barrier is not None:
        barrier.wait()
    try:
        results.append(("ok", asyncio.run(h.service.checkout(params, caller))))
    except AshreError as exc:
        results.append((str(exc.code), exc.details))


@pytest.mark.parametrize("round_", range(4))
async def test_concurrent_checkouts_with_one_payment_never_both_confirm_and_refund(make_harness, round_):
    """probe_race.py: the payer holds all stock, pays once, then fires checkouts with and without the
    reservation at the same time. Whatever the interleaving, the payment ends either in exactly one
    confirmed order or refunded, never both."""
    h = make_harness(max_held_share_per_product=1.0)
    quote = h.quote({"STOVE-01": 20}, payer="mallory")
    reservation = h.service.reserve(quote["quote_id"], "mallory")
    payment = h.pay_order(quote, "mallory")
    barrier = threading.Barrier(6)
    results: list = []
    threads = [threading.Thread(target=_checkout_in_thread, args=(
        h, h.checkout_params(quote, payment.id, key=f"race-{round_}-{i:04d}",
                             reservation_id=reservation.reservation_id if i % 2 else None), "mallory", results, barrier))
        for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    confirmed = [r for r in results if r[0] == "ok"]
    status = h.ledger.intents[payment.id].status
    assert len(results) == 6 and len(confirmed) <= 1
    assert not (confirmed and status == PaymentIntentStatus.REFUNDED)
    assert status == (PaymentIntentStatus.SUCCEEDED if confirmed else PaymentIntentStatus.REFUNDED)
    refunded = [r for r in results if r[0] != "ok" and r[1].get("refunded")]
    assert len(refunded) == (0 if confirmed else 1)  # one claim wins; everybody else gets payment_reused


async def test_a_checkout_racing_an_in_flight_refund_is_refused_with_payment_reused(make_harness):
    """Deterministic interleaving: A's refund is held open while B checks out with the reservation."""
    h = make_harness(max_held_share_per_product=1.0)
    quote = h.quote({"STOVE-01": 20}, payer="mallory")
    reservation = h.service.reserve(quote["quote_id"], "mallory")
    payment = h.pay_order(quote, "mallory")
    entered, release = threading.Event(), threading.Event()
    real_refund = h.service.gateway.refund

    async def held_refund(ref):
        entered.set()
        await asyncio.to_thread(release.wait, 10)
        return await real_refund(ref)

    h.service.gateway.refund = held_refund
    results: list = []
    a = threading.Thread(target=_checkout_in_thread,
                         args=(h, h.checkout_params(quote, payment.id, key="race-aaaaaaaa"), "mallory", results))
    a.start()
    assert entered.wait(10)  # A was rejected (own hold blocks it), claimed P, and is refunding
    err = await error_of(h.service.checkout(
        h.checkout_params(quote, payment.id, key="race-bbbbbbbb", reservation_id=reservation.reservation_id),
        "mallory"))
    assert err.code == ErrorCode.PAYMENT_REUSED
    release.set()
    a.join(timeout=10)
    assert results[0][0] == "insufficient_stock" and results[0][1]["refunded"] is True
    assert h.ledger.intents[payment.id].status == PaymentIntentStatus.REFUNDED
    assert h.service.admin_orders(None, 1, 50)["total"] == 0


# ----------------------------------------------------------------- R1-04/05/06: refund policy


async def test_merchant_cancel_of_a_confirmed_order_refunds_the_payment(h):
    order = await h.buy({"STOVE-01": 2})
    resp = await h.admin("POST", f"/admin/orders/{order['order_id']}/status", json={"status": "cancelled"})
    body = resp.json()
    assert body["order"]["status"] == "cancelled" and body["refund"]["refunded"] is True
    assert h.ledger.intents[order["payment_reference"]].status == PaymentIntentStatus.REFUNDED
    assert h.catalog.get_product("STOVE-01").stock == 20
    assert h.service.admin_order(order["order_id"])["refund"]["status"] == "refunded"


async def test_merchant_cancel_of_a_pending_bank_transfer_refunds_it_when_it_settles(h):
    order = await h.buy({"STOVE-01": 1}, method="bank_transfer")
    assert order["status"] == "pending_payment"
    body = (await h.admin("POST", f"/admin/orders/{order['order_id']}/status", json={"status": "cancelled"})).json()
    assert body["refund"]["refund_on_settle"] is True and body["refund"]["refunded"] is False
    h.ledger.settle(order["payment_reference"])
    # processed lazily on order traffic (rate-limited: at most once a minute, with backoff) ...
    h.clock.advance(seconds=121)
    status = await h.service.order_status(order["order_id"], order["order_token"])
    assert status["status"] == "cancelled"
    assert h.ledger.intents[order["payment_reference"]].status == PaymentIntentStatus.REFUNDED
    # ... and by the maintenance endpoint
    out = (await h.admin("POST", "/admin/maintenance/refunds")).json()
    assert out["due"] == 0
    listing = (await h.admin("GET", "/admin/refunds")).json()
    assert [(r["payment_reference"], r["status"], r["reason"]) for r in listing["items"]] == [
        (order["payment_reference"], "refunded", "order_cancelled")]


async def test_a_pending_refund_whose_payment_fails_is_closed_without_moving_money(h):
    order = await h.buy({"STOVE-01": 1}, method="bank_transfer")
    await h.admin("POST", f"/admin/orders/{order['order_id']}/status", json={"status": "cancelled"})
    h.ledger.tamper(order["payment_reference"], status=PaymentIntentStatus.FAILED)
    out = (await h.admin("POST", "/admin/maintenance/refunds")).json()
    assert out["void"] == [order["payment_reference"]] and out["due"] == 0


async def test_payment_invalid_refunds_only_the_callers_own_quote_payments(make_harness):
    h = make_harness(payment=PaymentTerms(account_id=ACCOUNT, methods=["card"]))
    quote = h.quote({"STOVE-01": 1})
    upi = h.pay_order(quote, method="upi")  # probe_vendor.py P12: a method the vendor does not accept
    err = await error_of(h.service.checkout(h.checkout_params(quote, upi.id), "buyer-1"))
    assert err.code == ErrorCode.PAYMENT_INVALID and err.details["mismatched"] == ["method"]
    assert err.details["refunded"] is True and h.ledger.intents[upi.id].status == PaymentIntentStatus.REFUNDED
    # someone else's payment presented by this caller is never refunded (no griefing)
    other = h.quote({"STOVE-01": 1}, payer="buyer-2")
    theirs = h.pay_order(other, "buyer-2", amount="1.00")
    err = await error_of(h.service.checkout(h.checkout_params(quote, theirs.id), "buyer-1"))
    assert err.code == ErrorCode.PAYMENT_INVALID and "refunded" not in err.details
    assert h.ledger.intents[theirs.id].status == PaymentIntentStatus.SUCCEEDED


# ----------------------------------------------------------------- R1-09: access is instant-only


async def test_challenges_list_only_instant_methods_and_bank_transfer_access_is_refused(h):
    assert h.service.payment_challenge()["methods"] == ["card", "upi"]
    err = await error_of(h.service.redeem_access(h.pay_access(method="bank_transfer").id))
    assert err.code == ErrorCode.PAYMENT_INVALID and err.details["mismatched"] == ["method"]


# ----------------------------------------------------------------- R1-10: callback URL policy


@pytest.mark.parametrize("url", ["http://127.1/cb", "http://2130706433/cb", "http://0x7f000001/cb",
                                 "http://0177.0.0.1/cb", "http://[::ffff:7f00:1]/cb"])
async def test_loopback_in_shorthand_spellings_is_refused(h, url):
    quote = h.quote({"STOVE-01": 1})
    order = await h.service.checkout(h.checkout_params(quote, h.pay_order(quote).id, callback_url=url), "buyer-1")
    assert order["callback"]["status"] == "refused" and "not publicly routable" in order["callback"]["reason"]


async def test_host_names_are_resolved_and_checked_at_checkout_and_again_before_delivery(h):
    quote = h.quote({"STOVE-01": 1})
    h.service.url_resolver = lambda host, port: ["10.0.0.7"]  # e.g. *.nip.io pointing inside
    refused = await h.service.checkout(
        h.checkout_params(quote, h.pay_order(quote).id, callback_url="http://rebind.test/cb"), "buyer-1")
    assert refused["status"] == "confirmed" and "non-public" in refused["callback"]["reason"]
    h.service.url_resolver = lambda host, port: ["93.184.216.34"]
    order = await h.buy({"STOVE-01": 1}, callback_url="http://rebind.test/cb")
    h.service.url_resolver = lambda host, port: ["127.0.0.1"]  # DNS rebinding after checkout
    out = (await h.admin("POST", f"/admin/orders/{order['order_id']}/status", json={"status": "packed"})).json()
    assert out["callback"]["attempted"] is True and out["callback"]["delivered"] is False
    assert "non-public" in out["callback"]["error"]


# ----------------------------------------------------------------- R1-16, R1-17


async def test_held_units_are_capped_per_payer(make_harness):
    h = make_harness(max_held_units_per_payer=25, max_held_share_per_product=1.0)
    first = h.quote({"STOVE-01": 15}, payer="griefer")
    h.service.reserve(first["quote_id"], "griefer")
    second = h.quote({"STOVE-01": 5, "SOCK-WOOL-01": 6}, payer="griefer")
    with pytest.raises(AshreError) as exc:
        h.service.reserve(second["quote_id"], "griefer")
    assert exc.value.code == ErrorCode.RATE_LIMITED and exc.value.details["held_units"] == 15
    honest = h.quote({"STOVE-01": 5}, payer="honest")
    assert h.service.reserve(honest["quote_id"], "honest").status == "held"


async def test_stock_below_held_units_needs_force_which_releases_the_newest_holds(make_harness):
    h = make_harness(max_held_share_per_product=1.0)
    a = h.service.reserve(h.quote({"STOVE-01": 12}, payer="a")["quote_id"], "a")
    h.clock.advance(1)
    b = h.service.reserve(h.quote({"STOVE-01": 6}, payer="b")["quote_id"], "b")
    resp = await h.admin("POST", "/admin/products/STOVE-01/stock", json={"stock": 15})
    assert resp.status_code == 409 and resp.json()["error"]["details"]["held"] == 18
    assert (await h.admin("PATCH", "/admin/products/STOVE-01", json={"stock": 10})).status_code == 409
    resp = await h.admin("POST", "/admin/products/STOVE-01/stock", json={"stock": 15, "force": True})
    assert resp.status_code == 200 and resp.json()["stock"] == 15
    assert h.service.get_reservation(b.reservation_id, "b").status == "released"
    assert h.service.get_reservation(a.reservation_id, "a").status == "held"
    assert h.catalog.get_product("STOVE-01").available == 3


# ----------------------------------------------------------------- R1-28: order tokens are never stored


async def test_order_tokens_are_derived_not_stored_and_replays_return_the_same_token(h):
    quote = h.quote({"STOVE-01": 1})
    params = h.checkout_params(quote, h.pay_order(quote).id, key="token-check-1")
    order = await h.service.checkout(params, "buyer-1")
    token = order["order_token"]
    assert len(token) >= 43 and token == h.service.order_token_for(order["order_id"])
    stored = h.service.store.order_get(order["order_id"])["body"]
    assert "order_token" not in stored and token not in json.dumps(stored)
    raw_db = "\n".join(str(tuple(r)) for r in h.service.store.conn.execute("SELECT * FROM orders"))
    assert token not in raw_db
    assert (await h.service.checkout(params, "buyer-1"))["order_token"] == token  # idempotent replay
    assert (await h.service.order_status(order["order_id"], token))["order_id"] == order["order_id"]
    with pytest.raises(AshreError):
        await h.service.order_status(order["order_id"], token[:-1] + ("A" if token[-1] != "A" else "B"))
