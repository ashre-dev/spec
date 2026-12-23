"""Wallet: query budget enforcement, spend ledger, and the approval gate on order payments."""

import asyncio
from decimal import Decimal

import pytest

from ashre.buyer.wallet import (
    Approval,
    ApprovalRequired,
    BudgetExceeded,
    BuyerWallet,
    PaymentFailed,
    PaymentProcessorError,
    QueryBudget,
    QuoteExpired,
    WalletError,
)
from ashre.payments.base import PaymentWallet
from ashre.protocol import models as m
from ashre.testing import test_keypair


def challenge(vendor_id="kestrel-outdoor", price="0.05", currency="EUR", methods=("card",)):
    return m.PaymentChallenge(vendor_id=vendor_id, price=price, currency=currency,
                              pay_to=m.PayTo(provider="ashre-pay-sim", account_id=f"acct_{vendor_id}"),
                              methods=list(methods), token_ttl_seconds=3600)


def signed_quote(clock, *, quote_id="qt_000000000000000000000001", vendor_id="kestrel-outdoor", total="193.90",
                 account="acct_kestrel", ttl=900):
    from ashre.protocol.clock import plus_seconds_iso, utc_iso
    q = m.Quote(quote_id=quote_id, vendor_id=vendor_id, catalog_version=7, currency="EUR", ships_to="FI",
                lines=[m.QuoteLine(sku="KST-JKT-001", name="Storm Shell", quantity=1, unit_price="189.00",
                                   line_total="189.00", product_version=1, status="active")],
                subtotal="189.00", discount="0.00", shipping="4.90", total=total, created_at=utc_iso(clock.now()),
                expires_at=plus_seconds_iso(clock, ttl), pay_to=m.PayTo(provider="ashre-pay-sim", account_id=account))
    return test_keypair(vendor_id).sign(q.model_dump(mode="json"))


# ----------------------------------------------------------------------------- query budget


async def test_access_payments_respect_the_query_budget(wallet, ledger):
    wallet.budget = QueryBudget(limit="0.12", currency="EUR")
    await wallet.pay_access(challenge())
    await wallet.pay_access(challenge("voltline-components"))
    assert wallet.access_spent == Decimal("0.10") and wallet.remaining == Decimal("0.02")
    with pytest.raises(BudgetExceeded) as exc:
        await wallet.pay_access(challenge("third-shop"))
    assert exc.value.attempted == Decimal("0.05") and exc.value.remaining == Decimal("0.02")
    assert len(ledger.intents) == 2  # nothing charged for the refused fee


async def test_access_payment_carries_purpose_and_vendor_metadata(wallet, ledger):
    intent = await wallet.pay_access(challenge())
    assert intent.metadata == {"purpose": "access", "vendor_id": "kestrel-outdoor"}
    assert intent.destination == "acct_kestrel-outdoor" and intent.amount_minor == 5
    entry = wallet.ledger.entries[0]
    assert (entry.kind, entry.amount, entry.payment_reference, entry.status) == ("access", "0.05", intent.id, "succeeded")


async def test_access_refuses_other_currency_unaccepted_method_and_zero_price(wallet):
    with pytest.raises(WalletError, match="priced in USD"):
        await wallet.pay_access(challenge(currency="USD"))
    with pytest.raises(WalletError, match="no instant method"):
        await wallet.pay_access(challenge(methods=("bank_transfer",)))
    with pytest.raises(WalletError, match="no positive price"):
        await wallet.pay_access(challenge(price="0.00"))
    assert wallet.ledger.entries == []


async def test_declined_access_payment_is_recorded_but_not_counted(ledger, clock):
    w = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-decline", clock=clock)
    with pytest.raises(PaymentFailed):
        await w.pay_access(challenge())
    assert w.ledger.entries[0].status == "failed"
    assert w.access_spent == Decimal("0.00") and w.remaining == Decimal("0.50")


class SlowWallet:
    """A PaymentWallet whose payments complete only when released (to interleave coroutines)."""

    def __init__(self, inner):
        self.inner = inner
        self.release = asyncio.Event()
        self.calls = 0

    async def pay(self, **kwargs):
        self.calls += 1
        await self.release.wait()
        return await self.inner.pay(**kwargs)


