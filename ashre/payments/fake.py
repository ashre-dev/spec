"""In-memory payment ledger for unit tests. Mirrors the PSP simulator's behaviour.

    ledger = InMemoryPaymentLedger()
    vendor_gateway = ledger.gateway("acct_kestrel")   # PaymentGateway
    buyer_wallet = ledger.wallet()                     # PaymentWallet

Rules (same as ``ashre-pay-sim``): card and UPI succeed immediately; bank transfers stay
``processing`` until ``settle(id)``; a ``payer_id`` ending in ``-decline`` fails.
"""

from __future__ import annotations

from decimal import Decimal

from ..protocol import money
from ..protocol.clock import Clock, SystemClock, utc_iso
from ..protocol.errors import AshreError, ErrorCode
from ..protocol.ids import new_id
from ..protocol.models import PaymentIntent, PaymentIntentStatus, PaymentMethod, PayTo


class InMemoryPaymentLedger:
    def __init__(self, clock: Clock | None = None) -> None:
        self.clock = clock or SystemClock()
        self.intents: dict[str, PaymentIntent] = {}
        self._idem: dict[tuple[str, str], tuple[str, tuple]] = {}

    # ---- buyer side
    def wallet(self) -> "LedgerWallet":
        return LedgerWallet(self)

    # ---- vendor side
    def gateway(self, account_id: str) -> "LedgerGateway":
        return LedgerGateway(self, account_id)

    # ---- processor controls (tests)
    def create(self, *, amount_minor: int, currency: str, destination: str, method: PaymentMethod,
               payer_id: str, metadata: dict[str, str], idempotency_key: str | None = None,
               confirm: bool = True) -> PaymentIntent:
        fingerprint = (amount_minor, money.check_currency(currency), destination, method, tuple(sorted(metadata.items())))
        if idempotency_key and (payer_id, idempotency_key) in self._idem:
            existing_id, existing_fp = self._idem[(payer_id, idempotency_key)]
            if existing_fp != fingerprint:
                raise AshreError(ErrorCode.IDEMPOTENCY_CONFLICT,
                                 "idempotency key reused with different payment parameters")
            return self.intents[existing_id]
        now = utc_iso(self.clock.now())
        intent = PaymentIntent(
            id=new_id("pi"), amount_minor=amount_minor, currency=money.check_currency(currency),
            destination=destination, method=method, payer_id=payer_id, metadata=dict(metadata),
            status=PaymentIntentStatus.REQUIRES_CONFIRMATION, created_at=now, updated_at=now,
        )
        self.intents[intent.id] = intent
        if idempotency_key:
            self._idem[(payer_id, idempotency_key)] = (intent.id, fingerprint)
        return self.confirm(intent.id) if confirm else intent

    def confirm(self, intent_id: str) -> PaymentIntent:
        intent = self.intents[intent_id]
        if intent.status != PaymentIntentStatus.REQUIRES_CONFIRMATION:
            raise AshreError(ErrorCode.CONFLICT, f"payment {intent_id} is {intent.status.value}, not requires_confirmation")
        if intent.payer_id.endswith("-decline"):
            return self._set(intent_id, PaymentIntentStatus.FAILED, "card_declined")
        if intent.method == "bank_transfer":
            return self._set(intent_id, PaymentIntentStatus.PROCESSING)
        return self._set(intent_id, PaymentIntentStatus.SUCCEEDED)

    def settle(self, intent_id: str) -> PaymentIntent:
        if self.intents[intent_id].status != PaymentIntentStatus.PROCESSING:
            raise AshreError(ErrorCode.CONFLICT, "only processing payments can be settled")
        return self._set(intent_id, PaymentIntentStatus.SUCCEEDED)

    def refund(self, intent_id: str) -> PaymentIntent:
        if self.intents[intent_id].status != PaymentIntentStatus.SUCCEEDED:
            raise AshreError(ErrorCode.CONFLICT, "only succeeded payments can be refunded")
        return self._set(intent_id, PaymentIntentStatus.REFUNDED)

    def tamper(self, intent_id: str, **fields: object) -> PaymentIntent:
        """Test helper: overwrite fields of a stored intent."""
        self.intents[intent_id] = self.intents[intent_id].model_copy(update=fields)
        return self.intents[intent_id]

    def _set(self, intent_id: str, status: PaymentIntentStatus, reason: str | None = None) -> PaymentIntent:
        updated = self.intents[intent_id].model_copy(
            update={"status": status, "failure_reason": reason, "updated_at": utc_iso(self.clock.now())}
        )
        self.intents[intent_id] = updated
        return updated


class LedgerWallet:
    def __init__(self, ledger: InMemoryPaymentLedger) -> None:
        self.ledger = ledger

    async def pay(self, *, amount: Decimal | str, currency: str, pay_to: PayTo, method: PaymentMethod,
                  payer_id: str, metadata: dict[str, str], idempotency_key: str | None = None) -> PaymentIntent:
        return self.ledger.create(
            amount_minor=money.to_minor(amount, currency), currency=currency, destination=pay_to.account_id,
            method=method, payer_id=payer_id, metadata=metadata, idempotency_key=idempotency_key,
        )


class LedgerGateway:
    def __init__(self, ledger: InMemoryPaymentLedger, account_id: str) -> None:
        self.ledger = ledger
        self.account_id = account_id

    async def retrieve(self, payment_reference: str) -> PaymentIntent:
        intent = self.ledger.intents.get(payment_reference)
        if intent is None or intent.destination != self.account_id:
            raise AshreError(ErrorCode.NOT_FOUND, f"payment {payment_reference!r} not found")
        return intent

    async def list_payments(self, *, purpose: str | None = None, limit: int = 200) -> list[PaymentIntent]:
        mine = [i for i in self.ledger.intents.values() if i.destination == self.account_id
                and (purpose is None or (i.metadata or {}).get("purpose") == purpose)]
        return sorted(mine, key=lambda i: i.created_at, reverse=True)[:limit]

    async def refund(self, payment_reference: str) -> PaymentIntent:
        await self.retrieve(payment_reference)  # scope check
        return self.ledger.refund(payment_reference)
