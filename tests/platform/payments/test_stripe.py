"""Stripe rail (M3): StripeWallet / StripeGateway against an in-process fake Stripe (no network)."""

from urllib.parse import parse_qsl

import pytest

from ashre.payments.base import PaymentGateway, PaymentWallet
from ashre.payments.stripe import (
    StripeGateway,
    StripeWallet,
    form_encode,
    intent_from_stripe,
    scoped_idempotency_key,
)
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import PaymentIntentStatus, PayTo
from ashre.testing import routed_client
from tests.platform.payments_contract.contract import run_payment_contract

from .fake_stripe import FakeStripe

KEY = "sk_test_ashre_fake"
ACCT = "acct_1KestrelConnect"
PAY_TO = PayTo(provider="stripe", account_id=ACCT)
META = {"purpose": "order", "vendor_id": "kestrel-outdoor", "quote_id": "qt_1"}


@pytest.fixture
async def stripe(clock):
    fake = FakeStripe(KEY, clock)
    http, transport = routed_client({"https://api.stripe.com": fake.app})
    yield fake, http, transport
    await http.aclose()


async def pay(http, **overrides):
    kwargs = dict(amount="18.00", currency="EUR", pay_to=PAY_TO, method="card", payer_id="buyer-1", metadata=META)
    kwargs.update(overrides)
    return await StripeWallet(KEY, http).pay(**kwargs)


def last_form(fake):
    return dict(fake.requests[-1]["form"])


async def test_stripe_clients_satisfy_payment_contract(stripe):
    fake, http, _ = stripe
    await run_payment_contract(StripeWallet(KEY, http), lambda acct: StripeGateway(KEY, acct, http), fake.settle)


async def test_stripe_clients_implement_protocols(stripe):
    _, http, _ = stripe
    assert isinstance(StripeWallet(KEY, http), PaymentWallet)
    assert isinstance(StripeGateway(KEY, ACCT, http), PaymentGateway)


async def test_card_request_is_form_encoded_destination_charge(stripe):
    fake, http, _ = stripe
    pi = await pay(http, idempotency_key="idem-1")
    req = fake.requests[-1]
    assert req["headers"]["authorization"] == f"Bearer {KEY}"
    assert req["headers"]["content-type"] == "application/x-www-form-urlencoded"
    assert req["headers"]["idempotency-key"] == scoped_idempotency_key("buyer-1", "idem-1")
    form = dict(req["form"])
    assert form["amount"] == "1800" and form["currency"] == "eur" and form["confirm"] == "true"
    assert form["transfer_data[destination]"] == ACCT
    assert form["payment_method"] == "pm_card_visa" and form["payment_method_types[]"] == "card"
    assert form["metadata[purpose]"] == "order" and form["metadata[quote_id]"] == "qt_1"
    assert form["metadata[ashre_payer_id]"] == "buyer-1" and form["metadata[ashre_method]"] == "card"
    assert pi.status == PaymentIntentStatus.SUCCEEDED and pi.amount_minor == 1800 and pi.currency == "EUR"
    assert pi.metadata == META and pi.payer_id == "buyer-1" and pi.destination == ACCT
    assert pi.created_at == "2027-01-15T10:00:00.000Z"


async def test_decline_payer_uses_declined_test_card_and_returns_failed_intent(stripe):
    fake, http, _ = stripe
    pi = await pay(http, payer_id="buyer-decline")
    assert last_form(fake)["payment_method"] == "pm_card_chargeDeclined"
    assert pi.status == PaymentIntentStatus.FAILED and pi.failure_reason == "card_declined"
    again = await StripeGateway(KEY, ACCT, http).retrieve(pi.id)
    assert again.status == PaymentIntentStatus.FAILED


async def test_bank_transfer_uses_sepa_debit_and_stays_processing(stripe):
    fake, http, _ = stripe
    pi = await pay(http, method="bank_transfer")
    form = last_form(fake)
    assert form["payment_method_types[]"] == "sepa_debit"
    assert form["payment_method_data[type]"] == "sepa_debit"
    assert form["payment_method_data[sepa_debit][iban]"] == "DE89370400440532013000"
    assert form["mandate_data[customer_acceptance][type]"] == "offline"
    assert "payment_method" not in form
    assert pi.status == PaymentIntentStatus.PROCESSING and pi.method == "bank_transfer"
    fake.settle(pi.id)
    assert (await StripeGateway(KEY, ACCT, http).retrieve(pi.id)).status == PaymentIntentStatus.SUCCEEDED


