"""PSP clients (M3): PspWallet / PspGateway / PspAdmin against the in-process simulator."""

import pytest

from ashre.payments.base import PaymentGateway, PaymentWallet, verify_intent
from ashre.payments.psp import PspAdmin, PspGateway, PspWallet
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import PaymentIntentStatus, PayTo
from ashre.psp import create_psp_app
from ashre.testing import routed_client
from tests.platform.payments_contract.contract import run_payment_contract

PSP = "http://psp.test"
KESTREL = PayTo(provider="ashre-pay-sim", account_id="acct_kestrel", psp_url=PSP)
ACCESS_META = {"purpose": "access", "vendor_id": "kestrel-outdoor"}


@pytest.fixture
async def stack(clock):
    app = create_psp_app(clock=clock)
    http, transport = routed_client({PSP: app})
    admin = PspAdmin(PSP, http)
    for acct in ("acct_contract", "acct_other", "acct_kestrel", "acct_voltline"):
        await admin.ensure_account(acct)
    yield http, transport, admin
    await http.aclose()
    app.state.store.close()


async def test_psp_clients_satisfy_payment_contract(stack):
    http, _, admin = stack
    wallet = PspWallet(PSP, http)
    await run_payment_contract(wallet, lambda acct: PspGateway(PSP, acct, http), admin.settle)


async def test_psp_clients_implement_protocols(stack):
    http, _, _ = stack
    assert isinstance(PspWallet(PSP, http), PaymentWallet)
    gw = PspGateway(PSP, "acct_kestrel", http)
    assert isinstance(gw, PaymentGateway) and gw.account_id == "acct_kestrel"


async def test_wallet_converts_to_minor_units_and_passes_metadata(stack):
    http, _, _ = stack
    pi = await PspWallet(PSP, http).pay(amount="0.05", currency="EUR", pay_to=KESTREL, method="card",
                                        payer_id="buyer-1", metadata=ACCESS_META)
    assert pi.amount_minor == 5 and str(pi.amount()) == "0.05"
    assert pi.metadata == ACCESS_META and pi.destination == "acct_kestrel" and pi.payer_id == "buyer-1"
    verify_intent(await PspGateway(PSP, "acct_kestrel", http).retrieve(pi.id), amount="0.05", currency="EUR",
                  destination="acct_kestrel", purpose="access", vendor_id="kestrel-outdoor")


async def test_wallet_does_not_follow_vendor_supplied_psp_url(stack):
    http, _, _ = stack
    evil = PayTo(provider="ashre-pay-sim", account_id="acct_kestrel", psp_url="http://evil.test")
    pi = await PspWallet(PSP, http).pay(amount="1.00", currency="EUR", pay_to=evil, method="card",
                                        payer_id="buyer-1", metadata=ACCESS_META)
    assert pi.status == PaymentIntentStatus.SUCCEEDED  # created on the wallet's own PSP


async def test_wallet_unknown_destination_raises_invalid_request(stack):
    http, _, _ = stack
    with pytest.raises(AshreError) as exc:
        await PspWallet(PSP, http).pay(amount="1.00", currency="EUR", pay_to=PayTo(provider="x", account_id="acct_nobody"),
                                       method="card", payer_id="buyer-1", metadata=ACCESS_META)
    assert exc.value.code == ErrorCode.INVALID_REQUEST


async def test_wallet_rejects_bad_amounts_locally(stack):
    http, _, _ = stack
    wallet = PspWallet(PSP, http)
    for amount, currency in (("1.005", "EUR"), ("0.00", "EUR"), ("1.00", "SEK")):
        with pytest.raises(AshreError) as exc:
            await wallet.pay(amount=amount, currency=currency, pay_to=KESTREL, method="card",
                             payer_id="buyer-1", metadata=ACCESS_META)
        assert exc.value.code == ErrorCode.INVALID_REQUEST


async def test_wallet_idempotency_conflict_surfaces(stack):
    http, _, _ = stack
    wallet = PspWallet(PSP, http)
    await wallet.pay(amount="1.00", currency="EUR", pay_to=KESTREL, method="card", payer_id="buyer-1",
                     metadata=ACCESS_META, idempotency_key="idem-x")
    with pytest.raises(AshreError) as exc:
        await wallet.pay(amount="2.00", currency="EUR", pay_to=KESTREL, method="card", payer_id="buyer-1",
                         metadata=ACCESS_META, idempotency_key="idem-x")
    assert exc.value.code == ErrorCode.IDEMPOTENCY_CONFLICT


async def test_wallet_payer_scoped_retrieve(stack):
    http, _, _ = stack
    wallet = PspWallet(PSP, http)
    pi = await wallet.pay(amount="1.00", currency="EUR", pay_to=KESTREL, method="card", payer_id="buyer-1",
                          metadata=ACCESS_META)
    assert (await wallet.retrieve(pi.id, "buyer-1")).id == pi.id
    with pytest.raises(AshreError) as exc:
        await wallet.retrieve(pi.id, "buyer-2")
    assert exc.value.code == ErrorCode.NOT_FOUND


