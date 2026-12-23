"""Vendor session: connect, HTTP 402 → pay → redeem → retry, token expiry, errors, commerce flow."""

from decimal import Decimal

import pytest

from ashre.buyer.intent import parse_intent
from ashre.buyer.vendor_session import (
    AccessError,
    ChallengeMismatch,
    QuoteRejected,
    VendorProtocolError,
    VendorSession,
    VendorToolError,
    VendorUnavailable,
)
from ashre.buyer.wallet import Approval, BudgetExceeded, BuyerWallet, PaymentFailed, QueryBudget
from ashre.mcp import PaymentRequired
from ashre.protocol import models as m
from ashre.protocol.crypto import verify

from .fakes import FakeVendor, seed_outdoor

SHIP = m.ShippingAddress(name="Aino Virtanen", line1="Mannerheimintie 1", city="Helsinki", postal_code="00100",
                         country="FI")


@pytest.fixture
def wire():
    return []


@pytest.fixture
def session(net, kestrel, clock, wire):
    return VendorSession(kestrel.record(), net.http, clock=clock, on_wire=wire.append)


async def test_connect_initializes_and_reads_free_catalog_info(session, kestrel, wire):
    info = await session.connect()
    assert info.vendor_id == "kestrel-outdoor" and info.catalog.digest == kestrel.digest()
    assert info.access.price == "0.05"
    assert [w.method for w in wire] == ["initialize", "tools/call"]
    assert session.currency == "EUR" and kestrel.calls["catalog_info"] == 1


async def test_connect_rejects_an_endpoint_that_is_another_vendor(net, kestrel, voltline, clock):
    record = kestrel.record()
    impostor = record.model_copy(update={"vendor_id": "voltline-components"})
    impostor = impostor.model_copy(update={"manifest": voltline.manifest(mcp_endpoint=kestrel.mcp_endpoint)})
    session = VendorSession(impostor, net.http, clock=clock)
    with pytest.raises(VendorProtocolError, match="identifies as 'kestrel-outdoor'"):
        await session.connect()


async def test_gated_call_without_access_raises_payment_required_with_challenge(session):
    await session.connect()
    with pytest.raises(PaymentRequired) as exc:
        await session.search(parse_intent("jacket"))
    assert exc.value.challenge.price == "0.05" and exc.value.challenge.vendor_id == "kestrel-outdoor"


async def test_ensure_access_pays_402_redeems_and_unlocks_gated_tools(session, kestrel, wallet, ledger, wire):
    seen = []
    session.on_access = seen.append
    await session.connect()
    outcome = await session.ensure_access(wallet)
    assert outcome.status == "paid" and outcome.paid and not outcome.reacquired
    assert outcome.challenge.price == "0.05"
    assert outcome.payment.metadata == {"purpose": "access", "vendor_id": "kestrel-outdoor"}
    assert outcome.grant.payer_id == "shopper-1"
    assert seen == [outcome] and session.has_valid_access()
    assert wallet.access_spent == Decimal("0.05")
    assert kestrel.calls["redeem_access"] == 1
    assert 402 in [w.http_status for w in wire]

    result = await session.search(parse_intent("waterproof jacket under €200, ship to Finland"))
    skus = [r.sku for r in result.results]
    assert skus[0] == "KST-JKT-001" and "KST-JKT-003" not in skus  # 003 is over budget at the vendor
    call = [w for w in wire if w.tool == "search_products"][-1]
    assert call.request["params"]["arguments"] == {"query": "waterproof jacket", "max_price": "200.00",
                                                   "ships_to": "FI", "in_stock": True, "page_size": 20}

    again = await session.ensure_access(wallet)
    assert again.status == "already_granted" and len(ledger.intents) == 1


async def test_ensure_access_with_a_caught_challenge(session, wallet):
    await session.connect()
    try:
        await session.search({"query": "boots"})
    except PaymentRequired as pr:
        outcome = await session.ensure_access(wallet, challenge=pr.challenge)
    assert outcome.status == "paid"
    assert (await session.search({"query": "boots"})).total == 1


