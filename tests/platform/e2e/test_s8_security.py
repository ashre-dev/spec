"""S8 — abuse cases against the real network: a replayed payment, a tampered quote and receipt, a payment
to the wrong destination, another payer's order, an unverified vendor, and a mismatched 402 challenge.

Each test drives the buyer agent (and, where the attack is on the vendor, the building blocks an
attacker would use) through the in-process stack with two fixture vendors (Nordpack Gear and Ohm
Supply both sell a 20000 mAh power bank) and asserts that no money moves to the wrong place.
"""

from decimal import Decimal

import pytest

from ashre.buyer.events import AgentEventType as E
from ashre.buyer.events import SessionState as S
from ashre.buyer.trust import TrustStore
from ashre.buyer.vendor_session import VendorSession, VendorToolError
from ashre.buyer.wallet import BuyerWallet, QueryBudget
from ashre.mcp.client import ToolError
from ashre.payments.psp import PspGateway
from ashre.protocol.models import PayTo
from ashre.stack import PSP_URL, VendorHandle
from ashre.vendor.app import create_vendor_app

from ..buyer.tamper import ToolTamper
from .conftest import SHIP_FI, approve, fixture_vendor, shop

pytestmark = pytest.mark.e2e

POWER_BANK = "USB-C power bank 20000mAh"


async def payments_to(stack, account: str):
    return await stack.psp_admin().list_for(account)


async def vendor_session(stack, vendor_id: str, payer_id: str, budget: str = "0.50"):
    """What any other agent (honest or not) can do: talk to the vendor with its own wallet."""
    trust = TrustStore(stack.registry_url, stack.http, clock=stack.clock)
    record = next(r for r in await trust.discover() if r.vendor_id == vendor_id)
    wallet = BuyerWallet(stack.wallet(), QueryBudget(limit=budget), payer_id=payer_id, clock=stack.clock)
    session = VendorSession(record, stack.http, clock=stack.clock)
    await session.connect()
    await session.ensure_access(wallet)
    return session, wallet


def tamper(stack, vendor_id: str, **kw) -> ToolTamper:
    handle = stack.vendors[vendor_id]
    mitm = ToolTamper(handle.app, **kw)
    stack.transport.mount(handle.origin, mitm)
    return mitm


async def bought(agent):
    session = await shop(agent, POWER_BANK)
    cheapest = min(session.offers, key=lambda o: Decimal(o.total))
    session = await approve(agent, session, cheapest.offer_id)
    assert session.state == S.COMPLETED
    return session


# --------------------------------------------------------------------------- replayed payment


async def test_s8_a_replayed_order_or_access_payment_is_refused(fixture_stack, make_agent):
    agent = make_agent(fixture_stack)
    paid = await bought(agent)
    order = paid.order.order
    access_ref = next(e.payment_reference for e in paid.wallet.ledger.entries
                      if e.kind == "access" and e.vendor_id == order.vendor_id)

    session, _ = await vendor_session(fixture_stack, order.vendor_id, "shopper-aino")
    quote = await session.quote([{"sku": order.lines[0].sku, "quantity": 1}], "FI")
    reservation = await session.reserve(quote.quote.quote_id)
    with pytest.raises(VendorToolError) as exc:  # the earlier order's payment, replayed for a new order
        await session.checkout(quote.quote.quote_id, payment_reference=order.payment_reference, shipping=SHIP_FI,
                               reservation_id=reservation.reservation_id)
    assert exc.value.code == "payment_reused"
    with pytest.raises(ToolError) as exc2:  # the access payment, replayed for a second token
        await session.client.call("redeem_access", {"payment_reference": access_ref})
    assert exc2.value.code == "payment_reused"
    orders = (await fixture_stack.admin(order.vendor_id, "GET", "/admin/orders")).json()["items"]
    assert [o["order_id"] for o in orders] == [order.order_id]


# --------------------------------------------------------------------------- tampered quote / receipt


async def test_s8_a_tampered_quote_is_dropped_and_never_paid(fixture_stack, make_agent):
    tamper(fixture_stack, "ohm-supply", tool="create_quote", rewrite=lambda q: {**q, "total": "1.00"})
    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    rejected = [e for e in session.events if e.type == E.QUOTE_REJECTED]
    assert rejected and {e.data["reason"] for e in rejected} == {"signature_invalid"}
    assert {e.data["vendor_id"] for e in rejected} == {"ohm-supply"}
    assert {o.vendor_id for o in session.offers} == {"nordpack-gear"}  # the honest vendor still competes
    session = await approve(agent, session)
    assert session.state == S.COMPLETED and session.order.vendor_id == "nordpack-gear"
    assert not [i for i in await payments_to(fixture_stack, "acct_ohm") if i.metadata.get("purpose") == "order"]


