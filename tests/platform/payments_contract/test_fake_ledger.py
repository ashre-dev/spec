import pytest

from ashre.payments.fake import InMemoryPaymentLedger
from ashre.protocol.errors import AshreError

from .contract import run_payment_contract


async def test_in_memory_ledger_satisfies_payment_contract(clock):
    ledger = InMemoryPaymentLedger(clock)
    await run_payment_contract(ledger.wallet(), ledger.gateway, ledger.settle)


def test_ledger_refund_and_settle_state_rules(clock):
    ledger = InMemoryPaymentLedger(clock)
    pi = ledger.create(amount_minor=100, currency="EUR", destination="acct", method="card", payer_id="b", metadata={})
    assert ledger.refund(pi.id).status == "refunded"
    with pytest.raises(AshreError):
        ledger.refund(pi.id)
    with pytest.raises(AshreError):
        ledger.settle(pi.id)
