"""R2-03 contract: the optional PaymentLister capability (fake ledger and the real PSP gateway)."""

import pytest

from ashre.payments.base import PaymentLister
from ashre.payments.fake import InMemoryPaymentLedger
from ashre.payments.psp import PspAdmin, PspGateway, PspWallet
from ashre.protocol.models import PayTo
from ashre.psp.app import create_psp_app
from ashre.testing import routed_client

PAY_TO = PayTo(provider="ashre-pay-sim", account_id="acct_lister")


async def _exercise(wallet, gateway, other_gateway):
    assert isinstance(gateway, PaymentLister)
    a = await wallet.pay(amount="1.00", currency="EUR", pay_to=PAY_TO, method="card", payer_id="b1",
                         metadata={"purpose": "access", "vendor_id": "v"})
    o = await wallet.pay(amount="9.00", currency="EUR", pay_to=PAY_TO, method="card", payer_id="b1",
                         metadata={"purpose": "order", "vendor_id": "v", "quote_id": "qt_1"})
    assert {i.id for i in await gateway.list_payments()} >= {a.id, o.id}
    assert [i.id for i in await gateway.list_payments(purpose="order")] == [o.id]
    assert await other_gateway.list_payments() == []


async def test_fake_ledger_lists_only_its_account(clock):
    ledger = InMemoryPaymentLedger(clock)
    await _exercise(ledger.wallet(), ledger.gateway("acct_lister"), ledger.gateway("acct_other"))


async def test_psp_gateway_lists_only_its_account_with_its_secret(clock):
    http, _ = routed_client({"http://psp.test": create_psp_app(clock=clock, admin_key="admin-test-key")})
    admin = PspAdmin("http://psp.test", http, admin_key="admin-test-key")
    mine = (await admin.ensure_account("acct_lister"))["secret_key"]
    other = (await admin.ensure_account("acct_other"))["secret_key"]
    await _exercise(PspWallet("http://psp.test", http), PspGateway("http://psp.test", "acct_lister", http, mine),
                    PspGateway("http://psp.test", "acct_other", http, other))
    await http.aclose()


def test_r2_06_psp_has_no_public_default_admin_key():
    with pytest.raises(TypeError):
        create_psp_app()  # admin_key is required