async def test_s8_a_tampered_receipt_is_detected_and_flagged(fixture_stack, make_agent):
    tamper(fixture_stack, "ohm-supply", tool="checkout",
           rewrite=lambda o: {**o, "receipt": {**o["receipt"], "total": "0.01"}})
    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    ohm = next(o for o in session.offers if o.vendor_id == "ohm-supply")
    session = await approve(agent, session, ohm.offer_id)
    assert session.state == S.FAILED and session.error_code == "receipt_invalid"
    assert next(e for e in session.events if e.type == E.RECEIPT_VERIFIED).data["verified"] is False
    assert session.order is not None and not session.order.receipt_verified


# --------------------------------------------------------------------------- wrong destination


async def test_s8_a_quote_that_pays_another_account_is_dropped_even_when_validly_signed(fixture_stack, make_agent):
    key = fixture_stack.vendors["ohm-supply"].config.keypair()  # a compromised vendor signing a bad quote
    tamper(fixture_stack, "ohm-supply", tool="create_quote",
           rewrite=lambda q: key.sign({**q, "pay_to": {**q["pay_to"], "account_id": "acct_nordpack"}}))
    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    reasons = {e.data["reason"] for e in session.events if e.type == E.QUOTE_REJECTED}
    assert reasons == {"pay_to_mismatch"} and {o.vendor_id for o in session.offers} == {"nordpack-gear"}


async def test_s8_a_payment_to_the_wrong_destination_is_refused_by_the_vendor(fixture_stack):
    session, wallet = await vendor_session(fixture_stack, "ohm-supply", "shopper-eve")
    signed = await session.quote([{"sku": "OS-PB-20K", "quantity": 1}], "FI")
    q = signed.quote
    reservation = await session.reserve(q.quote_id)
    wrong = await fixture_stack.wallet().pay(
        amount=q.total, currency=q.currency, pay_to=PayTo(provider="ashre-pay-sim", account_id="acct_nordpack"),
        method="card", payer_id="shopper-eve", metadata={"purpose": "order", "vendor_id": "ohm-supply",
                                                          "quote_id": q.quote_id})
    with pytest.raises(VendorToolError) as exc:
        await session.checkout(q.quote_id, payment_reference=wrong.id, shipping=SHIP_FI,
                               reservation_id=reservation.reservation_id)
    assert exc.value.code == "payment_invalid"
    assert (await fixture_stack.admin("ohm-supply", "GET", "/admin/orders")).json()["items"] == []


# --------------------------------------------------------------------------- another payer's order


async def test_s8_another_payer_cannot_read_reserve_or_check_out_someone_elses_order(fixture_stack, make_agent):
    agent = make_agent(fixture_stack)
    paid = await bought(agent)
    order = paid.order.order

    mallory, wallet = await vendor_session(fixture_stack, order.vendor_id, "shopper-mallory")
    with pytest.raises(VendorToolError) as exc:
        await mallory.order_status(order.order_id, "a-guessed-order-token-0000000000")
    assert exc.value.code == "not_found"
    with pytest.raises(VendorToolError) as exc:
        await mallory.reserve(order.quote_id)
    assert exc.value.code == "quote_not_found"
    own = await fixture_stack.wallet().pay(
        amount=order.total, currency=order.currency, pay_to=PayTo(provider="ashre-pay-sim",
                                                                    account_id=paid.offers[0].quote.pay_to.account_id),
        method="card", payer_id="shopper-mallory",
        metadata={"purpose": "order", "vendor_id": order.vendor_id, "quote_id": order.quote_id})
    with pytest.raises(VendorToolError) as exc:
        await mallory.checkout(order.quote_id, payment_reference=own.id, shipping=SHIP_FI)
    assert exc.value.code == "quote_not_found"  # another payer's quote does not exist for Mallory

    # Mallory's own agent knows nothing of Aino's order, and Aino's secrets never left her agent.
    mallory_agent = make_agent(fixture_stack, payer_id="shopper-mallory", callbacks=False)
    token = agent.order_book.order_token(order.order_id)
    assert token and token not in str(paid.snapshot()) and not mallory_agent.orders()
    result = await mallory_agent.process_callback({"order_id": order.order_id, "vendor_id": order.vendor_id})
    assert not result.known_order and not result.applied