async def test_expired_token_reacquires_access_once_and_retries(net, clock, ledger, wallet):
    vendor = seed_outdoor(FakeVendor("kestrel-outdoor", clock=clock, ledger=ledger, token_ttl=120))
    net.transport.mount(vendor.origin, vendor.app)
    outcomes = []
    session = VendorSession(vendor.record(), net.http, clock=clock, on_access=outcomes.append)
    await session.connect()
    await session.ensure_access(wallet)
    clock.advance(121)
    assert not session.has_valid_access()
    product = await session.get_product("KST-BT-001")
    assert product.name == "Trail Hiking Boots"
    assert [o.status for o in outcomes] == ["paid", "paid"] and outcomes[1].reacquired
    assert len(ledger.intents) == 2 and wallet.access_spent == Decimal("0.10")


async def test_reacquire_happens_only_once_per_call(session, kestrel, wallet, ledger):
    await session.connect()
    await session.ensure_access(wallet)
    kestrel.reject_tokens = True  # broken vendor: 402 forever
    with pytest.raises(PaymentRequired):
        await session.get_product("KST-BT-001")
    assert len(ledger.intents) == 2  # initial access + exactly one re-acquire


async def test_budget_exhaustion_is_reported_and_nothing_is_redeemed(net, kestrel, ledger, clock):
    poor = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.01"), payer_id="shopper-1", clock=clock)
    outcomes = []
    session = VendorSession(kestrel.record(), net.http, clock=clock, on_access=outcomes.append)
    await session.connect()
    with pytest.raises(BudgetExceeded):
        await session.ensure_access(poor)
    assert [o.status for o in outcomes] == ["refused"] and outcomes[0].challenge.price == "0.05"
    assert "exceeds the remaining query budget" in outcomes[0].error
    assert ledger.intents == {} and kestrel.calls["redeem_access"] == 0


@pytest.mark.parametrize("vendor_price,manifest,reason", [
    ("5.00", dict(access=m.AccessTerms(price="0.05", currency="EUR")), "price 5.00 differs from the manifest's 0.05"),
    ("0.01", dict(access=m.AccessTerms(price="0.05", currency="EUR")), "price 0.01 differs"),  # equality, not "≤"
    ("0.05", dict(payment=m.PaymentTerms(account_id="acct_registered_elsewhere")),
     "the manifest says 'acct_registered_elsewhere'"),
])
async def test_402_challenge_must_equal_the_registry_manifest_terms(net, kestrel, wallet, ledger, clock,
                                                                   vendor_price, manifest, reason):
    """PLAN §4.13.9: pay only if price, currency and pay_to.account_id equal the registry manifest."""
    kestrel.access_price = vendor_price
    outcomes = []
    session = VendorSession(kestrel.record(**manifest), net.http, clock=clock, on_access=outcomes.append)
    await session.connect()
    with pytest.raises(ChallengeMismatch) as exc:
        await session.ensure_access(wallet)
    assert reason in exc.value.reason and isinstance(exc.value, VendorProtocolError)
    assert [o.status for o in outcomes] == ["refused"] and reason in outcomes[0].error
    assert ledger.intents == {} and kestrel.calls["redeem_access"] == 0


async def test_402_challenge_in_another_currency_is_refused(net, kestrel, wallet, clock):
    session = VendorSession(kestrel.record(), net.http, clock=clock)
    challenge = m.PaymentChallenge.model_validate(dict(kestrel.challenge(), currency="USD"))
    assert "currency USD differs" in session.challenge_mismatch(challenge)
    assert session.challenge_mismatch(m.PaymentChallenge.model_validate(kestrel.challenge())) is None
    other = m.PaymentChallenge.model_validate(dict(kestrel.challenge(), vendor_id="voltline-components"))
    assert "names vendor" in session.challenge_mismatch(other)