async def test_upi_is_charged_instantly_and_reported_as_upi(stripe):
    fake, http, _ = stripe
    pi = await pay(http, method="upi")
    assert last_form(fake)["metadata[ashre_method]"] == "upi"
    assert pi.status == PaymentIntentStatus.SUCCEEDED and pi.method == "upi"


async def test_minor_units_and_lowercase_currency(stripe):
    fake, http, _ = stripe
    await pay(http, amount="0.05")
    assert last_form(fake)["amount"] == "5"
    await pay(http, amount="1234.50", currency="usd")
    assert last_form(fake)["amount"] == "123450" and last_form(fake)["currency"] == "usd"


async def test_idempotency_key_replays_same_intent_and_conflicts_on_change(stripe):
    _, http, _ = stripe
    a = await pay(http, idempotency_key="idem-2")
    b = await pay(http, idempotency_key="idem-2")
    assert a.id == b.id
    with pytest.raises(AshreError) as exc:
        await pay(http, amount="19.00", idempotency_key="idem-2")
    assert exc.value.code == ErrorCode.IDEMPOTENCY_CONFLICT


async def test_gateway_requests_expanded_charge_with_bearer_key(stripe):
    fake, http, _ = stripe
    pi = await pay(http)
    await StripeGateway(KEY, ACCT, http).retrieve(pi.id)
    req = fake.requests[-1]
    assert req["method"] == "GET" and req["headers"]["authorization"] == f"Bearer {KEY}"
    assert ("expand[]", "latest_charge") in req["query"]


async def test_gateway_rejects_intent_destined_to_other_account(stripe):
    _, http, _ = stripe
    pi = await pay(http)
    with pytest.raises(AshreError) as exc:
        await StripeGateway(KEY, "acct_1Voltline", http).retrieve(pi.id)
    assert exc.value.code == ErrorCode.NOT_FOUND


async def test_gateway_rejects_intent_without_destination(stripe):
    fake, http, _ = stripe
    direct = fake.add_intent(metadata={"ashre_payer_id": "buyer-1"})
    with pytest.raises(AshreError) as exc:
        await StripeGateway(KEY, ACCT, http).retrieve(direct["id"])
    assert exc.value.code == ErrorCode.NOT_FOUND


@pytest.mark.parametrize("ref", ["pi_missing", "", "../v1/charges", "pi_x/confirm"])
async def test_gateway_unknown_or_malformed_reference_is_not_found(stripe, ref):
    _, http, _ = stripe
    with pytest.raises(AshreError) as exc:
        await StripeGateway(KEY, ACCT, http).retrieve(ref)
    assert exc.value.code == ErrorCode.NOT_FOUND


async def test_full_refund_maps_to_refunded_partial_stays_succeeded(stripe):
    fake, http, _ = stripe
    gw = StripeGateway(KEY, ACCT, http)
    partial = await pay(http)
    fake.refund(partial.id, amount=500)
    assert (await gw.retrieve(partial.id)).status == PaymentIntentStatus.SUCCEEDED
    full = await pay(http)
    fake.refund(full.id)
    assert (await gw.retrieve(full.id)).status == PaymentIntentStatus.REFUNDED


@pytest.mark.parametrize("stripe_status,extra,expected,reason", [
    ("succeeded", {}, "succeeded", None),
    ("processing", {}, "processing", None),
    ("requires_confirmation", {}, "requires_confirmation", None),
    ("requires_action", {}, "requires_confirmation", None),
    ("requires_capture", {}, "requires_confirmation", None),
    ("requires_payment_method", {}, "requires_confirmation", None),
    ("requires_payment_method", {"last_payment_error": {"code": "card_declined"}}, "failed", "card_declined"),
    ("canceled", {"cancellation_reason": "abandoned"}, "failed", "abandoned"),
    ("canceled", {}, "failed", "canceled"),
])
def test_status_mapping(stripe_status, extra, expected, reason):
    obj = {"id": "pi_1", "amount": 100, "currency": "eur", "status": stripe_status, "created": 1800000000,
           "metadata": {"purpose": "access"}, "transfer_data": {"destination": ACCT}, **extra}
    intent = intent_from_stripe(obj)
    assert intent.status == expected and intent.failure_reason == reason
    assert intent.metadata == {"purpose": "access"}


