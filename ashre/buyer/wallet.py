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

Every payment attempt, successful or not, is recorded in the ``SpendLedger`` exactly once (keyed by
payment reference, even under concurrent calls).

Review R1 hardening:

* access fees are always paid with an **instant** method (``card``, then ``upi``), never by bank
  transfer, whatever the wallet's order method (PLAN §4.13.14, R1-09);
* ``pay_order`` refuses a method the vendor does not accept (``accepted_methods``, from the
  registry manifest; R1-06), re-checks the quote's arithmetic (§4.13.1) and, given the manifest's
  account, ``pay_to`` (R1-21); with a ``trust`` store it also re-verifies the quote signature, and
  ``Approval.grant(raw, verified=...)`` refuses a quote whose verification failed (R1-21);
* after a failed (declined) order payment a retry uses a new idempotency key
  (``order-<quote_id>-<attempt>``), so the same quote can be paid again (R1-22).
"""

from __future__ import annotations

import asyncio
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
INSTANT_METHODS: tuple[PaymentMethod, ...] = ("card", "upi")
"""Methods that settle at once; the only ones used for access fees (PLAN §4.13.14)."""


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
    ``transient`` is True for ``unavailable`` / 5xx / transport failures: the payment **may** have
    gone through, and repeating the call with the same idempotency key is safe.
    """

    def __init__(self, code: str, message: str, *, transient: bool = False,
                 idempotency_key: str | None = None) -> None:
        super().__init__(f"payment processor refused: {code}: {message}")
        self.code = code
        self.transient = transient
        self.idempotency_key = idempotency_key


def _transient(exc: AshreError) -> bool:
    status = exc.details.get("http_status") if isinstance(exc.details, dict) else None
    return str(exc.code) == "unavailable" or status in (502, 503, 504)


class MethodNotAccepted(WalletError):
    """The vendor does not accept this payment method for orders (nothing was charged)."""

    def __init__(self, method: str, accepted: list[str]) -> None:
        super().__init__(f"the vendor does not accept {method} payments (accepted: {', '.join(accepted) or 'none'})")
        self.method = method
        self.accepted = accepted


class InvalidQuote(WalletError):
    """The quote breaks the protocol's invariants (§4.13.1 arithmetic, ``pay_to``); nothing was charged."""

    def __init__(self, quote_id: str, problems: list[str]) -> None:
        super().__init__(f"quote {quote_id} is invalid: {'; '.join(problems)}")
        self.problems = problems


class UnverifiedQuote(WalletError):
    """The quote's signature does not verify with the vendor's registry key; nothing was charged."""


