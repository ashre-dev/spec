"""Vendor session: connect, HTTP 402 → pay → redeem → retry, token expiry, errors, commerce flow."""

from decimal import Decimal

import pytest

from ashre.buyer.intent import parse_intent
from ashre.buyer.vendor_session import (
    AccessError,
    VendorProtocolError,
    VendorSession,
    VendorToolError,
    VendorUnavailable,
)
from ashre.buyer.wallet import Approval, BudgetExceeded, BuyerWallet, QueryBudget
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


async def test_challenge_paying_an_account_other_than_the_manifest_is_refused(net, kestrel, wallet, ledger, clock):
    record = kestrel.record(payment=m.PaymentTerms(account_id="acct_registered_elsewhere"))
    session = VendorSession(record, net.http, clock=clock)
    await session.connect()
    with pytest.raises(VendorProtocolError, match="manifest says 'acct_registered_elsewhere'"):
        await session.ensure_access(wallet)
    assert ledger.intents == {}


async def test_challenge_pricier_than_advertised_is_refused(net, kestrel, wallet, ledger, clock):
    kestrel.access_price = "5.00"
    record = kestrel.record(access=m.AccessTerms(price="0.05", currency="EUR"))
    session = VendorSession(record, net.http, clock=clock)
    await session.connect()
    with pytest.raises(VendorProtocolError, match="asks 5.00 EUR"):
        await session.ensure_access(wallet)
    assert ledger.intents == {}


async def test_paid_but_unredeemable_access_raises_access_error_with_the_payment(net, kestrel, ledger, clock):
    bank = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50"), payer_id="shopper-1", method="bank_transfer",
                       clock=clock)
    session = VendorSession(kestrel.record(), net.http, clock=clock)
    await session.connect()
    with pytest.raises(AccessError) as exc:
        await session.ensure_access(bank)
    assert exc.value.payment is not None and exc.value.payment.status == m.PaymentIntentStatus.PROCESSING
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
    with pytest.raises(VendorToolError) as exc:
        await session.quote([{"sku": "KST-JKT-001", "quantity": 99}], "FI")
    assert exc.value.code == "quote_rejected"
    assert exc.value.details["lines"][0]["reason"] == "insufficient_stock"


async def test_invalid_arguments_surface_as_protocol_error(session, wallet):
    await session.connect()
    await session.ensure_access(wallet)
    with pytest.raises(VendorProtocolError, match="-32602"):
        await session.search({"page_size": 500})


async def test_full_commerce_flow_quote_reserve_pay_checkout_status(session, kestrel, wallet, clock):
    await session.connect()
    await session.ensure_access(wallet)
    signed = await session.quote([m.QuoteItem(sku="KST-JKT-001", quantity=1)], "FI", buyer_ref="ses_1")
    assert signed.quote.total == "193.90" and signed.raw["signature"]["kid"] == kestrel.key.kid
    assert verify(signed.raw, kestrel.key.public_jwk(), expected_owner="kestrel-outdoor")

    reservation = await session.reserve(signed.quote.quote_id)
    assert reservation.status == m.ReservationStatus.HELD

    payment = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=clock))
    placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP,
                                    reservation_id=reservation.reservation_id)
    assert placed.order.status == m.OrderStatus.CONFIRMED and placed.order.total == "193.90"
    assert placed.receipt_raw is not None
    assert verify(placed.receipt_raw, kestrel.key.public_jwk(), expected_owner="kestrel-outdoor")

    replay = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP)
    assert replay.order.order_id == placed.order.order_id  # default idempotency key is per quote

    status = await session.order_status(placed.order.order_id)
    assert status.order.order_id == placed.order.order_id and status.receipt_raw == placed.receipt_raw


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
