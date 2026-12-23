"""Payment contracts shared by vendor agents and buyer agents.

A vendor never trusts a buyer's claim of payment: it retrieves the payment intent through a
``PaymentGateway`` scoped to its own account, then checks it with ``verify_intent``.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol, runtime_checkable

from ..protocol import money
from ..protocol.errors import AshreError, ErrorCode
from ..protocol.models import PaymentIntent, PaymentIntentStatus, PaymentMethod, PayTo


@runtime_checkable
class PaymentGateway(Protocol):
    """Vendor side. Retrieves intents destined to ``account_id`` only.

    ``retrieve`` raises ``AshreError(NOT_FOUND)`` for unknown references and for intents that
    belong to another account (indistinguishable on purpose).
    """

    account_id: str

    async def retrieve(self, payment_reference: str) -> PaymentIntent: ...

    async def refund(self, payment_reference: str) -> PaymentIntent:
        """Refund a succeeded payment destined to this account (R0-02 backstop: a vendor that
        rejects a checkout after the buyer paid must refund). Raises ``AshreError``."""
        ...


@runtime_checkable
class PaymentLister(Protocol):
    """Optional vendor-side capability: list recent payments destined to the gateway's account.

    Vendors that have it sweep **unclaimed** order payments (paid, but never used by an order: the
    buyer crashed between paying and checkout, or the checkout was rejected before the payment was
    claimed) and refund them (PLAN §4.13 rule 13, R2-03).
    """

    account_id: str

    async def list_payments(self, *, purpose: str | None = None, limit: int = 200) -> list[PaymentIntent]: ...


@runtime_checkable
class PaymentWallet(Protocol):
    """Buyer side. Creates and confirms a payment; returns the resulting intent.

    Card and UPI payments settle immediately (``succeeded``) or fail (``failed``); bank transfers
    stay ``processing`` until the processor settles them.
    """

    async def pay(
        self,
        *,
        amount: Decimal | str,
        currency: str,
        pay_to: PayTo,
        method: PaymentMethod,
        payer_id: str,
        metadata: dict[str, str],
        idempotency_key: str | None = None,
    ) -> PaymentIntent: ...


def verify_intent(
    intent: PaymentIntent,
    *,
    amount: Decimal | str,
    currency: str,
    destination: str,
    purpose: str,
    vendor_id: str,
    quote_id: str | None = None,
    allow_processing: bool = False,
    payer_id: str | None = None,
    allowed_methods: list[str] | None = None,
) -> None:
    """Check that ``intent`` pays exactly what is owed, to whom, for what. Raises ``AshreError``.

    * ``payment_invalid``: wrong amount, currency, destination, purpose, vendor or quote binding.
    * ``payment_failed``: the payment failed, was refunded, or was never confirmed.
    * ``payment_not_settled``: still ``processing`` (unless ``allow_processing``).

    ``quote_id`` is required when ``purpose == "order"``. Pass ``payer_id`` to bind the payment to the
    caller (e.g. the access token's payer) and ``allowed_methods`` to enforce the vendor's methods.
    """
    if purpose == "order" and not quote_id:
        raise ValueError("verify_intent(purpose='order') requires quote_id")
    expected_minor = money.to_minor(amount, currency)
    problems = []
    if intent.destination != destination:
        problems.append("destination")
    if str(intent.currency).upper() != money.check_currency(currency):
        problems.append("currency")
    if intent.amount_minor != expected_minor:
        problems.append("amount")
    md = intent.metadata or {}
    if md.get("purpose") != purpose:
        problems.append("purpose")
    if md.get("vendor_id") != vendor_id:
        problems.append("vendor_id")
    if quote_id is not None and md.get("quote_id") != quote_id:
        problems.append("quote_id")
    if payer_id is not None and intent.payer_id != payer_id:
        problems.append("payer_id")
    if allowed_methods is not None and intent.method not in allowed_methods:
        problems.append("method")
    if problems:
        raise AshreError(
            ErrorCode.PAYMENT_INVALID,
            f"payment {intent.id} does not match what is owed ({', '.join(problems)})",
            {"payment_reference": intent.id, "mismatched": problems,
             "expected": {"amount_minor": expected_minor, "currency": currency, "destination": destination,
                          "purpose": purpose, "vendor_id": vendor_id, "quote_id": quote_id}},
        )
    if intent.status == PaymentIntentStatus.SUCCEEDED:
        return
    if intent.status == PaymentIntentStatus.PROCESSING:
        if allow_processing:
            return
        raise AshreError(ErrorCode.PAYMENT_NOT_SETTLED, f"payment {intent.id} is still processing",
                         {"payment_reference": intent.id, "status": intent.status.value})
    raise AshreError(ErrorCode.PAYMENT_FAILED, f"payment {intent.id} is {intent.status.value}",
                     {"payment_reference": intent.id, "status": intent.status.value,
                      "failure_reason": intent.failure_reason})
