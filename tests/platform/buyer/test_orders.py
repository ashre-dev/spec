"""Order book: orders with receipts and verification, verified-only callbacks, history, reorder lines."""

import pytest

from ashre.buyer.orders import OrderBook
from ashre.buyer.trust import TrustStore, VerificationResult
from ashre.buyer.vendor_session import VendorSession
from ashre.buyer.wallet import Approval
from ashre.protocol import models as m

from .conftest import REGISTRY_URL

SHIP = {"name": "Aino Virtanen", "line1": "Mannerheimintie 1", "city": "Helsinki", "postal_code": "00100", "country": "FI"}


@pytest.fixture
def book(clock):
    book = OrderBook(clock=clock)
    yield book
    book.close()


@pytest.fixture
async def placed(net, kestrel, clock, wallet):
    """A real order placed with the fake Kestrel vendor, plus its receipt verification."""
    session = VendorSession(kestrel.record(), net.http, clock=clock)
    await session.connect()
    await session.ensure_access(wallet)
    signed = await session.quote([{"sku": "KST-JKT-001", "quantity": 1}, {"sku": "KST-HL-001", "quantity": 2}], "FI")
    payment = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=clock))
    order = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP)
    trust = TrustStore(REGISTRY_URL, net.http, clock=clock)
    verification = await trust.verify(order.receipt_raw, "kestrel-outdoor")
    return order, verification, trust


async def test_save_stores_order_receipt_and_verification(book, placed):
    order, verification, _ = placed
    assert verification.ok
    record = book.save(order.order, raw=order.raw, receipt_verification=verification, session_id="ses_1")
    assert record.status == m.OrderStatus.CONFIRMED and record.receipt_verified
    assert record.receipt_kid == verification.kid and record.session_id == "ses_1"
    assert record.receipt_raw == order.receipt_raw  # stored verbatim, re-verifiable later
    assert book.receipt(order.order.order_id).total == order.order.total
    assert [h.source for h in record.history] == ["checkout"]


async def test_unverified_receipt_is_recorded_as_such(book, placed):
    order, _, _ = placed
    bad = VerificationResult(False, "kestrel-outdoor", reason="signature does not verify", code="bad_signature")
    record = book.save(order.order, raw=order.raw, receipt_verification=bad)
    assert not record.receipt_verified and record.receipt_reason == "signature does not verify"


async def test_only_verified_callbacks_change_status_and_all_are_kept(book, placed, kestrel, clock):
    order, verification, trust = placed
    order_id = order.order.order_id
    book.save(order.order, raw=order.raw, receipt_verification=verification)

    clock.advance(3600)
    forged = kestrel.signed_callback(order_id, "delivered")
    forged["tracking_number"] = "FAKE"  # tampered after signing
    forged_ok = (await trust.verify(forged, "kestrel-outdoor")).ok
    outcome = book.apply_callback(forged, verified=forged_ok)
    assert not forged_ok and not outcome.applied and outcome.reason == "signature not verified"
    assert book.get(order_id).status == m.OrderStatus.CONFIRMED

    shipped = kestrel.signed_callback(order_id, "shipped", tracking_number="JJFI123")
    outcome = book.apply_callback(shipped, verified=(await trust.verify(shipped, "kestrel-outdoor")).ok)
    assert outcome.applied and outcome.reason == "applied"
    record = book.get(order_id)
    assert record.status == m.OrderStatus.SHIPPED and record.tracking_number == "JJFI123"
    assert [(h.source, h.status, h.applied) for h in record.history] == [
        ("checkout", "confirmed", True), ("callback", "delivered", False), ("callback", "shipped", True)]
    assert record.history[1].payload["tracking_number"] == "FAKE"


async def test_stale_wrong_vendor_unknown_and_malformed_callbacks_are_not_applied(book, placed, kestrel, voltline, clock):
    order, verification, _ = placed
    order_id = order.order.order_id
    book.save(order.order, raw=order.raw, receipt_verification=verification)
    clock.advance(60)
    book.apply_callback(kestrel.signed_callback(order_id, "shipped"), verified=True)

    stale = kestrel.signed_callback(order_id, "packed", at="2027-01-15T10:00:30.000Z")
    assert book.apply_callback(stale, verified=True).reason == "stale: older than the current status"
    other = voltline.signed_callback(order_id, "cancelled")
    assert "does not own" in book.apply_callback(other, verified=True).reason
    assert book.apply_callback(kestrel.signed_callback("ord_unknown", "shipped"), verified=True).reason == "unknown order"
    assert book.apply_callback({"order_id": order_id}, verified=True).reason.startswith("malformed callback")
    assert book.get(order_id).status == m.OrderStatus.SHIPPED


async def test_resaving_after_order_status_updates_and_appends_history(book, placed, clock):
    order, verification, _ = placed
    book.save(order.order, raw=order.raw, receipt_verification=verification)
    clock.advance(10)
    updated_raw = dict(order.raw, status="packed", updated_at="2027-01-15T10:00:10.000Z")
    record = book.save(m.Order.model_validate(updated_raw), raw=updated_raw, receipt_verification=verification,
                       source="poll")
    assert record.status == m.OrderStatus.PACKED and [h.source for h in record.history] == ["checkout", "poll"]
    assert record.created_at == "2027-01-15T10:00:00.000Z" and record.updated_at == "2027-01-15T10:00:10.000Z"


async def test_list_and_lines_for_reorder(book, placed):
    order, verification, _ = placed
    book.save(order.order, raw=order.raw, receipt_verification=verification)
    assert [r.order_id for r in book.list()] == [order.order.order_id]
    assert book.list(vendor_id="voltline-components") == []
    assert len(book.list(status="confirmed")) == 1
    lines = book.lines_for_reorder(order.order.order_id)
    assert [(line.sku, line.quantity, line.unit_price) for line in lines] == [("KST-JKT-001", 1, "189.00"),
                                                                             ("KST-HL-001", 2, "34.90")]
    with pytest.raises(KeyError):
        book.lines_for_reorder("ord_missing")


def test_order_without_receipt_yet(book):
    pending = {
        "order_id": "ord_1", "vendor_id": "kestrel-outdoor", "status": "pending_payment", "quote_id": "qt_1",
        "payer_id": "shopper-1", "lines": [], "subtotal": "0.00", "discount": "0.00", "shipping": "0.00",
        "total": "0.00", "currency": "EUR", "payment_reference": "pi_1", "shipping_address": SHIP,
        "created_at": "2027-01-15T10:00:00Z", "updated_at": "2027-01-15T10:00:00Z",
    }
    record = book.save(pending)
    assert record.receipt_raw is None and not record.receipt_verified and record.receipt_reason == "no receipt yet"
    assert book.receipt("ord_1") is None


def test_order_book_persists_to_a_file(tmp_path, clock):
    path = str(tmp_path / "orders.db")
    book = OrderBook(path, clock=clock)
    book.save({
        "order_id": "ord_9", "vendor_id": "kestrel-outdoor", "status": "confirmed", "quote_id": "qt_9",
        "payer_id": "p", "lines": [], "subtotal": "0.00", "discount": "0.00", "shipping": "0.00", "total": "0.00",
        "currency": "EUR", "payment_reference": "pi_9", "shipping_address": SHIP,
        "created_at": "2027-01-15T10:00:00Z", "updated_at": "2027-01-15T10:00:00Z",
    })
    book.close()
    again = OrderBook(path, clock=clock)
    assert again.get("ord_9").status == m.OrderStatus.CONFIRMED
    again.close()