async def test_parallel_access_payments_never_overspend_the_budget(ledger, clock):
    slow = SlowWallet(ledger.wallet())
    assert isinstance(slow, PaymentWallet)
    w = BuyerWallet(slow, QueryBudget(limit="0.10"), payer_id="buyer-1", clock=clock)
    tasks = [asyncio.create_task(w.pay_access(challenge(f"vendor-{i}"))) for i in range(4)]
    await asyncio.sleep(0)
    slow.release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert sum(isinstance(r, m.PaymentIntent) for r in results) == 2
    assert sum(isinstance(r, BudgetExceeded) for r in results) == 2
    assert slow.calls == 2 and w.access_spent == Decimal("0.10")


# ----------------------------------------------------------------------------- approval gate


async def test_pay_order_with_matching_approval_pays_the_quote_exactly(wallet, ledger, clock):
    quote = signed_quote(clock)
    approval = Approval.grant(quote, clock=clock)
    intent = await wallet.pay_order(quote, approval)
    assert intent.amount_minor == 19390 and intent.destination == "acct_kestrel"
    assert intent.metadata == {"purpose": "order", "vendor_id": "kestrel-outdoor",
                               "quote_id": "qt_000000000000000000000001"}
    assert wallet.ledger.total("order") == Decimal("193.90")
    assert wallet.access_spent == Decimal("0.00")  # orders never touch the query budget


async def test_pay_order_refuses_without_an_approval_object(wallet, ledger, clock):
    quote = signed_quote(clock)
    fake = {"quote_id": quote["quote_id"], "vendor_id": "kestrel-outdoor", "total": "193.90", "currency": "EUR"}
    with pytest.raises(ApprovalRequired):
        await wallet.pay_order(quote, fake)  # a dict is not a human decision
    with pytest.raises(ApprovalRequired):
        await wallet.pay_order(quote, None)
    assert ledger.intents == {}


@pytest.mark.parametrize("field,value", [
    ("total", "1.00"),
    ("quote_id", "qt_ffffffffffffffffffffffff"),
    ("vendor_id", "voltline-components"),
    ("currency", "USD"),
])
async def test_pay_order_refuses_an_approval_for_something_else(wallet, ledger, clock, field, value):
    quote = signed_quote(clock)
    approval = Approval.grant(quote, clock=clock).model_copy(update={field: value})
    with pytest.raises(ApprovalRequired) as exc:
        await wallet.pay_order(quote, approval)
    assert field in exc.value.mismatched
    assert ledger.intents == {}


async def test_pay_order_refuses_a_quote_changed_after_approval(wallet, ledger, clock):
    quote = signed_quote(clock)
    approval = Approval.grant(quote, clock=clock)
    swapped = dict(quote, pay_to={"provider": "ashre-pay-sim", "account_id": "acct_attacker", "psp_url": None})
    with pytest.raises(ApprovalRequired) as exc:
        await wallet.pay_order(swapped, approval)
    assert exc.value.mismatched == ["quote_digest"]
    assert ledger.intents == {}


async def test_approval_without_digest_still_binds_id_vendor_total_currency(wallet, clock):
    quote = signed_quote(clock)
    approval = Approval(quote_id=quote["quote_id"], vendor_id="kestrel-outdoor", total="193.9", currency="eur",
                        approved_at="2027-01-15T10:00:00Z")
    assert approval.total == "193.90" and approval.quote_digest is None
    intent = await wallet.pay_order(quote, approval)
    assert intent.status == m.PaymentIntentStatus.SUCCEEDED
    model_approval = Approval.grant(m.Quote.model_validate(quote), clock=clock)
    assert model_approval.quote_digest is None


def test_approval_is_immutable(clock):
    approval = Approval.grant(signed_quote(clock), clock=clock)
    with pytest.raises(Exception):
        approval.total = "0.01"