async def test_s8_a_quote_is_bound_to_the_access_token_that_created_it(fixture_stack, make_agent):
    """R1-02 / R2-13 (§4.13.12): Mallory even claims Aino's payer id, with her own access token; the vendor
    answers ``access_denied`` to reserve and checkout of Aino's quote, and Aino's purchase is unaffected."""
    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    offer = next(o for o in session.offers if o.vendor_id == "ohm-supply")

    mallory, _ = await vendor_session(fixture_stack, "ohm-supply", "shopper-aino")  # same payer id, own token
    with pytest.raises(VendorToolError) as exc:
        await mallory.reserve(offer.quote_id)
    assert exc.value.code == "access_denied"
    own = await fixture_stack.wallet().pay(
        amount=offer.total, currency=offer.currency, pay_to=offer.quote.pay_to, method="card",
        payer_id="shopper-aino", metadata={"purpose": "order", "vendor_id": "ohm-supply", "quote_id": offer.quote_id})
    with pytest.raises(VendorToolError) as exc:
        await mallory.checkout(offer.quote_id, payment_reference=own.id, shipping=SHIP_FI,
                               idempotency_key=f"mallory-{offer.quote_id}")
    assert exc.value.code == "access_denied"
    assert (await fixture_stack.admin("ohm-supply", "GET", "/admin/orders")).json()["items"] == []

    session = await approve(agent, session, offer.offer_id)  # the real buyer's token still works
    assert session.state == S.COMPLETED and session.order.order.payment_reference != own.id


# --------------------------------------------------------------------------- unverified vendor


async def test_s8_an_unverified_vendor_is_never_contacted_or_paid(fixture_stack, make_agent):
    config = fixture_vendor("shady-shop", "shady", "acct_shady", [
        {"sku": "SH-PB-20K", "name": "Cheap 20000mAh USB-C Power Bank", "category": "power-banks", "price": "9.99",
         "tags": ["power bank", "usb-c", "20000mah"], "attributes": {"capacity_mah": 20000}}])
    account = await fixture_stack.psp_admin().ensure_account("acct_shady", "Shady")
    app = create_vendor_app(config, clock=fixture_stack.clock, http_client=fixture_stack.http,
                            gateway=PspGateway(PSP_URL, "acct_shady", fixture_stack.http, account["secret_key"]),
                            keypair=config.keypair())
    fixture_stack.mount(config.base_url, app)
    fixture_stack.vendors["shady-shop"] = VendorHandle("shady-shop", config.base_url, app, config, config.admin_key)
    record = await fixture_stack.register("shady-shop", verify=False)
    assert record["verified"] is False

    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    discovered = next(e for e in session.events if e.type == E.REGISTRY_DISCOVERED)
    assert "shady-shop" not in {v["vendor_id"] for v in discovered.data["vendors"]}
    assert all(e.actor != "shady-shop" for e in session.events)
    assert "shady-shop" not in {o.vendor_id for o in session.offers}
    assert await payments_to(fixture_stack, "acct_shady") == []
    assert not await TrustStore(fixture_stack.registry_url, fixture_stack.http).is_trusted("shady-shop")


# --------------------------------------------------------------------------- mismatched 402 challenge


@pytest.mark.parametrize("field,value", [("pay_to", {"provider": "ashre-pay-sim", "account_id": "acct_evil"}),
                                         ("price", "0.50")])
async def test_s8_a_402_challenge_that_differs_from_the_manifest_is_not_paid(fixture_stack, make_agent, field, value):
    tamper(fixture_stack, "ohm-supply", challenge=lambda c: {**c, field: value})
    agent = make_agent(fixture_stack)
    session = await shop(agent, POWER_BANK)
    skip = next(s for s in session.skipped if s["vendor_id"] == "ohm-supply")
    assert skip["reason"] == "challenge_mismatch"
    required = next(e for e in session.events if e.type == E.VENDOR_PAYMENT_REQUIRED and e.actor == "ohm-supply")
    assert required.data["matches_registry"] is False
    assert await payments_to(fixture_stack, "acct_ohm") == []
    assert session.state == S.AWAITING_APPROVAL and {o.vendor_id for o in session.offers} == {"nordpack-gear"}
