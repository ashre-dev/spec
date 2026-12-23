"""S10 — bank transfer: the order stays ``pending_payment`` until the PSP settles, then ``confirmed`` with a
signed receipt; the merchant ships → a signed callback updates the buyer's order.

On the real Kestrel catalog with the PSP simulator. Vendor callbacks travel over the in-process network
to ``http://buyer.test/callbacks`` (the console's receiver role), are verified with the registry key and
applied only when their sequence is new; polls (``refresh_order``) share the same counter (R1-08).
"""

import pytest

from ashre.buyer.events import AgentEventType as E
from ashre.buyer.events import SessionState as S
from ashre.protocol.models import PaymentIntentStatus

from .conftest import CALLBACK_URL, approve, shop

pytestmark = pytest.mark.e2e

REQUEST = "waterproof rain jacket under €200, ship to FI"


async def set_status(stack, order_id: str, status: str, **body):
    resp = await stack.admin("kestrel-outdoor", "POST", f"/admin/orders/{order_id}/status", json={"status": status,
                                                                                                    **body})
    assert resp.status_code == 200, resp.text
    return resp.json()["callback"]


async def test_s10_bank_transfer_order_confirms_after_settlement_and_follows_signed_callbacks(real_stack, make_agent):
    agent = make_agent(real_stack)
    session = await shop(agent, REQUEST, method="bank_transfer")
    access = [e for e in session.wallet.ledger.entries if e.kind == "access"]
    assert access and {e.method for e in access} == {"card"}  # access fees are always instant (R1-09)

    session = await approve(agent, session)
    assert session.state == S.COMPLETED, session.error
    order_id = session.order.order_id
    assert session.order.status.value == "pending_payment" and session.order.receipt_raw is None
    assert not session.order.receipt_verified
    assert session.events[-1].data["order_status"] == "pending_payment"
    assert E.RECEIPT_VERIFIED not in [e.type for e in session.events]
    paid = next(e for e in session.events if e.type == E.PAYMENT_ORDER_PAID)
    assert paid.data["method"] == "bank_transfer" and paid.data["status"] == "processing"

    # Before settlement, polling changes nothing.
    assert (await agent.refresh_order(order_id)).status.value == "pending_payment"

    # The PSP settles the transfer; the next poll confirms the order with a verified receipt, and the
    # vendor also pushes a signed callback (sequence 2) that the agent verifies and applies.
    reference = session.order.order.payment_reference
    settled = await real_stack.psp_admin().settle(reference)
    assert settled.status == PaymentIntentStatus.SUCCEEDED
    record = await agent.refresh_order(order_id)
    assert record.status.value == "confirmed" and record.receipt_verified and record.receipt_raw is not None
    assert record.receipt_raw["payment_reference"] == reference and record.callback_sequence == 2
    callbacks = [h for h in record.history if h.source == "callback"]
    assert [(h.status, h.verified, h.applied) for h in callbacks] == [("confirmed", True, True)]
    assert session.order.status.value == "confirmed"  # the session's view follows the order book

    # The merchant ships: a signed callback with a higher sequence updates the stored order.
    delivery = await set_status(real_stack, order_id, "shipped", tracking_number="JJFI6012345678")
    assert delivery["delivered"] and delivery["http_status"] == 200 and delivery["url"] == CALLBACK_URL
    record = agent.order_book.get(order_id)
    assert record.status.value == "shipped" and record.tracking_number == "JJFI6012345678"
    assert record.callback_sequence == 3

    # A replayed callback is ignored; a forged one is refused with 401 by the receiver.
    shipped_body = delivery["callback"]
    assert not (await agent.process_callback(shipped_body)).applied
    forged = {**shipped_body, "status": "delivered"}
    resp = await real_stack.http.post(CALLBACK_URL, json=forged)
    assert resp.status_code == 401
    assert agent.order_book.get(order_id).status.value == "shipped"

    # Delivered (sequence 4), polled again, then the stale "shipped" arrives late: nothing moves back.
    await set_status(real_stack, order_id, "delivered")
    record = await agent.refresh_order(order_id)
    assert record.status.value == "delivered" and record.callback_sequence == 4
    late = await agent.process_callback(shipped_body)
    assert not late.applied and "sequence 3 <= last applied 4" in late.reason
    assert agent.order_book.get(order_id).status.value == "delivered"


async def test_s10_a_callback_signed_by_another_vendor_is_refused(real_stack, make_agent):
    agent = make_agent(real_stack)
    session = await approve(agent, await shop(agent, REQUEST))
    order_id = session.order.order_id
    voltline_key = real_stack.vendors["voltline-components"].config.keypair()
    impostor = voltline_key.sign({"object": "order_callback", "event": "order.status_changed",
                                  "event_id": "evt_000000000000000000000001", "sequence": 9, "order_id": order_id,
                                  "vendor_id": "voltline-components", "status": "cancelled",
                                  "at": "2027-01-15T10:30:00.000Z"})
    resp = await real_stack.http.post(CALLBACK_URL, json=impostor)
    assert resp.status_code == 401
    unknown = await real_stack.http.post(CALLBACK_URL, json={**impostor, "order_id": "ord_unknown"})
    assert unknown.status_code == 404
    assert agent.order_book.get(order_id).status.value == "confirmed"