async def test_without_a_registry_manifest_the_session_never_pays(net, kestrel, wallet, ledger, clock):
    session = VendorSession({"vendor_id": "kestrel-outdoor", "mcp_endpoint": kestrel.mcp_endpoint}, net.http, clock=clock)
    await session.connect()  # free tools still work
    with pytest.raises(ChallengeMismatch, match="no registry-served manifest"):
        await session.ensure_access(wallet)
    assert ledger.intents == {}


async def test_r2_03_a_token_about_to_expire_is_renewed_before_a_purchase(session, wallet, clock, kestrel):
    await session.connect()
    first = await session.ensure_access(wallet)
    clock.advance(3500)  # 100 s left of a 3600 s token
    assert session.has_valid_access() and not session.has_valid_access(120)
    assert (await session.ensure_access(wallet)).status == "already_granted"
    renewed = await session.ensure_access(wallet, renew_margin_seconds=120)
    assert renewed.paid and renewed.grant.access_token != first.grant.access_token
    assert session.client.access_token == renewed.grant.access_token


async def test_r2_03_a_failed_renewal_keeps_the_still_valid_token(session, wallet, clock):
    from ashre.buyer.wallet import BudgetExceeded

    await session.connect()
    first = await session.ensure_access(wallet)
    wallet.budget = QueryBudget(limit="0.05")  # nothing left for a second fee
    clock.advance(3500)
    with pytest.raises(BudgetExceeded):
        await session.ensure_access(wallet, renew_margin_seconds=120)
    assert session.client.access_token == first.grant.access_token


async def test_r2_04_stray_exceptions_from_a_reply_become_protocol_errors(session, monkeypatch):
    async def broken(tool, arguments=None):
        raise KeyError("structuredContent")

    monkeypatch.setattr(session.client, "call", broken)
    with pytest.raises(VendorProtocolError, match="malformed reply"):
        await session.search({"query": "jacket"})


async def test_a_bank_transfer_wallet_still_pays_access_instantly_by_card(net, kestrel, ledger, clock):
    """R1-09 (PLAN §4.13.14): access is never paid by bank transfer, whatever the order method."""
    bank = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50"), payer_id="shopper-1", method="bank_transfer",
                       clock=clock)
    session = VendorSession(kestrel.record(), net.http, clock=clock)
    await session.connect()
    outcome = await session.ensure_access(bank)
    assert outcome.paid and outcome.payment.method == "card"
    assert outcome.payment.status == m.PaymentIntentStatus.SUCCEEDED
    assert all(i.method != "bank_transfer" for i in ledger.intents.values())


async def test_paid_but_unredeemable_access_raises_access_error_with_the_payment(net, kestrel, ledger, clock, wallet):
    from .tamper import ToolTamper

    net.transport.mount(kestrel.origin, ToolTamper(kestrel.app, tool="redeem_access",
                                                   fail={"code": "payment_not_settled", "message": "not settled"}))
    session = VendorSession(kestrel.record(), net.http, clock=clock)
    await session.connect()
    with pytest.raises(AccessError) as exc:
        await session.ensure_access(wallet)
    assert exc.value.payment is not None and exc.value.payment.status == m.PaymentIntentStatus.SUCCEEDED
    assert isinstance(exc.value.cause, VendorToolError) and exc.value.cause.code == "payment_not_settled"


async def test_transport_error_surfaces_as_vendor_unavailable(net, kestrel, session, wallet, wire):
    await session.connect()
    await session.ensure_access(wallet)
    net.transport.unmount(kestrel.origin)
    with pytest.raises(VendorUnavailable) as exc:
        await session.search({"query": "jacket"})
    assert exc.value.vendor_id == "kestrel-outdoor"
    assert wire[-1].error and wire[-1].http_status is None
    fresh = VendorSession(kestrel.record(), net.http, clock=session.clock)
    with pytest.raises(VendorUnavailable):
        await fresh.connect()