async def test_pay_order_refuses_an_expired_quote(wallet, ledger, clock):
    quote = signed_quote(clock, ttl=60)
    approval = Approval.grant(quote, clock=clock)
    clock.advance(61)
    with pytest.raises(QuoteExpired):
        await wallet.pay_order(quote, approval)
    assert ledger.intents == {}


async def test_pay_order_is_idempotent_per_quote(wallet, ledger, clock):
    quote = signed_quote(clock)
    approval = Approval.grant(quote, clock=clock)
    first = await wallet.pay_order(quote, approval)
    second = await wallet.pay_order(quote, approval)
    assert first.id == second.id and len(ledger.intents) == 1


async def test_declined_order_payment_raises_and_is_not_counted(ledger, clock):
    w = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-decline", clock=clock)
    quote = signed_quote(clock)
    with pytest.raises(PaymentFailed):
        await w.pay_order(quote, Approval.grant(quote, clock=clock))
    assert w.ledger.total("order") == Decimal("0.00") and w.ledger.entries[0].status == "failed"


async def test_bank_transfer_order_is_processing_and_counted(wallet, clock):
    quote = signed_quote(clock)
    intent = await wallet.pay_order(quote, Approval.grant(quote, clock=clock), method="bank_transfer")
    assert intent.status == m.PaymentIntentStatus.PROCESSING
    assert wallet.ledger.total("order") == Decimal("193.90")
    assert wallet.ledger.by_vendor() == {"kestrel-outdoor": Decimal("193.90")}


async def test_processor_errors_become_wallet_errors(wallet, ledger, clock):
    """M1.1 point 8: idempotency keys are per payer; reuse with different params → idempotency_conflict."""
    quote = signed_quote(clock)
    approval = Approval.grant(quote, clock=clock)
    paid = await wallet.pay_order(quote, approval)
    ledger.refund(paid.id)
    wallet.mark_refunded(paid.id)
    with pytest.raises(PaymentProcessorError) as exc:  # same key "order-<quote_id>", different method
        await wallet.pay_order(quote, approval, method="bank_transfer")
    assert exc.value.code == "idempotency_conflict" and isinstance(exc.value, WalletError)

    class DownWallet:
        async def pay(self, **kwargs):
            from ashre.protocol.errors import AshreError, ErrorCode
            raise AshreError(ErrorCode.UNAVAILABLE, "psp down")

    w = BuyerWallet(DownWallet(), QueryBudget(limit="0.50"), payer_id="buyer-1", clock=clock)
    with pytest.raises(PaymentProcessorError) as exc:
        await w.pay_access(challenge())
    assert exc.value.code == "unavailable" and w.remaining == Decimal("0.50")


async def test_other_payers_reuse_of_the_same_key_is_independent(ledger, clock):
    quote = signed_quote(clock)
    a = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-a", clock=clock)
    b = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-b", clock=clock)
    pa = await a.pay_order(quote, Approval.grant(quote, clock=clock))
    pb = await b.pay_order(quote, Approval.grant(quote, clock=clock))
    assert pa.id != pb.id


def test_query_budget_validates_money():
    assert QueryBudget(limit="0.5").limit == "0.50"
    with pytest.raises(ValueError):
        QueryBudget(limit="-1")
    with pytest.raises(ValueError):
        QueryBudget(limit="0.123")


# ----------------------------------------------------------------------------- review R1 fixes


async def test_access_is_paid_with_an_instant_method_never_bank_transfer(ledger, clock):
    """R1-09 (PLAN §4.13.14)."""
    w = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-1", method="bank_transfer", clock=clock)
    assert (await w.pay_access(challenge(methods=("card", "bank_transfer")))).method == "card"
    assert (await w.pay_access(challenge("upi-shop", methods=("bank_transfer", "upi")))).method == "upi"
    with pytest.raises(WalletError, match="no instant method"):
        await w.pay_access(challenge("bank-only", methods=("bank_transfer",)))
    assert {i.method for i in ledger.intents.values()} == {"card", "upi"}


