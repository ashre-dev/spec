"""The buyer's wallet: a human-approved query budget, a spend ledger, and the approval gate.

Two kinds of money leave the buyer, and each needs a different human "yes":

* **Access fees** (HTTP 402 catalog access) are covered by a ``QueryBudget`` the shopper approves
  once when starting a session ("spend up to €0.50 on catalog access"). ``pay_access`` refuses
  anything beyond it (``BudgetExceeded``) and never pays partially.
* **Purchases** need an ``Approval`` that binds one specific quote: its id, vendor, total and
  currency (and, when created with ``Approval.grant``, a digest of the exact signed quote).
  ``pay_order`` refuses unless the approval matches the quote it is asked to pay. This is the
  structural guarantee that no purchase happens without a human decision: there is no code path
  that pays an order without an ``Approval`` object.

Every payment attempt, successful or not, is recorded in the ``SpendLedger``.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..payments.base import PaymentWallet
from ..protocol import money
from ..protocol.canonical import digest
from ..protocol.clock import Clock, SystemClock, is_past, utc_iso
from ..protocol.errors import AshreError
from ..protocol.models import PaymentChallenge, PaymentIntent, PaymentIntentStatus, PaymentMethod, Quote

SpendKind = Literal["access", "order"]
_COUNTED = (PaymentIntentStatus.SUCCEEDED, PaymentIntentStatus.PROCESSING)


class WalletError(Exception):
    """Base class: the wallet refused to pay (nothing was charged)."""


class BudgetExceeded(WalletError):
    """An access fee would take spending past the human-approved query budget."""

    def __init__(self, attempted: Decimal, remaining: Decimal, currency: str) -> None:
        super().__init__(
            f"access fee {money.format_amount(attempted)} {currency} exceeds the remaining query budget "
            f"{money.format_amount(remaining)} {currency}"
        )
        self.attempted = attempted
        self.remaining = remaining
        self.currency = currency


class ApprovalRequired(WalletError):
    """An order payment was attempted without an approval that matches the quote."""

    def __init__(self, message: str, mismatched: list[str] | None = None) -> None:
        super().__init__(message)
        self.mismatched = mismatched or []


class QuoteExpired(WalletError):
    """The quote's price lock ran out; paying it would be rejected at checkout."""