async def test_business_errors_map_to_vendor_tool_error(session, wallet):
    await session.connect()
    await session.ensure_access(wallet)
    with pytest.raises(VendorToolError) as exc:
        await session.get_product("NOPE-404")
    assert exc.value.code == "not_found" and exc.value.tool == "get_product"
    with pytest.raises(QuoteRejected) as exc:
        await session.quote([{"sku": "KST-JKT-001", "quantity": 99}], "FI")
    assert exc.value.code == "quote_rejected" and isinstance(exc.value, VendorToolError)
    issue = exc.value.rejection.lines[0]
    assert (issue.sku, issue.reason, issue.available) == ("KST-JKT-001", m.QuoteIssueReason.INSUFFICIENT_STOCK, 5)


async def test_quote_rejection_offers_successor_and_alternatives(session, kestrel, wallet):
    """M1.1 point 6: QuoteRejection {lines: [QuoteLineIssue {..., replaced_by, alternatives}]}."""
    kestrel.discontinue("KST-JKT-002", replaced_by="KST-JKT-003")
    await session.connect()
    await session.ensure_access(wallet)
    with pytest.raises(QuoteRejected) as exc:
        await session.quote([{"sku": "KST-JKT-002", "quantity": 1}, {"sku": "NOPE-404", "quantity": 1}], "FI")
    reasons = {i.sku: i.reason for i in exc.value.rejection.lines}
    assert reasons == {"KST-JKT-002": "not_purchasable", "NOPE-404": "not_found"}
    subs = exc.value.substitutes()
    assert subs["KST-JKT-002"][0] == "KST-JKT-003" and "KST-JKT-001" in subs["KST-JKT-002"]
    assert subs["NOPE-404"] == []


async def test_invalid_arguments_surface_as_protocol_error(session, wallet):
    await session.connect()
    await session.ensure_access(wallet)
    with pytest.raises(VendorProtocolError, match="-32602"):
        await session.search({"page_size": 500})


async def test_full_commerce_flow_reserve_then_pay_then_checkout(session, kestrel, wallet, clock, wire):
    await session.connect()
    await session.ensure_access(wallet)
    signed = await session.quote([m.QuoteItem(sku="KST-JKT-001", quantity=1)], "FI", buyer_ref="ses_1")
    assert signed.quote.total == "193.90" and signed.raw["signature"]["kid"] == kestrel.key.kid
    assert verify(signed.raw, kestrel.key.public_jwk(), expected_owner="kestrel-outdoor")

    reservation = await session.reserve(signed.quote.quote_id)  # 1. reserve
    assert reservation.status == m.ReservationStatus.HELD
    assert (await session.reserve(signed.quote.quote_id)).reservation_id == reservation.reservation_id

    payment = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=clock))  # 2. pay
    placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP,  # 3. checkout
                                    reservation_id=reservation.reservation_id)
    assert placed.order.status == m.OrderStatus.CONFIRMED and placed.order.total == "193.90"
    assert placed.receipt_raw is not None
    assert verify(placed.receipt_raw, kestrel.key.public_jwk(), expected_owner="kestrel-outdoor")
    assert placed.order_token and "order_token" not in placed.public_raw

    replay = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP)
    assert replay.order.order_id == placed.order.order_id  # default idempotency key is per quote

    checkout_wire = [w for w in wire if w.tool == "checkout"][0]
    shown = checkout_wire.response["result"]["structuredContent"]["order_token"]
    assert shown != placed.order_token and "…" in shown  # redacted in the wire log