async def test_pay_order_refuses_a_method_the_vendor_does_not_accept(wallet, ledger, clock):
    """R1-06: the accepted methods come from the registry manifest."""
    from ashre.buyer.wallet import MethodNotAccepted

    quote = signed_quote(clock)
    with pytest.raises(MethodNotAccepted) as exc:
        await wallet.pay_order(quote, Approval.grant(quote, clock=clock), method="upi",
                               accepted_methods=["card", "bank_transfer"])
    assert exc.value.method == "upi" and ledger.intents == {}
    paid = await wallet.pay_order(quote, Approval.grant(quote, clock=clock), accepted_methods=["card"])
    assert paid.method == "card"


async def test_an_unverified_quote_cannot_be_approved(clock):
    """R1-21: approvals come only from quotes that passed TrustStore.verify_quote."""
    from ashre.buyer.trust import VerificationResult, Verified

    quote = signed_quote(clock)
    with pytest.raises(ApprovalRequired) as exc:
        Approval.grant(quote, clock=clock, verified=VerificationResult(False, "kestrel-outdoor", code="bad_signature"))
    assert exc.value.mismatched == ["signature"]
    with pytest.raises(ApprovalRequired):  # a verification of another vendor's object does not count
        Approval.grant(quote, clock=clock, verified=VerificationResult(True, "voltline-components", kid="v#1"))
    ok = Verified(VerificationResult(True, "kestrel-outdoor", kid="kestrel-outdoor#abc"), m.Quote.model_validate(quote))
    approval = Approval.grant(quote, clock=clock, verified=ok)
    assert approval.verified and approval.signature_kid == "kestrel-outdoor#abc"
    assert not Approval.grant(quote, clock=clock).verified


async def test_pay_order_reverifies_the_quote_signature_when_given_a_trust_store(ledger, clock):
    """R1-21: a wallet holding the TrustStore never pays a quote whose signature does not verify."""
    from ashre.buyer.trust import VerificationResult, Verified
    from ashre.buyer.wallet import UnverifiedQuote

    class Trust:
        def __init__(self, ok):
            self.ok, self.calls = ok, 0

        async def verify_quote(self, raw, vendor_id):
            self.calls += 1
            return Verified(VerificationResult(self.ok, vendor_id, reason=None if self.ok else "bad signature"))

    quote = signed_quote(clock)
    refusing = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50"), payer_id="b", clock=clock, trust=Trust(False))
    with pytest.raises(UnverifiedQuote):
        await refusing.pay_order(quote, Approval.grant(quote, clock=clock))
    assert ledger.intents == {}
    trusting = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50"), payer_id="b", clock=clock, trust=Trust(True))
    assert (await trusting.pay_order(quote, Approval.grant(quote, clock=clock))).status == "succeeded"
    assert trusting.trust.calls == 1


async def test_pay_order_rechecks_quote_arithmetic_and_the_manifest_account(wallet, ledger, clock):
    """R1-21 (PLAN §4.13.1): a signed quote whose totals do not add up is never paid."""
    from ashre.buyer.wallet import InvalidQuote, quote_problems

    bad = signed_quote(clock, total="10.00")
    with pytest.raises(InvalidQuote) as exc:
        await wallet.pay_order(bad, Approval.grant(bad, clock=clock))
    assert exc.value.problems == ["total != subtotal - discount + shipping"]
    good = signed_quote(clock, quote_id="qt_000000000000000000000002")
    with pytest.raises(InvalidQuote, match="registry manifest"):
        await wallet.pay_order(good, Approval.grant(good, clock=clock), pay_to_account="acct_other")
    assert ledger.intents == {}
    assert quote_problems(m.Quote.model_validate(good), ships_to="SE") == ["ships_to FI != SE"]


