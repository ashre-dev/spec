"""Vendor against the real PSP simulator (``ashre.psp``) via the lazily imported ``PspGateway``.

No gateway is injected: the vendor builds one from ``config.payment.psp_url`` and the shared
``http_client``, exactly as in the dev stack.
"""

from __future__ import annotations

import httpx
import pytest

from ashre.payments.psp import PspAdmin, PspWallet
from ashre.protocol.crypto import verify
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import CheckoutParams, CreateQuoteParams, PaymentIntentStatus, PaymentTerms, PayTo
from ashre.psp import create_psp_app
from ashre.testing import RoutingTransport, test_keypair
from ashre.vendor import create_vendor_app

from .conftest import ACCOUNT, ADDRESS, make_config

PSP = "http://psp.test"


@pytest.fixture
async def stack(clock):
    psp_app = create_psp_app(clock=clock, admin_key="psp-admin-dev")
    transport = RoutingTransport({PSP: psp_app})
    http = httpx.AsyncClient(transport=transport, timeout=10.0)
    account = await PspAdmin(PSP, http, admin_key="psp-admin-dev").ensure_account(ACCOUNT)
    config = make_config(payment=PaymentTerms(account_id=ACCOUNT, methods=["card", "upi", "bank_transfer"],
                                              psp_url=PSP), psp_secret_key=account["secret_key"])
    vendor = create_vendor_app(config, clock=clock, http_client=http, keypair=test_keypair(config.vendor_id))
    transport.mount(config.base_url, vendor)
    yield vendor.state.service, PspWallet(PSP, http), PspAdmin(PSP, http, admin_key="psp-admin-dev")
    vendor.state.service.close()
    await http.aclose()
    psp_app.state.store.close()


async def test_purchase_verified_and_refunded_through_the_psp_simulator(stack, clock):
    service, wallet, admin = stack
    cfg = service.config

    access = await wallet.pay(amount=cfg.access_price, currency="EUR", pay_to=cfg.pay_to, method="card",
                              payer_id="buyer-1", metadata={"purpose": "access", "vendor_id": cfg.vendor_id})
    grant = await service.redeem_access(access.id)
    assert grant.payer_id == "buyer-1"


    quote = service.create_quote(CreateQuoteParams(items=[{"sku": "STOVE-01", "quantity": 1}], ships_to="FI"),
                                 "buyer-1")
    paid = await wallet.pay(amount=quote["total"], currency="EUR", pay_to=cfg.pay_to, method="card",
                            payer_id="buyer-1", metadata={"purpose": "order", "vendor_id": cfg.vendor_id,
                                                          "quote_id": quote["quote_id"]})
    order = await service.checkout(CheckoutParams(quote_id=quote["quote_id"], payment_reference=paid.id,
                                                  shipping=ADDRESS, idempotency_key="psp-order-1"), "buyer-1")
    assert order["status"] == "confirmed" and verify(order["receipt"], service.public_jwk)

    # refund backstop goes through the PSP: quote expired without a reservation
    late = service.create_quote(CreateQuoteParams(items=[{"sku": "LAMP-01", "quantity": 1}], ships_to="FI"),
                                "buyer-1")
    late_pay = await wallet.pay(amount=late["total"], currency="EUR", pay_to=cfg.pay_to, method="card",
                                payer_id="buyer-1", metadata={"purpose": "order", "vendor_id": cfg.vendor_id,
                                                              "quote_id": late["quote_id"]})
    clock.advance(seconds=900)
    with pytest.raises(AshreError) as exc:
        await service.checkout(CheckoutParams(quote_id=late["quote_id"], payment_reference=late_pay.id,
                                              shipping=ADDRESS, idempotency_key="psp-order-2"), "buyer-1")
    assert exc.value.code == ErrorCode.QUOTE_EXPIRED and exc.value.details["refunded"] is True
    assert (await service.gateway.retrieve(late_pay.id)).status == PaymentIntentStatus.REFUNDED


async def test_bank_transfer_settled_by_the_psp_confirms_the_order(stack):
    service, wallet, admin = stack
    cfg = service.config

    quote = service.create_quote(CreateQuoteParams(items=[{"sku": "STOVE-01", "quantity": 2}], ships_to="FI"),
                                 "buyer-1")
    paid = await wallet.pay(amount=quote["total"], currency="EUR", pay_to=cfg.pay_to, method="bank_transfer",
                            payer_id="buyer-1", metadata={"purpose": "order", "vendor_id": cfg.vendor_id,
                                                          "quote_id": quote["quote_id"]})
    order = await service.checkout(CheckoutParams(quote_id=quote["quote_id"], payment_reference=paid.id,
                                                  shipping=ADDRESS, idempotency_key="psp-bank-1"), "buyer-1")
    assert order["status"] == "pending_payment"
    await admin.settle(paid.id)
    confirmed = await service.order_status(order["order_id"], order["order_token"])
    assert confirmed["status"] == "confirmed" and confirmed["status_sequence"] == 2
    assert verify(confirmed["receipt"], service.public_jwk)


async def test_payment_to_another_psp_account_is_invisible_to_the_vendor(stack):
    service, wallet, admin = stack
    await admin.ensure_account("acct_someone_else")

    other = await wallet.pay(amount=service.config.access_price, currency="EUR",
                             pay_to=PayTo(provider="ashre-pay-sim", account_id="acct_someone_else"), method="card",
                             payer_id="buyer-1", metadata={"purpose": "access", "vendor_id": service.config.vendor_id})
    with pytest.raises(AshreError) as exc:
        await service.redeem_access(other.id)
    assert exc.value.code == ErrorCode.PAYMENT_INVALID