async def test_reserved_metadata_keys_are_rejected(stripe):
    _, http, _ = stripe
    with pytest.raises(AshreError) as exc:
        await pay(http, metadata={**META, "ashre_payer_id": "someone-else"})
    assert exc.value.code == ErrorCode.INVALID_REQUEST


async def test_bad_secret_key_is_unauthorized(stripe):
    _, http, _ = stripe
    with pytest.raises(AshreError) as exc:
        await StripeWallet("sk_test_wrong", http).pay(amount="1.00", currency="EUR", pay_to=PAY_TO, method="card",
                                                      payer_id="b", metadata=META)
    assert exc.value.code == ErrorCode.UNAUTHORIZED
    with pytest.raises(AshreError) as exc:
        await StripeGateway("sk_test_wrong", ACCT, http).retrieve("pi_whatever")
    assert exc.value.code == ErrorCode.UNAUTHORIZED


async def test_unreachable_stripe_is_unavailable(stripe):
    _, http, transport = stripe
    transport.unmount("https://api.stripe.com")
    with pytest.raises(AshreError) as exc:
        await pay(http)
    assert exc.value.code == ErrorCode.UNAVAILABLE
    with pytest.raises(AshreError) as exc:
        await StripeGateway(KEY, ACCT, http).refund("pi_x")
    assert exc.value.code == ErrorCode.UNAVAILABLE


async def test_gateway_refund_posts_reverse_transfer_refund(stripe):
    fake, http, _ = stripe
    gw = StripeGateway(KEY, ACCT, http)
    pi = await pay(http)
    refunded = await gw.refund(pi.id)
    assert refunded.status == PaymentIntentStatus.REFUNDED
    req = next(r for r in fake.requests if r["path"] == "/v1/refunds")
    form = dict(req["form"])
    assert form["payment_intent"] == pi.id and form["reverse_transfer"] == "true"
    assert req["headers"]["idempotency-key"] == f"ashre-refund-{pi.id}"
    assert req["headers"]["authorization"] == f"Bearer {KEY}"
    with pytest.raises(AshreError) as exc:
        await gw.refund(pi.id)
    assert exc.value.code == ErrorCode.CONFLICT


async def test_gateway_refund_is_scoped_and_needs_succeeded(stripe):
    fake, http, _ = stripe
    pi = await pay(http)
    with pytest.raises(AshreError) as exc:
        await StripeGateway(KEY, "acct_1Voltline", http).refund(pi.id)
    assert exc.value.code == ErrorCode.NOT_FOUND
    bank = await pay(http, method="bank_transfer")
    with pytest.raises(AshreError) as exc:
        await StripeGateway(KEY, ACCT, http).refund(bank.id)
    assert exc.value.code == ErrorCode.CONFLICT
    assert not any(r["path"] == "/v1/refunds" for r in fake.requests)


async def test_idempotency_key_is_scoped_per_payer(stripe):
    fake, http, _ = stripe
    a = await pay(http, idempotency_key="idem-shared")
    key_a = fake.requests[-1]["headers"]["idempotency-key"]
    b = await pay(http, payer_id="mallory", amount="0.01", idempotency_key="idem-shared")
    key_b = fake.requests[-1]["headers"]["idempotency-key"]
    assert a.id != b.id and key_a != key_b
    assert "idem-shared" not in key_a and "buyer-1" not in key_a and len(key_a) <= 255


async def test_invalid_amounts_rejected_before_calling_stripe(stripe):
    fake, http, _ = stripe
    for amount, currency in (("0.00", "EUR"), ("1.001", "EUR"), ("1.00", "SEK")):
        with pytest.raises(AshreError) as exc:
            await pay(http, amount=amount, currency=currency)
        assert exc.value.code == ErrorCode.INVALID_REQUEST
    assert fake.requests == []


def test_live_keys_are_refused_by_default():
    with pytest.raises(ValueError):
        StripeWallet("sk_live_123", http=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        StripeGateway("rk_live_123", ACCT, http=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        StripeWallet("", http=None)  # type: ignore[arg-type]
    assert StripeWallet("sk_live_123", http=None, allow_live=True)  # type: ignore[arg-type]


def test_form_encoding_nests_dicts_lists_and_booleans():
    encoded = form_encode({"a": 1, "b": True, "m": {"k": "v w"}, "l": ["x", "y"], "n": None, "t": {"d": {"e": "f"}}})
    assert parse_qsl(encoded) == [("a", "1"), ("b", "true"), ("m[k]", "v w"), ("l[]", "x"), ("l[]", "y"), ("t[d][e]", "f")]