async def test_order_status_is_free_and_needs_the_order_token(session, kestrel, wallet, clock, net):
    """M1.1 point 3: order_status is ungated and authorized only by order_id + order_token."""
    await session.connect()
    await session.ensure_access(wallet)
    signed = await session.quote([{"sku": "KST-HL-001", "quantity": 1}], "FI")
    rsv = await session.reserve(signed.quote.quote_id)
    payment = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=clock))
    placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP,
                                    reservation_id=rsv.reservation_id)

    later = VendorSession(kestrel.record(), net.http, clock=clock)  # no access token, no wallet
    status = await later.order_status(placed.order.order_id, placed.order_token)
    assert status.order.order_id == placed.order.order_id and status.receipt_raw == placed.receipt_raw
    with pytest.raises(VendorToolError) as exc:
        await later.order_status(placed.order.order_id, "ot_wrong-token-0000000000")
    assert exc.value.code == "not_found"


async def test_reservation_is_honoured_after_quote_expiry_and_discontinuation(session, kestrel, wallet, clock):
    """PLAN §4.13.3: a held reservation commits the stock even if the quote expires or the line is discontinued."""
    await session.connect()
    await session.ensure_access(wallet)
    signed = await session.quote([{"sku": "KST-TNT-001", "quantity": 1}], "FI")
    rsv = await session.reserve(signed.quote.quote_id)
    payment = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=clock))
    kestrel.quote_ttl = 0
    kestrel.discontinue("KST-TNT-001")
    kestrel.quotes[signed.quote.quote_id]["expires_at"] = "2027-01-15T09:00:00.000Z"
    placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP,
                                    reservation_id=rsv.reservation_id)
    assert placed.order.status == m.OrderStatus.CONFIRMED


async def test_vendor_refund_after_rejected_checkout_is_reported_not_retried(session, kestrel, wallet, ledger, clock):
    """PLAN §4.13.4 (M1.1 point 7): paying without a reservation risks a rejection; the vendor refunds."""
    await session.connect()
    await session.ensure_access(wallet)
    signed = await session.quote([{"sku": "KST-JKT-002", "quantity": 1}], "FI")
    approval = Approval.grant(signed.raw, clock=clock)
    payment = await wallet.pay_order(signed.raw, approval)  # paid without reserving first
    kestrel.discontinue("KST-JKT-002")
    with pytest.raises(VendorToolError) as exc:
        await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP)
    assert exc.value.code == "not_purchasable" and exc.value.refunded
    assert ledger.intents[payment.id].status == m.PaymentIntentStatus.REFUNDED

    entry = wallet.mark_refunded(payment.id)
    assert entry.status == "refunded" and not entry.counted
    assert wallet.ledger.total("order") == Decimal("0.00")
    with pytest.raises(PaymentFailed):  # paying the same quote again cannot silently charge twice
        await wallet.pay_order(signed.raw, approval)
    assert len([i for i in ledger.intents.values() if i.metadata.get("purpose") == "order"]) == 1


async def test_checkout_refuses_a_shipping_country_other_than_the_quote(session, wallet, clock):
    await session.connect()
    await session.ensure_access(wallet)
    signed = await session.quote([{"sku": "KST-HL-001", "quantity": 1}], "FI")
    with pytest.raises(ValueError, match="must equal the quote's ships_to"):
        await session.checkout(signed.quote.quote_id, payment_reference="pi_x", shipping=dict(SHIP.model_dump(),
                                                                                             country="SE"))


async def test_catalog_tools_return_validated_models(session, wallet, kestrel):
    await session.connect()
    await session.ensure_access(wallet)
    page = await session.list_products(limit=2)
    assert len(page.items) == 2 and page.next_cursor and page.catalog_version == kestrel.version
    feed = await session.catalog_changes(0)
    assert feed.current_version == kestrel.version and len(feed.events) == len(kestrel.products)


async def test_session_accepts_a_manifest_or_manifest_like_dict(net, kestrel, clock):
    for vendor in (kestrel.manifest(), {"vendor_id": "kestrel-outdoor", "mcp_endpoint": kestrel.mcp_endpoint}):
        session = VendorSession(vendor, net.http, clock=clock)
        assert (await session.connect()).vendor_id == "kestrel-outdoor"
        await session.close()
    with pytest.raises(TypeError):
        VendorSession(42, net.http, clock=clock)
