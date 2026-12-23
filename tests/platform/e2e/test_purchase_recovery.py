"""Review R2: a paid purchase always ends in an order, a refund, or a resumable checkout.

Against the real PSP simulator and real vendor agents (PLAN §4.13 rules 18–19):

* R2-01 — a production-config vendor refuses the console's local callback URL: the agent checks out again
  without callbacks (or the vendor accepts the order with callbacks off) and the order completes.
* R2-03 — a lost PSP response is retried with the same idempotency key (one charge); a checkout that cannot
  complete keeps the payment and finishes later with ``resume_checkout``; shutdown waits for a purchase.
* R2-04 — a vendor answering garbage is skipped; the other vendor's offer is still shown.
* R2-13 — the real vendor refunds a checkout it cannot honour; the agent confirms the refund with the PSP
  before re-quoting.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal

import pytest

from ashre.buyer.events import AgentEventType as E
from ashre.buyer.events import SessionState as S
from ashre.stack import InProcessStack

from ..buyer.tamper import ToolTamper
from .conftest import approve, nordpack, ohm_supply, shop

pytestmark = pytest.mark.e2e

POWER_BANK = "USB-C power bank 20000mAh"
LOCAL_CONSOLE = "http://127.0.0.1:8000/api/callbacks/orders"


async def order_payments(stack, account: str):
    return [i for i in await stack.psp_admin().list_for(account) if i.metadata.get("purpose") == "order"]


async def vendor_orders(stack, vendor_id: str):
    return (await stack.admin(vendor_id, "GET", "/admin/orders")).json()["items"]


# --------------------------------------------------------------------------- R2-01


async def test_r2_01_a_vendor_refusing_the_callback_url_still_completes_the_paid_order(clock, make_agent):
    production = nordpack().model_copy(update={"allow_private_callbacks": False})
    stack = await InProcessStack.start(clock=clock, vendors=[production])
    try:
        agent = make_agent(stack, callbacks=False, callback_url=LOCAL_CONSOLE)
        session = await approve(agent, await shop(agent, POWER_BANK))
        assert session.state == S.COMPLETED, session.error
        assert session.order.receipt_verified and session.order.callbacks == "off"
        placed = next(e for e in session.events if e.type == E.ORDER_PLACED)
        assert placed.data["callbacks"]["status"] == "off"
        assert "polling" in session.events[-1].summary
        [paid] = await order_payments(stack, "acct_nordpack")
        [order] = await vendor_orders(stack, "nordpack-gear")
        assert order["payment_reference"] == paid.id and paid.status.value == "succeeded"
        assert order.get("callback_url") in (None, "")
        assert (await agent.refresh_order(session.order.order_id)).status.value == "confirmed"
    finally:
        await stack.aclose()


# --------------------------------------------------------------------------- R2-03


class LoseFirstOrderPaymentResponse:
    """ASGI wrapper over the PSP: processes the first order payment, then answers 502 (response lost)."""

    def __init__(self, app):
        self.app, self.done = app, False

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/v1/payment_intents" or self.done:
            return await self.app(scope, receive, send)
        body, more = b"", True
        while more:
            msg = await receive()
            body += msg.get("body", b"")
            more = msg.get("more_body", False)
        sent = False

        async def replay():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        if json.loads(body).get("metadata", {}).get("purpose") != "order":
            return await self.app(scope, replay, send)
        self.done = True

        async def swallow(_msg):
            return None

        await self.app(scope, replay, swallow)  # the PSP charges ...
        out = b"<html>502 Bad Gateway</html>"  # ... but the buyer only sees a gateway error
        await send({"type": "http.response.start", "status": 502,
                    "headers": [(b"content-type", b"text/html"), (b"content-length", str(len(out)).encode())]})
        await send({"type": "http.response.body", "body": out})


async def test_r2_03_a_lost_psp_response_is_retried_with_the_same_key_and_charges_once(fixture_stack, make_agent):
    fixture_stack.transport.mount(fixture_stack.psp_url, LoseFirstOrderPaymentResponse(fixture_stack.psp_app))
    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    offer = next(o for o in session.offers if o.vendor_id == "nordpack-gear")
    session = await approve(agent, session, offer.offer_id)
    assert session.state == S.COMPLETED, session.error
    [paid] = await order_payments(fixture_stack, "acct_nordpack")  # one charge, found again by its key
    assert session.order.order.payment_reference == paid.id
    assert [e.payment_reference for e in session.wallet.ledger.entries if e.kind == "order"] == [paid.id]


async def test_r2_03_a_checkout_that_cannot_complete_keeps_the_payment_and_resumes(fixture_stack, make_agent):
    tamper = ToolTamper(fixture_stack.vendors["nordpack-gear"].app, tool="checkout", times=3,
                        fail={"code": "unavailable", "message": "payment processor unavailable"})
    fixture_stack.transport.mount("http://nordpack.test", tamper)
    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    offer = next(o for o in session.offers if o.vendor_id == "nordpack-gear")
    session = await approve(agent, session, offer.offer_id)
    assert tamper.hits == 3  # first attempt + 2 retries with the same idempotency key
    assert session.state == S.FAILED and session.error_code == "checkout_incomplete"
    assert "resume_checkout" in session.error and "refunds payments that no order claims" in session.error
    pending = session.snapshot()["pending_checkout"]
    assert pending["payment_confirmed"] and pending["payment_reference_hint"].startswith("pi_…")
    [paid] = await order_payments(fixture_stack, "acct_nordpack")
    assert paid.status.value == "succeeded" and await vendor_orders(fixture_stack, "nordpack-gear") == []
    assert session.events[-1].data["resumable"] is True

    session = await agent.resume_checkout(session.id)
    assert session.state == S.COMPLETED and session.error is None and session.resumed_at
    assert session.order.receipt_verified and session.order.order.payment_reference == paid.id
    assert len(await vendor_orders(fixture_stack, "nordpack-gear")) == 1
    assert len(await order_payments(fixture_stack, "acct_nordpack")) == 1  # never a second charge
    assert session.pending_checkout is None


async def test_r2_03_shutdown_waits_for_a_purchase_in_progress(fixture_stack, make_agent):
    entered, release = asyncio.Event(), asyncio.Event()
    inner = fixture_stack.vendors["nordpack-gear"].app

    async def slow_checkout(scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "POST":
            body, more = b"", True
            while more:
                msg = await receive()
                body += msg.get("body", b"")
                more = msg.get("more_body", False)
            if b'"checkout"' in body:
                entered.set()
                await release.wait()

            async def replay():
                return {"type": "http.request", "body": body, "more_body": False}

            return await inner(scope, replay, send)
        return await inner(scope, receive, send)

    fixture_stack.transport.mount("http://nordpack.test", slow_checkout)
    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    offer = next(o for o in session.offers if o.vendor_id == "nordpack-gear")
    await agent.decide(session.id, approve=True, offer_id=offer.offer_id)
    await asyncio.wait_for(entered.wait(), 10)
    closing = asyncio.create_task(agent.aclose())
    await asyncio.sleep(0)
    assert not closing.done()  # shutdown waits for the purchase in flight
    release.set()
    await asyncio.wait_for(closing, 10)
    assert session.state == S.COMPLETED and session.order.receipt_verified
    assert len(await vendor_orders(fixture_stack, "nordpack-gear")) == 1


# --------------------------------------------------------------------------- R2-04


async def test_r2_04_a_vendor_answering_garbage_is_skipped_and_the_session_continues(fixture_stack, make_agent):
    inner = fixture_stack.vendors["ohm-supply"].app

    async def garbage(scope, receive, send):
        if scope["type"] == "http" and scope["method"] == "POST":
            body, more = b"", True
            while more:
                msg = await receive()
                body += msg.get("body", b"")
                more = msg.get("more_body", False)
            req = json.loads(body or b"null")
            if isinstance(req, dict) and req.get("method") == "tools/call" and \
                    req["params"]["name"] == "search_products":
                out = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {
                    "content": [{"type": "text", "text": "temporarily unavailable"}]}}).encode()
                await send({"type": "http.response.start", "status": 200, "headers": [
                    (b"content-type", b"application/json"), (b"content-length", str(len(out)).encode())]})
                await send({"type": "http.response.body", "body": out})
                return

            async def replay():
                return {"type": "http.request", "body": body, "more_body": False}

            return await inner(scope, replay, send)
        return await inner(scope, receive, send)

    fixture_stack.transport.mount("http://ohm.test", garbage)
    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    assert session.state == S.AWAITING_APPROVAL, session.error
    assert {s["vendor_id"]: s["reason"] for s in session.skipped} == {"ohm-supply": "error"}
    assert {o.vendor_id for o in session.offers} == {"nordpack-gear"}
    assert (await approve(agent, session)).state == S.COMPLETED


# --------------------------------------------------------------------------- R2-13 / R2-08


async def test_r2_13_the_real_vendor_refunds_and_the_agent_confirms_it_with_the_psp(fixture_stack, make_agent, clock):
    # The checkout reaches the vendor late and without its reservation: the quote has expired, the vendor
    # cannot honour it after verifying the payment, so it claims and refunds the payment (rules 4, 13).
    def late_and_unreserved(args):
        clock.advance(1000)
        args.pop("reservation_id", None)
        return args

    tamper = ToolTamper(fixture_stack.vendors["nordpack-gear"].app, tool="checkout", times=1,
                        rewrite_request=late_and_unreserved)
    fixture_stack.transport.mount("http://nordpack.test", tamper)
    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    first = next(o for o in session.offers if o.vendor_id == "nordpack-gear")
    await agent.decide(session.id, approve=True, offer_id=first.offer_id)
    await agent.wait(session.id, timeout=30)
    assert session.state == S.AWAITING_APPROVAL, session.error
    refund = next(e for e in session.events if e.type == E.QUOTE_REJECTED and e.data.get("refunded"))
    assert refund.data["refund_confirmed"] is True and refund.data["code"] == "quote_expired"
    [refunded] = await order_payments(fixture_stack, "acct_nordpack")
    assert refunded.status.value == "refunded"
    assert session.wallet.ledger.total("order") == Decimal("0.00")

    fresh = next(o for o in session.offers if o.vendor_id == "nordpack-gear")
    assert fresh.offer_id != first.offer_id
    session = await approve(agent, session, fresh.offer_id)
    assert session.state == S.COMPLETED and session.order.order.quote_id == fresh.quote_id
    payments = await order_payments(fixture_stack, "acct_nordpack")
    assert sorted(p.status.value for p in payments) == ["refunded", "succeeded"]