async def test_gateway_cannot_read_other_vendors_payment(stack):
    http, _, _ = stack
    pi = await PspWallet(PSP, http).pay(amount="1.00", currency="EUR", pay_to=KESTREL, method="card",
                                        payer_id="buyer-1", metadata=ACCESS_META)
    with pytest.raises(AshreError) as exc:
        await PspGateway(PSP, "acct_voltline", http).retrieve(pi.id)
    assert exc.value.code == ErrorCode.NOT_FOUND


@pytest.mark.parametrize("ref", ["", "../accounts", "pi_x/settle", "pi x", "a" * 200])
async def test_gateway_rejects_malformed_references_as_not_found(stack, ref):
    http, _, _ = stack
    with pytest.raises(AshreError) as exc:
        await PspGateway(PSP, "acct_kestrel", http).retrieve(ref)
    assert exc.value.code == ErrorCode.NOT_FOUND


async def test_unreachable_psp_is_unavailable_not_not_found(stack):
    http, transport, _ = stack
    transport.unmount(PSP)
    with pytest.raises(AshreError) as exc:
        await PspGateway(PSP, "acct_kestrel", http).retrieve("pi_000000000000000000000000")
    assert exc.value.code == ErrorCode.UNAVAILABLE and exc.value.http_status == 503
    with pytest.raises(AshreError) as exc:
        await PspGateway(PSP, "acct_kestrel", http).refund("pi_000000000000000000000000")
    assert exc.value.code == ErrorCode.UNAVAILABLE
    with pytest.raises(AshreError) as exc:
        await PspWallet(PSP, http).pay(amount="1.00", currency="EUR", pay_to=KESTREL, method="card",
                                       payer_id="buyer-1", metadata=ACCESS_META)
    assert exc.value.code == ErrorCode.UNAVAILABLE
    assert await PspAdmin(PSP, http).healthy() is False


async def test_gateway_refunds_own_succeeded_payment_only(stack):
    http, _, _ = stack
    wallet = PspWallet(PSP, http)
    kestrel_gw = PspGateway(PSP, "acct_kestrel", http)
    pi = await wallet.pay(amount="18.00", currency="EUR", pay_to=KESTREL, method="card", payer_id="buyer-1",
                          metadata=ACCESS_META)
    with pytest.raises(AshreError) as exc:
        await PspGateway(PSP, "acct_voltline", http).refund(pi.id)
    assert exc.value.code == ErrorCode.NOT_FOUND
    refunded = await kestrel_gw.refund(pi.id)
    assert refunded.status == PaymentIntentStatus.REFUNDED and refunded.id == pi.id
    with pytest.raises(AshreError) as exc:
        await kestrel_gw.refund(pi.id)
    assert exc.value.code == ErrorCode.CONFLICT
    bank = await wallet.pay(amount="5.00", currency="EUR", pay_to=KESTREL, method="bank_transfer",
                            payer_id="buyer-1", metadata=ACCESS_META)
    with pytest.raises(AshreError) as exc:
        await kestrel_gw.refund(bank.id)  # still processing
    assert exc.value.code == ErrorCode.CONFLICT
    for ref in ("pi_unknown_000", "../accounts"):
        with pytest.raises(AshreError) as exc:
            await kestrel_gw.refund(ref)
        assert exc.value.code == ErrorCode.NOT_FOUND


async def test_admin_with_wrong_key_is_unauthorized(stack):
    http, _, _ = stack
    bad = PspAdmin(PSP, http, admin_key="not-the-key")
    with pytest.raises(AshreError) as exc:
        await bad.ensure_account("acct_new")
    assert exc.value.code == ErrorCode.UNAUTHORIZED
    pi = await PspWallet(PSP, http).pay(amount="5.00", currency="EUR", pay_to=KESTREL, method="bank_transfer",
                                        payer_id="buyer-1", metadata=ACCESS_META)
    with pytest.raises(AshreError) as exc:
        await bad.settle(pi.id)
    assert exc.value.code == ErrorCode.UNAUTHORIZED


async def test_admin_settle_refund_and_list(stack):
    http, _, admin = stack
    wallet = PspWallet(PSP, http)
    bank = await wallet.pay(amount="5.00", currency="EUR", pay_to=KESTREL, method="bank_transfer",
                            payer_id="buyer-1", metadata=ACCESS_META)
    assert bank.status == PaymentIntentStatus.PROCESSING
    with pytest.raises(AshreError) as exc:
        await admin.refund(bank.id)
    assert exc.value.code == ErrorCode.CONFLICT
    assert (await admin.settle(bank.id)).status == PaymentIntentStatus.SUCCEEDED
    assert (await admin.refund(bank.id)).status == PaymentIntentStatus.REFUNDED
    listed = await admin.list_for("acct_kestrel")
    assert [i.id for i in listed] == [bank.id]
    assert await admin.list_for("acct_kestrel", status="succeeded") == []
    assert await admin.list_for("acct_voltline") == []
    assert {a["account_id"] for a in await admin.accounts()} >= {"acct_kestrel", "acct_voltline"}
    assert await admin.healthy() is True


async def test_admin_ensure_account_is_idempotent(stack):
    http, _, admin = stack
    a = await admin.ensure_account("acct_kestrel", "Kestrel Outdoor Co.")
    b = await admin.ensure_account("acct_kestrel")
    assert a == b == {"account_id": "acct_kestrel", "display_name": "Kestrel Outdoor Co."}
