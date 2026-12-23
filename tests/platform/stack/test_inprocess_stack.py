"""Cross-component integration (closes R0-14): the real PSP, registry, vendor agents and buyer building
blocks talking over the actual protocol in one process, via ``ashre.stack.InProcessStack``."""

from decimal import Decimal

import pytest

from ashre.buyer.trust import TrustStore
from ashre.buyer.vendor_session import VendorSession
from ashre.buyer.wallet import Approval, BuyerWallet, QueryBudget
from ashre.protocol.models import PaymentTerms, Policies, ProductInput
from ashre.stack import VENDOR_ADMIN_KEY, InProcessStack
from ashre.vendor.config import VendorConfig


def fixture_vendor(vendor_id: str, host: str, account: str, products: list[dict], **extra) -> VendorConfig:
    return VendorConfig(
        vendor_id=vendor_id, name=vendor_id.replace("-", " ").title(), description="fixture vendor",
        categories=sorted({p["category"] for p in products}), ships_to=["FI", "SE", "DE"], currency="EUR",
        base_url=f"http://{host}.test", access_price=extra.pop("access_price", "0.05"),
        payment=PaymentTerms(account_id=account, methods=["card", "bank_transfer"], psp_url="http://psp.test"),
        policies=Policies(), admin_key=VENDOR_ADMIN_KEY, allow_private_callbacks=True,
        seed_products=[ProductInput(currency="EUR", stock=50, **p) for p in products], **extra,
    )


NORTH = fixture_vendor("north-gear", "north", "acct_north", [
    {"sku": "NG-PB-20K", "name": "PowerCell 20000mAh USB-C Power Bank", "category": "power-banks", "price": "49.00",
     "tags": ["power bank", "usb-c", "20000mah"], "attributes": {"capacity_mah": 20000}},
    {"sku": "NG-HL-300", "name": "Ridge 300 Headlamp", "category": "headlamps", "price": "29.00", "tags": ["headlamp"]},
])
SOUTH = fixture_vendor("south-parts", "south", "acct_south", [
    {"sku": "SP-PB-20K", "name": "VoltPack 20000mAh USB-C PD Power Bank", "category": "power-banks", "price": "44.00",
     "tags": ["power bank", "usb-c", "20000mah"], "attributes": {"capacity_mah": 20000}},
], access_price="0.02")

SHIP = {"name": "Aino Shopper", "line1": "Hämeenkatu 1", "city": "Tampere", "postal_code": "33100", "country": "FI"}


@pytest.fixture
async def stack(clock):
    s = await InProcessStack.start(clock=clock, vendors=[NORTH, SOUTH])
    yield s
    await s.aclose()


async def test_stack_registers_and_verifies_every_vendor(stack):
    trust = TrustStore(stack.registry_url, stack.http, clock=stack.clock)
    records = await trust.discover(ships_to="FI")
    assert {r.vendor_id for r in records} == {"north-gear", "south-parts"}
    assert all(r.verified for r in records)
    assert all(r.catalog and r.catalog.product_count >= 1 for r in records)


async def test_full_verified_purchase_across_real_components(stack):
    trust = TrustStore(stack.registry_url, stack.http, clock=stack.clock)
    wallet = BuyerWallet(stack.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-aino", clock=stack.clock)
    records = {r.vendor_id: r for r in await trust.discover(ships_to="FI")}

    # parallel-style fan-out: pay access (402) at both vendors, search both
    hits = {}
    for vid, record in records.items():
        session = VendorSession(record, stack.http, clock=stack.clock)
        await session.connect()
        outcome = await session.ensure_access(wallet)
        assert outcome.paid
        result = await session.search({"query": "20000mah power bank", "in_stock": True})
        hits[vid] = (session, result.results[0])
    assert wallet.access_spent == Decimal("0.07")

    # cheapest verified offer wins; quote is vendor-signed and verifies with registry keys
    vid, (session, best) = min(hits.items(), key=lambda kv: float(kv[1][1].price))
    assert vid == "south-parts" and best.sku == "SP-PB-20K"
    signed = await session.quote([{"sku": best.sku, "quantity": 2}], "FI")
    assert (await trust.verify_quote(signed.raw, vid)).ok

    # human approval → reserve → pay → checkout → verified receipt
    approval = Approval.grant(signed.raw, clock=stack.clock)
    reservation = await session.reserve(signed.quote.quote_id)
    payment = await wallet.pay_order(signed.raw, approval)
    placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP,
                                    reservation_id=reservation.reservation_id)
    assert placed.order.status == "confirmed" and placed.order.total == signed.quote.total
    assert (await trust.verify_receipt(placed.receipt_raw, vid)).ok
    status = await session.order_status(placed.order.order_id, placed.order_token)
    assert status.order.status_sequence == 1

    # the vendor's stock moved, the PSP holds a succeeded payment to the right account
    product = (await stack.admin(vid, "GET", f"/admin/products/{best.sku}")).json()
    assert product["stock"] == 48
    intents = await stack.psp_admin().list_for("acct_south")
    assert any(i.id == payment.id and i.status == "succeeded" for i in intents)


