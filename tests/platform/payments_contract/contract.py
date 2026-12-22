"""Reusable contract for PaymentWallet / PaymentGateway implementations.

Every implementation (in-memory fake, PSP simulator client, Stripe client) must pass
``run_payment_contract``. Usage from another test module::

    from tests.platform.payments_contract.contract import run_payment_contract
    await run_payment_contract(wallet, gateway_for, settle)
"""

from __future__ import annotations

import inspect
from typing import Any, Awaitable, Callable

import pytest

from ashre.payments.base import PaymentGateway, PaymentWallet, verify_intent
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import PaymentIntentStatus, PayTo

PAY_TO = PayTo(provider="ashre-pay-sim", account_id="acct_contract")
META = {"purpose": "order", "vendor_id": "contract-vendor", "quote_id": "qt_contract"}


async def _maybe(v: Any) -> Any:
    return await v if inspect.isawaitable(v) else v


async def run_payment_contract(
    wallet: PaymentWallet,
    gateway_for: Callable[[str], PaymentGateway],
    settle: Callable[[str], Any | Awaitable[Any]],
) -> None:
    assert isinstance(wallet, PaymentWallet)
    gw = gateway_for("acct_contract")
    assert isinstance(gw, PaymentGateway)
    assert gw.account_id == "acct_contract"

    # card succeeds immediately and is retrievable by the destination account only
    card = await wallet.pay(amount="12.34", currency="EUR", pay_to=PAY_TO, method="card", payer_id="buyer-a", metadata=META)
    assert card.status == PaymentIntentStatus.SUCCEEDED
    assert card.amount_minor == 1234 and card.currency == "EUR" and card.destination == "acct_contract"
    got = await gw.retrieve(card.id)
    assert got.id == card.id and got.status == PaymentIntentStatus.SUCCEEDED and got.metadata == META
    with pytest.raises(AshreError) as exc:
        await gateway_for("acct_other").retrieve(card.id)
    assert exc.value.code == ErrorCode.NOT_FOUND
    with pytest.raises(AshreError) as exc:
        await gw.retrieve("pi_does_not_exist")
    assert exc.value.code == ErrorCode.NOT_FOUND

    # verification helper accepts the exact payment, rejects mismatches
    verify_intent(got, amount="12.34", currency="EUR", destination="acct_contract", purpose="order",
                  vendor_id="contract-vendor", quote_id="qt_contract")
    for kwargs in ({"amount": "12.35"}, {"currency": "USD"}, {"destination": "acct_x"}, {"purpose": "access"},
                   {"vendor_id": "other"}, {"quote_id": "qt_other"}):
        args = dict(amount="12.34", currency="EUR", destination="acct_contract", purpose="order",
                    vendor_id="contract-vendor", quote_id="qt_contract")
        args.update(kwargs)
        with pytest.raises(AshreError) as exc:
            verify_intent(got, **args)
        assert exc.value.code == ErrorCode.PAYMENT_INVALID

    # UPI succeeds immediately
    upi = await wallet.pay(amount="1.00", currency="EUR", pay_to=PAY_TO, method="upi", payer_id="buyer-a", metadata=META)
    assert upi.status == PaymentIntentStatus.SUCCEEDED

    # bank transfer processes until settled
    bank = await wallet.pay(amount="5.00", currency="EUR", pay_to=PAY_TO, method="bank_transfer", payer_id="buyer-a", metadata=META)
    assert bank.status == PaymentIntentStatus.PROCESSING
    with pytest.raises(AshreError) as exc:
        verify_intent(await gw.retrieve(bank.id), amount="5.00", currency="EUR", destination="acct_contract",
                      purpose="order", vendor_id="contract-vendor", quote_id="qt_contract")
    assert exc.value.code == ErrorCode.PAYMENT_NOT_SETTLED
    await _maybe(settle(bank.id))
    assert (await gw.retrieve(bank.id)).status == PaymentIntentStatus.SUCCEEDED

    # declines fail
    declined = await wallet.pay(amount="2.00", currency="EUR", pay_to=PAY_TO, method="card", payer_id="buyer-decline", metadata=META)
    assert declined.status == PaymentIntentStatus.FAILED
    with pytest.raises(AshreError) as exc:
        verify_intent(await gw.retrieve(declined.id), amount="2.00", currency="EUR", destination="acct_contract",
                      purpose="order", vendor_id="contract-vendor", quote_id="qt_contract")
    assert exc.value.code == ErrorCode.PAYMENT_FAILED

    # idempotency key (scoped per payer) returns the same intent; reuse with other params conflicts
    a = await wallet.pay(amount="3.00", currency="EUR", pay_to=PAY_TO, method="card", payer_id="buyer-a",
                         metadata=META, idempotency_key="idem-contract-1")
    b = await wallet.pay(amount="3.00", currency="EUR", pay_to=PAY_TO, method="card", payer_id="buyer-a",
                         metadata=META, idempotency_key="idem-contract-1")
    assert a.id == b.id
    with pytest.raises(AshreError) as exc:
        await wallet.pay(amount="4.00", currency="EUR", pay_to=PAY_TO, method="card", payer_id="buyer-a",
                         metadata=META, idempotency_key="idem-contract-1")
    assert exc.value.code == ErrorCode.IDEMPOTENCY_CONFLICT
    c = await wallet.pay(amount="3.00", currency="EUR", pay_to=PAY_TO, method="card", payer_id="buyer-b",
                         metadata=META, idempotency_key="idem-contract-1")
    assert c.id != a.id  # other payer, independent key space

    # refunds: only the destination account can refund, and only succeeded payments
    with pytest.raises(AshreError) as exc:
        await gateway_for("acct_other").refund(card.id)
    assert exc.value.code == ErrorCode.NOT_FOUND
    refunded = await gw.refund(card.id)
    assert refunded.status == PaymentIntentStatus.REFUNDED
    assert (await gw.retrieve(card.id)).status == PaymentIntentStatus.REFUNDED
    with pytest.raises(AshreError):
        await gw.refund(card.id)

    # payer binding and method allow-list in verify_intent
    p2 = await wallet.pay(amount="1.50", currency="EUR", pay_to=PAY_TO, method="upi", payer_id="buyer-a", metadata=META)
    verify_intent(await gw.retrieve(p2.id), amount="1.50", currency="eur", destination="acct_contract", purpose="order",
                  vendor_id="contract-vendor", quote_id="qt_contract", payer_id="buyer-a", allowed_methods=["upi", "card"])
    with pytest.raises(AshreError):
        verify_intent(await gw.retrieve(p2.id), amount="1.50", currency="EUR", destination="acct_contract",
                      purpose="order", vendor_id="contract-vendor", quote_id="qt_contract", payer_id="buyer-z")
    with pytest.raises(AshreError):
        verify_intent(await gw.retrieve(p2.id), amount="1.50", currency="EUR", destination="acct_contract",
                      purpose="order", vendor_id="contract-vendor", quote_id="qt_contract", allowed_methods=["card"])
    with pytest.raises(ValueError):
        verify_intent(await gw.retrieve(p2.id), amount="1.50", currency="EUR", destination="acct_contract",
                      purpose="order", vendor_id="contract-vendor")
