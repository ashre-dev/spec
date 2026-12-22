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
    rsv = await session.reserve(signed.quote.quote_id)
    payment = await wallet.pay_order(signed.raw, Approval.grant(signed.raw, clock=clock))
    order = await session.checkout(signed.quote.quote_id, payment_reference=payment.id, shipping=SHIP,
                                   reservation_id=rsv.reservation_id)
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


async def test_order_token_is_stored_secretly_and_redacted_everywhere_visible(book, placed, net, kestrel, clock):
    """M1.1 point 3: keep the order_token for order_status, never show it."""
    order, verification, _ = placed
    token = order.order_token
    assert token and token.startswith("ot_")
    record = book.save(order.order, raw=order.raw, receipt_verification=verification)
    assert book.order_token(order.order.order_id) == token
    assert "order_token" not in record.raw and record.order.order_token is None
    assert record.order_token_hint != token and "…" in record.order_token_hint
    assert token not in repr(record.public_dict())
    row = book._db.execute("SELECT body_json FROM buyer_orders").fetchone()
    assert token not in row["body_json"]
    # the stored token works with the free order_status tool
    session = VendorSession(kestrel.record(), net.http, clock=clock)
    status = await session.order_status(order.order.order_id, book.order_token(order.order.order_id))
    resaved = book.save(status.order, raw=status.raw, receipt_verification=verification, source="poll")
    assert book.order_token(order.order.order_id) == token and "order_token" not in resaved.raw


async def test_unverified_receipt_is_recorded_as_such(book, placed):
    order, _, _ = placed
    bad = VerificationResult(False, "kestrel-outdoor", reason="signature does not verify", code="bad_signature")
    record = book.save(order.order, raw=order.raw, receipt_verification=bad)
    assert not record.receipt_verified and record.receipt_reason == "signature does not verify"


async def test_only_verified_callbacks_change_status_and_all_are_kept(book, placed, kestrel, clock):
    """Callbacks are verified with the raw-dict path (TrustStore.verify / verify_callback)."""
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
    checked = await trust.verify_callback(shipped, "kestrel-outdoor")
    assert checked.ok and checked.value.sequence == 3 and checked.value.status == m.OrderStatus.SHIPPED
    outcome = book.apply_callback(shipped, verified=checked.ok)
    assert outcome.applied and outcome.reason == "applied"
    record = book.get(order_id)
    assert record.status == m.OrderStatus.SHIPPED and record.tracking_number == "JJFI123"
    assert [(h.source, h.status, h.applied) for h in record.history] == [
        ("checkout", "confirmed", True), ("callback", "delivered", False), ("callback", "shipped", True)]
    assert record.history[1].payload["tracking_number"] == "FAKE"


async def test_callbacks_apply_only_with_a_greater_sequence(book, placed, kestrel, clock):
    """M1.1 point 4 (PLAN §4.13.10): replays and older sequences are recorded but ignored."""
    order, verification, _ = placed
    order_id = order.order.order_id
    book.save(order.order, raw=order.raw, receipt_verification=verification)
    packed = kestrel.signed_callback(order_id, "packed", sequence=2)
    shipped = kestrel.signed_callback(order_id, "shipped", sequence=3, tracking_number="JJFI9")
    assert book.apply_callback(shipped, verified=True).applied
    assert book.get(order_id).callback_sequence == 3

    replay = book.apply_callback(shipped, verified=True)
    assert not replay.applied and replay.reason == "replayed or out of order: sequence 3 <= last applied 3"
    late = book.apply_callback(packed, verified=True)  # arrives after shipped
    assert not late.applied and "sequence 2 <= last applied 3" in late.reason
    assert book.get(order_id).status == m.OrderStatus.SHIPPED

    delivered = kestrel.signed_callback(order_id, "delivered", sequence=4)
    assert book.apply_callback(delivered, verified=True).applied
    record = book.get(order_id)
    assert record.status == m.OrderStatus.DELIVERED and record.tracking_number == "JJFI9"
    assert [(h.status, h.applied) for h in record.history if h.source == "callback"] == [
        ("shipped", True), ("shipped", False), ("packed", False), ("delivered", True)]


async def test_wrong_vendor_unknown_and_malformed_callbacks_are_not_applied(book, placed, kestrel, voltline, clock):
    order, verification, _ = placed
    order_id = order.order.order_id
    book.save(order.order, raw=order.raw, receipt_verification=verification)
    book.apply_callback(kestrel.signed_callback(order_id, "shipped"), verified=True)
    other = voltline.signed_callback(order_id, "cancelled", sequence=9)
    assert "does not own" in book.apply_callback(other, verified=True).reason
    assert book.apply_callback(kestrel.signed_callback("ord_unknown", "shipped"), verified=True).reason == "unknown order"
    assert book.apply_callback({"order_id": order_id}, verified=True).reason.startswith("malformed callback")
    assert book.get(order_id).status == m.OrderStatus.SHIPPED


async def test_saved_status_sequence_counts_as_applied_for_callbacks(book, placed, kestrel, clock):
    """PLAN §4.13.10: a polled Order and callbacks compare on the same counter."""
    order, verification, _ = placed
    order_id = order.order.order_id
    polled = dict(order.raw, status="packed", status_sequence=2)
    record = book.save(m.Order.model_validate(polled), raw=polled, receipt_verification=verification, source="poll")
    assert record.callback_sequence == 2 and record.status == m.OrderStatus.PACKED
    replay = book.apply_callback(kestrel.signed_callback(order_id, "packed", sequence=2), verified=True)
    assert not replay.applied and "sequence 2 <= last applied 2" in replay.reason
    assert book.apply_callback(kestrel.signed_callback(order_id, "shipped", sequence=3), verified=True).applied
    stale = book.save(order.order, raw=order.raw, receipt_verification=verification, source="poll")  # sequence 1
    assert stale.status == m.OrderStatus.SHIPPED and stale.callback_sequence == 3


async def test_a_late_callback_never_moves_a_polled_delivered_order_back(book, placed, kestrel, clock):
    """R1-08: polls and callbacks share one counter; checkout's own status (sequence 1) is applied too."""
    order, verification, _ = placed
    order_id = order.order.order_id
    assert book.save(order.order, raw=order.raw, receipt_verification=verification).callback_sequence == 1
    assert not book.apply_callback(kestrel.signed_callback(order_id, "confirmed", sequence=1), verified=True).applied
    delivered = dict(order.raw, status="delivered", status_sequence=3)
    book.save(m.Order.model_validate(delivered), raw=delivered, receipt_verification=verification, source="poll")
    late = book.apply_callback(kestrel.signed_callback(order_id, "shipped", sequence=2), verified=True)
    assert not late.applied and "sequence 2 <= last applied 3" in late.reason
    assert book.get(order_id).status == m.OrderStatus.DELIVERED


async def test_resave_never_rolls_back_a_callback_status(book, placed, kestrel, clock):
    order, verification, _ = placed
    book.save(order.order, raw=order.raw, receipt_verification=verification)
    book.apply_callback(kestrel.signed_callback(order.order.order_id, "shipped"), verified=True)
    record = book.save(order.order, raw=order.raw, receipt_verification=verification, source="poll")  # still "confirmed"
    assert record.status == m.OrderStatus.SHIPPED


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
    assert record.order_token_hint is None and book.order_token("ord_1") is None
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