async def test_a_declined_order_payment_can_be_retried_with_a_fresh_idempotency_key(ledger, clock):
    """R1-22: a decline does not poison the quote; the retry is a new payment, recorded once each."""
    keys = []
    inner = ledger.wallet()

    class FlakyCard:
        async def pay(self, **kw):
            keys.append(kw["idempotency_key"])
            if len(keys) == 1:
                kw["payer_id"] += "-decline"
            return await inner.pay(**kw)

    w = BuyerWallet(FlakyCard(), QueryBudget(limit="0.50"), payer_id="buyer-1", clock=clock)
    quote = signed_quote(clock)
    approval = Approval.grant(quote, clock=clock)
    with pytest.raises(PaymentFailed):
        await w.pay_order(quote, approval)
    paid = await w.pay_order(quote, approval)
    assert paid.status == "succeeded" and keys == [f"order-{quote['quote_id']}", f"order-{quote['quote_id']}-2"]
    assert [e.status for e in w.ledger.entries] == ["failed", "succeeded"]
    assert w.ledger.total("order") == Decimal("193.90")


async def test_r2_03_transient_processor_failures_reuse_the_idempotency_key(ledger, clock):
    """PLAN §4.13.19: unavailable / 5xx are retried with the same key; when they persist the error is
    marked transient and the next call still uses that key (it can never charge twice)."""
    from ashre.protocol.errors import AshreError, ErrorCode

    keys = []
    inner = ledger.wallet()

    class Down:
        failures = 5

        async def pay(self, **kw):
            keys.append(kw["idempotency_key"])
            if self.failures:
                self.failures -= 1
                raise AshreError(ErrorCode.UNAVAILABLE, "psp down", {"http_status": 502})
            return await inner.pay(**kw)

    w = BuyerWallet(Down(), QueryBudget(limit="0.50"), payer_id="buyer-1", clock=clock, psp_retries=2)
    quote = signed_quote(clock)
    approval = Approval.grant(quote, clock=clock)
    with pytest.raises(PaymentProcessorError) as exc:
        await w.pay_order(quote, approval)
    assert exc.value.transient and exc.value.idempotency_key == f"order-{quote['quote_id']}"
    paid = await w.pay_order(quote, approval)  # 2 more failures, then it goes through
    assert paid.status == "succeeded" and set(keys) == {f"order-{quote['quote_id']}"} and len(keys) == 6
    assert len(ledger.intents) == 1 and len(w.ledger.entries) == 1

    access_keys = []

    class Blip:
        calls = 0

        async def pay(self, **kw):
            access_keys.append(kw["idempotency_key"])
            self.calls += 1
            if self.calls == 1:
                raise AshreError(ErrorCode.UNAVAILABLE, "blip")
            return await inner.pay(**kw)

    a = BuyerWallet(Blip(), QueryBudget(limit="0.50"), payer_id="buyer-1", clock=clock)
    assert (await a.pay_access(challenge())).status == "succeeded"
    assert len(access_keys) == 2 and len(set(access_keys)) == 1


async def test_r2_08_confirm_refund_asks_the_processor(ledger, clock):
    class Readable:
        def __init__(self):
            self.inner = ledger.wallet()

        async def pay(self, **kw):
            return await self.inner.pay(**kw)

        async def retrieve(self, ref, payer_id):
            return ledger.intents[ref]

    w = BuyerWallet(Readable(), QueryBudget(limit="0.50"), payer_id="buyer-1", clock=clock)
    quote = signed_quote(clock)
    paid = await w.pay_order(quote, Approval.grant(quote, clock=clock))
    assert await w.confirm_refund(paid.id) == "not_refunded" and w.ledger.total("order") == Decimal("193.90")
    ledger.refund(paid.id)
    assert await w.confirm_refund(paid.id) == "refunded" and w.ledger.total("order") == Decimal("0.00")
    blind = BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50"), payer_id="buyer-1", clock=clock)
    assert await blind.confirm_refund(paid.id) == "unknown"


async def test_concurrent_pay_order_calls_charge_and_record_once(wallet, ledger, clock):
    """R1-22: two concurrent calls for one quote share one payment and one ledger entry."""
    quote = signed_quote(clock)
    approval = Approval.grant(quote, clock=clock)
    first, second = await asyncio.gather(wallet.pay_order(quote, approval), wallet.pay_order(quote, approval))
    assert first.id == second.id and len(ledger.intents) == 1
    assert len(wallet.ledger.entries) == 1 and wallet.ledger.total("order") == Decimal("193.90")