async def test_tampered_quote_is_caught_by_the_buyer_trust_store(stack):
    trust = TrustStore(stack.registry_url, stack.http, clock=stack.clock)
    wallet = BuyerWallet(stack.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-x", clock=stack.clock)
    record = (await trust.discover(q="north"))[0]
    session = VendorSession(record, stack.http, clock=stack.clock)
    await session.connect()
    await session.ensure_access(wallet)
    signed = await session.quote([{"sku": "NG-HL-300", "quantity": 1}], "FI")
    forged = dict(signed.raw, total="1.00")
    assert not (await trust.verify_quote(forged, "north-gear")).ok


async def test_unverified_vendor_is_not_trusted(clock):
    stack = await InProcessStack.start(clock=clock, vendors=[NORTH], verify=False)
    trust = TrustStore(stack.registry_url, stack.http, clock=clock)
    assert await trust.discover(ships_to="FI") == []
    assert not await trust.is_trusted("north-gear")
    await stack.aclose()


async def test_r1_15_failed_bank_transfer_cancels_the_pending_order_and_releases_stock(stack):
    """PLAN §4.13.8 through the real PSP: pending_payment → PSP fails the transfer → cancelled, stock back."""
    trust = TrustStore(stack.registry_url, stack.http, clock=stack.clock)
    wallet = BuyerWallet(stack.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-bank", method="bank_transfer",
                         clock=stack.clock)
    record = (await trust.discover(q="north"))[0]
    session = VendorSession(record, stack.http, clock=stack.clock)
    await session.connect()
    await session.ensure_access(wallet)  # access is always paid instantly (R1-09)
    signed = await session.quote([{"sku": "NG-HL-300", "quantity": 3}], "FI")
    assert (await trust.verify_quote(signed.raw, "north-gear")).ok
    reservation = await session.reserve(signed.quote.quote_id)
    payment = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=stack.clock))
    assert payment.status == "processing"
    placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP,
                                    reservation_id=reservation.reservation_id)
    assert placed.order.status == "pending_payment" and placed.receipt_raw is None
    assert (await stack.admin("north-gear", "GET", "/admin/products/NG-HL-300")).json()["stock"] == 47

    await stack.psp_admin().fail(payment.id, reason="bank_transfer_returned")
    status = await session.order_status(placed.order.order_id, placed.order_token)
    assert status.order.status == "cancelled" and status.order.status_sequence == 2
    assert (await stack.admin("north-gear", "GET", "/admin/products/NG-HL-300")).json()["stock"] == 50


async def test_r1_04_cancelled_pending_order_is_refunded_once_the_transfer_settles(stack):
    """Merchant cancels a pending bank-transfer order; when the PSP settles it, the vendor refunds it —
    lazily on ordinary traffic once the R2-10 sweep rate limit (60 s) allows; a later sweep is a no-op."""
    trust = TrustStore(stack.registry_url, stack.http, clock=stack.clock)
    wallet = BuyerWallet(stack.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-cancel", method="bank_transfer",
                         clock=stack.clock)
    record = (await trust.discover(q="north"))[0]
    session = VendorSession(record, stack.http, clock=stack.clock)
    await session.connect()
    await session.ensure_access(wallet)
    signed = await session.quote([{"sku": "NG-HL-300", "quantity": 1}], "FI")
    reservation = await session.reserve(signed.quote.quote_id)
    payment = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=stack.clock))
    placed = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP,
                                    reservation_id=reservation.reservation_id)
    assert placed.order.status == "pending_payment"

    resp = await stack.admin("north-gear", "POST", f"/admin/orders/{placed.order.order_id}/status", json={"status": "cancelled"})
    assert resp.status_code == 200, resp.text
    await stack.psp_admin().settle(payment.id)

    async def psp_status() -> str:
        intents = await stack.psp_admin().list_for("acct_north")
        return next(i.status for i in intents if i.id == payment.id)

    # lazily, after the sweep rate limit window, on ordinary vendor traffic
    stack.clock.advance(seconds=61)
    await session.order_status(placed.order.order_id, placed.order_token)
    assert await psp_status() == "refunded"
    r = await stack.admin("north-gear", "POST", "/admin/maintenance/refunds")  # idempotent: nothing left to do
    assert r.status_code == 200, r.text
    assert await psp_status() == "refunded"