def quote_problems(quote: Quote, *, ships_to: str | None = None, pay_to_account: str | None = None) -> list[str]:
    """Violations of the quote invariants (PLAN §4.13.1) and, when given, of the expected ``ships_to``
    and ``pay_to`` account (the registry manifest's). Empty when the quote is sound."""
    out: list[str] = []
    dec = Decimal
    for line in quote.lines:
        if dec(line.line_total) != dec(line.unit_price) * line.quantity:
            out.append(f"line {line.sku}: line_total {line.line_total} != {line.quantity} x {line.unit_price}")
        if dec(line.line_discount) < 0 or dec(line.line_discount) > dec(line.line_total):
            out.append(f"line {line.sku}: line_discount {line.line_discount} is out of range")
    if not quote.lines:
        out.append("quote has no lines")
    if sum((dec(line.line_total) for line in quote.lines), dec(0)) != dec(quote.subtotal):
        out.append("subtotal is not the sum of line totals")
    if sum((dec(line.line_discount) for line in quote.lines), dec(0)) != dec(quote.discount):
        out.append("discount is not the sum of line discounts")
    if dec(quote.subtotal) - dec(quote.discount) + dec(quote.shipping) != dec(quote.total):
        out.append("total != subtotal - discount + shipping")
    if ships_to is not None and quote.ships_to != ships_to:
        out.append(f"ships_to {quote.ships_to} != {ships_to}")
    if pay_to_account is not None and quote.pay_to.account_id != pay_to_account:
        out.append(f"pay_to {quote.pay_to.account_id} != the registry manifest's {pay_to_account}")
    return out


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
    verified: bool = False
    """True when granted from a quote whose signature verified (``grant(..., verified=...)``)."""
    signature_kid: str | None = None

    @field_validator("total", mode="before")
    @classmethod
    def _total(cls, v: Any) -> str:
        return money.normalize(v)

    @field_validator("currency", mode="before")
    @classmethod
    def _currency(cls, v: Any) -> str:
        return money.check_currency(v)

    @classmethod
    def grant(cls, quote: dict[str, Any] | Quote, *, clock: Clock | None = None, approved_by: str = "shopper",
              verified: Any = None) -> "Approval":
        """Record the shopper's approval of ``quote``.

        Pass the quote **dict as received from the vendor** to also bind its exact content
        (``quote_digest``); a parsed ``Quote`` model binds id, vendor, total and currency only,
        because a re-serialised model is not byte-identical to what the vendor signed.

        ``verified`` is the outcome of ``TrustStore.verify_quote`` for this quote (a ``Verified`` or
        ``VerificationResult``). When given, a failed verification raises ``ApprovalRequired``: an
        unverified quote can never be approved. The buyer agent always passes it.
        """
        raw = None if isinstance(quote, Quote) else dict(quote)
        q = quote if isinstance(quote, Quote) else Quote.model_validate(raw)
        kid = None
        if verified is not None:
            result = getattr(verified, "result", verified)
            if not getattr(result, "ok", False) or getattr(result, "vendor_id", q.vendor_id) != q.vendor_id:
                raise ApprovalRequired(f"quote {q.quote_id} did not pass signature verification; it cannot be approved",
                                       ["signature"])
            value = getattr(verified, "value", None)
            if value is not None and getattr(value, "quote_id", q.quote_id) != q.quote_id:
                raise ApprovalRequired(f"the verification result is for another quote than {q.quote_id}", ["quote_id"])
            kid = getattr(result, "kid", None)
        return cls(
            quote_id=q.quote_id, vendor_id=q.vendor_id, total=q.total, currency=q.currency,
            approved_at=utc_iso((clock or SystemClock()).now()), approved_by=approved_by,
            quote_digest=digest(raw) if raw is not None else None, verified=verified is not None,
            signature_kid=kid,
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
        trust: Any = None,
        psp_retries: int = 2,
    ) -> None:
        """``method`` is the default **order** method; access always uses an instant method.
        ``trust`` (a ``TrustStore``) makes ``pay_order`` re-verify every quote signature.
        ``psp_retries``: transient processor failures are retried this many times with the same
        idempotency key (PLAN §4.13.19), so a lost response can never charge twice."""
        self.psp_retries = max(0, psp_retries)
        self.payment_wallet = payment_wallet
        self.budget = budget
        self.payer_id = payer_id
        self.method: PaymentMethod = method
        self.clock = clock or SystemClock()
        self.ledger = ledger or SpendLedger()
        self.trust = trust
        self._pending_access = Decimal("0.00")
        self._paid_orders: dict[str, PaymentIntent] = {}
        self._attempts: dict[str, int] = {}
        self._locks: dict[str, asyncio.Lock] = {}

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

    def access_method(self, challenge: PaymentChallenge) -> PaymentMethod:
        """The instant method used to pay ``challenge``: the wallet's method if instant, else card,
        else UPI. Raises ``WalletError`` when the vendor offers no instant method (R1-09)."""
        preferred: list[PaymentMethod] = ([self.method] if self.method in INSTANT_METHODS else []) + list(INSTANT_METHODS)
        for method in preferred:
            if method in challenge.methods:
                return method
        raise WalletError(f"vendor {challenge.vendor_id} offers no instant method (card, upi) for access; "
                          f"access is never paid by bank transfer")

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
        method = self.access_method(challenge)
        if price > self.remaining:
            raise BudgetExceeded(price, self.remaining, self.budget.currency)

        self._pending_access += price
        try:
            intent = await self._pay(
                amount=challenge.price, currency=challenge.currency, pay_to=challenge.pay_to, method=method,
                payer_id=self.payer_id, metadata={"purpose": "access", "vendor_id": challenge.vendor_id},
                idempotency_key=f"access-{challenge.vendor_id}-{secrets.token_hex(8)}",
            )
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
        self,
        quote: dict[str, Any],
        approval: Approval,
        *,
        method: PaymentMethod | None = None,
        accepted_methods: list[str] | tuple[str, ...] | None = None,
        pay_to_account: str | None = None,
    ) -> PaymentIntent:
        """Pay ``quote`` (the signed dict from the vendor) if and only if ``approval`` matches it.

        ``accepted_methods`` and ``pay_to_account`` come from the vendor's **registry manifest**
        (``payment.methods``, ``payment.account_id``). Idempotent per quote: paying the same quote
        again (even concurrently) returns the earlier payment instead of charging twice; after a
        declined attempt the next one uses a new idempotency key. Raises ``ApprovalRequired``,
        ``QuoteExpired``, ``InvalidQuote``, ``MethodNotAccepted``, ``UnverifiedQuote`` or
        ``PaymentFailed`` (all ``WalletError``; nothing is charged except for ``PaymentFailed``,
        whose intent failed).
        """
        q = self.check_approval(quote, approval)
        problems = quote_problems(q, pay_to_account=pay_to_account)
        if problems:
            raise InvalidQuote(q.quote_id, problems)
        use: PaymentMethod = method or self.method
        if accepted_methods is not None and use not in accepted_methods:
            raise MethodNotAccepted(use, list(accepted_methods))
        if self.trust is not None:
            checked = await self.trust.verify_quote(quote, q.vendor_id)
            if not checked.ok:
                raise UnverifiedQuote(f"quote {q.quote_id} does not verify with {q.vendor_id}'s registry key "
                                      f"({checked.result.reason}); not paying")
        lock = self._locks.setdefault(q.quote_id, asyncio.Lock())
        async with lock:
            earlier = self._paid_orders.get(q.quote_id)
            if earlier is not None:
                return earlier
            attempt = self._attempts.get(q.quote_id, 0) + 1
            key = f"order-{q.quote_id}" if attempt == 1 else f"order-{q.quote_id}-{attempt}"
            # Transient failures are retried with the same key; if they persist the outcome is unknown,
            # and the attempt counter is left alone so a later call re-uses the same key (§4.13.19).
            intent = await self._pay(
                amount=q.total, currency=q.currency, pay_to=q.pay_to, method=use, payer_id=self.payer_id,
                metadata={"purpose": "order", "vendor_id": q.vendor_id, "quote_id": q.quote_id},
                idempotency_key=key,  # scoped per payer by the processor
            )
            self._record("order", q.vendor_id, q.total, q.currency, intent, quote_id=q.quote_id)
            if intent.status not in _COUNTED:
                self._attempts[q.quote_id] = attempt  # a retry gets a fresh key (R1-22)
                raise PaymentFailed(intent)
            self._paid_orders[q.quote_id] = intent
            return intent

    async def confirm_refund(self, payment_reference: str) -> Literal["refunded", "not_refunded", "unknown"]:
        """Ask the payment processor (payer scope) whether ``payment_reference`` was refunded (R2-08).

        A vendor's ``refunded: true`` is an unsigned claim; only a processor that reports the intent
        ``refunded`` marks the ledger entry refunded. ``unknown`` when the wallet cannot read
        payments (no ``retrieve``) or the processor does not answer.
        """
        retrieve = getattr(self.payment_wallet, "retrieve", None)
        if retrieve is None:
            return "unknown"
        try:
            intent = await retrieve(payment_reference, self.payer_id)
        except Exception:
            return "unknown"
        if intent.status == PaymentIntentStatus.REFUNDED:
            self.mark_refunded(payment_reference)
            return "refunded"
        for i, e in enumerate(self.ledger.entries):  # record what the processor says, keep counting it
            if e.payment_reference == payment_reference:
                self.ledger.entries[i] = e.model_copy(update={"status": intent.status.value})
        return "not_refunded"

    async def _pay(self, **kwargs: Any) -> PaymentIntent:
        """``payment_wallet.pay`` with transient failures retried under the same idempotency key."""
        for attempt in range(self.psp_retries + 1):
            try:
                return await self.payment_wallet.pay(**kwargs)
            except AshreError as exc:
                if _transient(exc) and attempt < self.psp_retries:
                    continue
                raise PaymentProcessorError(str(exc.code), exc.message, transient=_transient(exc),
                                            idempotency_key=kwargs.get("idempotency_key")) from exc
        raise AssertionError("unreachable")  # pragma: no cover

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
        """Record one payment; a payment reference already in the ledger is updated, never duplicated."""
        entry = SpendEntry(
            kind=kind, vendor_id=vendor_id, amount=money.normalize(amount), currency=currency,
            payment_reference=intent.id, status=intent.status.value, at=utc_iso(self.clock.now()),
            quote_id=quote_id, method=intent.method,
        )
        for i, e in enumerate(self.ledger.entries):
            if e.payment_reference == intent.id:
                self.ledger.entries[i] = entry
                return
        self.ledger.record(entry)