class PaymentProcessorError(WalletError):
    """The payment processor refused the request (``idempotency_conflict``, ``unavailable``, ...).

    Idempotency keys are scoped per payer: reusing one with different parameters is a conflict.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"payment processor refused: {code}: {message}")
        self.code = code


class PaymentFailed(WalletError):
    """The payment processor declined or failed the payment (recorded in the ledger)."""

    def __init__(self, intent: PaymentIntent) -> None:
        super().__init__(f"payment {intent.id} {intent.status.value}: {intent.failure_reason or 'no reason given'}")
        self.intent = intent


class QueryBudget(BaseModel):
    """The most the shopper allows the agent to spend on paid catalog access in one session."""

    model_config = ConfigDict(frozen=True)

    limit: str
    currency: str = "EUR"

    @field_validator("limit", mode="before")
    @classmethod
    def _limit(cls, v: Any) -> str:
        return money.normalize(v)

    @field_validator("currency", mode="before")
    @classmethod
    def _currency(cls, v: Any) -> str:
        return money.check_currency(v)

    @property
    def limit_decimal(self) -> Decimal:
        return Decimal(self.limit)


class Approval(BaseModel):
    """A human's decision to buy one specific quote. Immutable once created.

    Create it **only** from an explicit shopper action (the console's approve button, the CLI's
    ``--yes``). ``Approval.grant(quote)`` builds one that also binds the exact signed quote via
    ``quote_digest``, so even a swapped ``pay_to`` with the same id and total is refused.
    """

    model_config = ConfigDict(frozen=True)

    quote_id: str
    vendor_id: str
    total: str
    currency: str
    approved_at: str
    approved_by: str = "shopper"
    quote_digest: str | None = None

    @field_validator("total", mode="before")
    @classmethod
    def _total(cls, v: Any) -> str:
        return money.normalize(v)

    @field_validator("currency", mode="before")
    @classmethod
    def _currency(cls, v: Any) -> str:
        return money.check_currency(v)

    @classmethod
    def grant(cls, quote: dict[str, Any] | Quote, *, clock: Clock | None = None, approved_by: str = "shopper") -> "Approval":
        """Record the shopper's approval of ``quote``.

        Pass the quote **dict as received from the vendor** to also bind its exact content
        (``quote_digest``); a parsed ``Quote`` model binds id, vendor, total and currency only,
        because a re-serialised model is not byte-identical to what the vendor signed.
        """
        raw = None if isinstance(quote, Quote) else dict(quote)
        q = quote if isinstance(quote, Quote) else Quote.model_validate(raw)
        return cls(
            quote_id=q.quote_id, vendor_id=q.vendor_id, total=q.total, currency=q.currency,
            approved_at=utc_iso((clock or SystemClock()).now()), approved_by=approved_by,
            quote_digest=digest(raw) if raw is not None else None,
        )


class SpendEntry(BaseModel):
    """One payment attempt."""

    kind: SpendKind
    vendor_id: str
    amount: str
    currency: str
    payment_reference: str
    status: str
    at: str
    quote_id: str | None = None
    method: str = "card"

    @property
    def counted(self) -> bool:
        """Whether this entry is money spent (succeeded, or still processing)."""
        return self.status in {s.value for s in _COUNTED}


@dataclass
class SpendLedger:
    """Every access fee and purchase attempted in a session."""

    entries: list[SpendEntry] = field(default_factory=list)

    def record(self, entry: SpendEntry) -> SpendEntry:
        self.entries.append(entry)
        return entry

    def total(self, kind: SpendKind | None = None, *, currency: str | None = None) -> Decimal:
        """Money spent (succeeded or processing), optionally for one kind and currency."""
        out = Decimal("0.00")
        for e in self.entries:
            if e.counted and (kind is None or e.kind == kind) and (currency is None or e.currency == currency):
                out += Decimal(e.amount)
        return out

    def by_vendor(self, kind: SpendKind | None = None) -> dict[str, Decimal]:
        out: dict[str, Decimal] = {}
        for e in self.entries:
            if e.counted and (kind is None or e.kind == kind):
                out[e.vendor_id] = out.get(e.vendor_id, Decimal("0.00")) + Decimal(e.amount)
        return out

    def to_dicts(self) -> list[dict[str, Any]]:
        return [e.model_dump(mode="json") for e in self.entries]


class BuyerWallet:
    """Pays access fees within the query budget, and orders only with a matching approval."""

    def __init__(
        self,
        payment_wallet: PaymentWallet,
        budget: QueryBudget,
        payer_id: str,
        method: PaymentMethod = "card",
        *,
        clock: Clock | None = None,
        ledger: SpendLedger | None = None,
    ) -> None:
        self.payment_wallet = payment_wallet
        self.budget = budget
        self.payer_id = payer_id
        self.method: PaymentMethod = method
        self.clock = clock or SystemClock()
        self.ledger = ledger or SpendLedger()
        self._pending_access = Decimal("0.00")
        self._paid_orders: dict[str, PaymentIntent] = {}

    # ----------------------------------------------------------------- budget

    @property
    def access_spent(self) -> Decimal:
        return self.ledger.total("access", currency=self.budget.currency)

    @property
    def remaining(self) -> Decimal:
        """Query budget left, counting access payments in flight."""
        return max(Decimal("0.00"), self.budget.limit_decimal - self.access_spent - self._pending_access)

    def can_afford_access(self, challenge: PaymentChallenge) -> bool:
        return challenge.currency == self.budget.currency and Decimal(challenge.price) <= self.remaining

    # ----------------------------------------------------------------- access fees

    async def pay_access(self, challenge: PaymentChallenge) -> PaymentIntent:
        """Pay an HTTP 402 access challenge from the query budget.

        Raises ``BudgetExceeded`` (nothing charged) when the fee does not fit, ``WalletError``
        for an unpayable challenge, and ``PaymentFailed`` when the processor declines. The budget
        is reserved before the payment call, so parallel vendor fan-out can never overspend.
        """
        price = Decimal(challenge.price)
        if challenge.currency != self.budget.currency:
            raise WalletError(
                f"access is priced in {challenge.currency} but the query budget is in {self.budget.currency}"
            )
        if price <= 0:
            raise WalletError("access challenge has no positive price")
        if self.method not in challenge.methods:
            raise WalletError(f"vendor {challenge.vendor_id} does not accept {self.method} for access")
        if price > self.remaining:
            raise BudgetExceeded(price, self.remaining, self.budget.currency)

        self._pending_access += price
        try:
            intent = await self.payment_wallet.pay(
                amount=challenge.price, currency=challenge.currency, pay_to=challenge.pay_to, method=self.method,
                payer_id=self.payer_id, metadata={"purpose": "access", "vendor_id": challenge.vendor_id},
                idempotency_key=f"access-{challenge.vendor_id}-{secrets.token_hex(8)}",
            )
        except AshreError as exc:
            raise PaymentProcessorError(str(exc.code), exc.message) from exc
        finally:
            self._pending_access -= price
        self._record("access", challenge.vendor_id, challenge.price, challenge.currency, intent)
        if intent.status not in _COUNTED:
            raise PaymentFailed(intent)
        return intent

    # ----------------------------------------------------------------- purchases

    def check_approval(self, quote: dict[str, Any], approval: Approval) -> Quote:
        """Validate that ``approval`` authorises paying exactly ``quote``. Returns the parsed quote.

        Raises ``ApprovalRequired`` listing every mismatched field, or ``QuoteExpired``.
        """
        if not isinstance(approval, Approval):
            raise ApprovalRequired("an Approval created from the shopper's decision is required to pay an order")
        q = Quote.model_validate(quote)
        mismatched = []
        if approval.quote_id != q.quote_id:
            mismatched.append("quote_id")
        if approval.vendor_id != q.vendor_id:
            mismatched.append("vendor_id")
        if approval.total != q.total:
            mismatched.append("total")
        if approval.currency != q.currency:
            mismatched.append("currency")
        if approval.quote_digest is not None and approval.quote_digest != digest(dict(quote)):
            mismatched.append("quote_digest")
        if mismatched:
            raise ApprovalRequired(
                f"approval does not match quote {q.quote_id} ({', '.join(mismatched)}); not paying", mismatched
            )
        if is_past(q.expires_at, self.clock):
            raise QuoteExpired(f"quote {q.quote_id} expired at {q.expires_at}; request a new quote")
        return q

    async def pay_order(
        self, quote: dict[str, Any], approval: Approval, *, method: PaymentMethod | None = None
    ) -> PaymentIntent:
        """Pay ``quote`` (the signed dict from the vendor) if and only if ``approval`` matches it.

        Idempotent per quote: paying the same quote again returns the earlier payment instead of
        charging twice. Raises ``ApprovalRequired``, ``QuoteExpired`` or ``PaymentFailed``.
        """
        q = self.check_approval(quote, approval)
        earlier = self._paid_orders.get(q.quote_id)
        if earlier is not None:
            return earlier
        use: PaymentMethod = method or self.method
        try:
            intent = await self.payment_wallet.pay(
                amount=q.total, currency=q.currency, pay_to=q.pay_to, method=use, payer_id=self.payer_id,
                metadata={"purpose": "order", "vendor_id": q.vendor_id, "quote_id": q.quote_id},
                idempotency_key=f"order-{q.quote_id}",  # scoped per payer by the processor
            )
        except AshreError as exc:
            raise PaymentProcessorError(str(exc.code), exc.message) from exc
        self._record("order", q.vendor_id, q.total, q.currency, intent, quote_id=q.quote_id)
        if intent.status not in _COUNTED:
            raise PaymentFailed(intent)
        self._paid_orders[q.quote_id] = intent
        return intent

    def mark_refunded(self, payment_reference: str) -> SpendEntry | None:
        """Record that a vendor refunded ``payment_reference`` (checkout error with
        ``details.refunded``, PLAN §4.13.4). The entry stops counting as spent, and its quote can be
        paid again only after a new approval of a new quote (the old quote id is not reused)."""
        for i, e in enumerate(self.ledger.entries):
            if e.payment_reference == payment_reference:
                updated = e.model_copy(update={"status": PaymentIntentStatus.REFUNDED.value})
                self.ledger.entries[i] = updated
                if e.quote_id is not None:
                    self._paid_orders.pop(e.quote_id, None)
                return updated
        return None

    # ----------------------------------------------------------------- internals

    def _record(self, kind: SpendKind, vendor_id: str, amount: str, currency: str, intent: PaymentIntent,
                quote_id: str | None = None) -> None:
        self.ledger.record(SpendEntry(
            kind=kind, vendor_id=vendor_id, amount=money.normalize(amount), currency=currency,
            payment_reference=intent.id, status=intent.status.value, at=utc_iso(self.clock.now()),
            quote_id=quote_id, method=intent.method,
        ))
