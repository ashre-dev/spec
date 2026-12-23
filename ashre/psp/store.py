"""SQLite persistence and the payment-intent state machine for ``ashre-pay-sim``.

Schema (PLAN §8)::

    accounts(account_id PK, display_name, secret_key UNIQUE)
    payment_intents(id PK, amount_minor, currency, destination, method, payer_id, metadata_json,
                    status, idempotency_key, created_at, updated_at, failure_reason,
                    UNIQUE(payer_id, idempotency_key))

Each account has a secret key (``sk_`` + 32 random bytes, urlsafe) issued at creation (PLAN §4.13.11,
R1-01). The simulator stores it in clear so the admin can be handed the same key again; a real PSP
would show it once and store a hash.

Idempotency keys are scoped per payer (as Stripe scopes them per account, R0-24): two payers can use
the same key independently, and one payer can never retrieve another's intent by guessing a key.

State machine (same rules as ``ashre.payments.fake.InMemoryPaymentLedger``)::

    requires_confirmation --confirm--> succeeded        (card, upi)
                          --confirm--> processing       (bank_transfer)
                          --confirm--> failed           (payer_id ending "-decline")
                          --fail-----> failed           (admin control)
    processing            --settle---> succeeded
                          --fail-----> failed           (admin control, e.g. bank transfer returned)
    succeeded             --refund---> refunded

Any other transition raises ``AshreError(CONFLICT)``. One connection guarded by an ``RLock``;
every mutation runs inside ``BEGIN IMMEDIATE`` so concurrent requests serialise cleanly.
"""

from __future__ import annotations

import hmac
import json
import os
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

from ..protocol.clock import Clock, utc_iso
from ..protocol.errors import AshreError, ErrorCode
from ..protocol.ids import new_id
from ..protocol.models import PaymentIntent, PaymentIntentCreate, PaymentIntentStatus

S = PaymentIntentStatus

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id   TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    secret_key   TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS payment_intents (
    id              TEXT PRIMARY KEY,
    amount_minor    INTEGER NOT NULL CHECK (amount_minor > 0),
    currency        TEXT NOT NULL,
    destination     TEXT NOT NULL REFERENCES accounts(account_id),
    method          TEXT NOT NULL,
    payer_id        TEXT NOT NULL,
    metadata_json   TEXT NOT NULL,
    status          TEXT NOT NULL,
    idempotency_key TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    failure_reason  TEXT,
    UNIQUE (payer_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS ix_payment_intents_destination ON payment_intents(destination);
"""

DECLINE_SUFFIX = "-decline"


def new_secret_key() -> str:
    """A PSP account secret: ``sk_`` + 32 random bytes, urlsafe base64."""
    return f"sk_{secrets.token_urlsafe(32)}"


class PspStore:
    """Accounts and payment intents for the simulator. Thread-safe."""

    def __init__(self, db_path: str = ":memory:", *, clock: Clock) -> None:
        self.clock = clock
        if db_path != ":memory:":
            parent = os.path.dirname(os.path.abspath(db_path))
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)
            columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(accounts)")}
            if "secret_key" not in columns:  # files created before R1-01
                self._conn.execute("ALTER TABLE accounts ADD COLUMN secret_key TEXT")
                self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_accounts_secret ON accounts(secret_key)")
            for row in self._conn.execute("SELECT account_id FROM accounts WHERE secret_key IS NULL").fetchall():
                self._conn.execute("UPDATE accounts SET secret_key = ? WHERE account_id = ?",
                                   (new_secret_key(), row["account_id"]))

    # ------------------------------------------------------------------ plumbing

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _now(self) -> str:
        return utc_iso(self.clock.now())

    @staticmethod
    def _intent(row: sqlite3.Row) -> PaymentIntent:
        return PaymentIntent(
            id=row["id"], amount_minor=row["amount_minor"], currency=row["currency"],
            destination=row["destination"], method=row["method"], payer_id=row["payer_id"],
            metadata=json.loads(row["metadata_json"]), status=S(row["status"]),
            created_at=row["created_at"], updated_at=row["updated_at"], failure_reason=row["failure_reason"],
        )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ accounts

    def upsert_account(self, account_id: str, display_name: str | None = None) -> dict[str, str]:
        """Create the account (issuing its secret key), or update its display name. Idempotent.

        Returns ``{account_id, display_name, secret_key}``; an existing account keeps its secret.
        """
        with self._tx() as c:
            row = c.execute("SELECT display_name, secret_key FROM accounts WHERE account_id = ?",
                            (account_id,)).fetchone()
            if row is None:
                name, secret = display_name or account_id, new_secret_key()
                c.execute("INSERT INTO accounts(account_id, display_name, secret_key) VALUES (?, ?, ?)",
                          (account_id, name, secret))
            else:
                name, secret = row["display_name"], row["secret_key"]
                if display_name and display_name != name:
                    name = display_name
                    c.execute("UPDATE accounts SET display_name = ? WHERE account_id = ?", (name, account_id))
        return {"account_id": account_id, "display_name": name, "secret_key": secret}

    def get_account(self, account_id: str) -> dict[str, str] | None:
        """Public account data (no secret)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT account_id, display_name FROM accounts WHERE account_id = ?", (account_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_accounts(self) -> list[dict[str, str]]:
        """Public account data (no secrets), by id."""
        with self._lock:
            rows = self._conn.execute("SELECT account_id, display_name FROM accounts ORDER BY account_id").fetchall()
        return [dict(r) for r in rows]

    def authenticates(self, account_id: str, secret_key: str | None) -> bool:
        """True when ``secret_key`` is ``account_id``'s secret (constant-time comparison)."""
        if not secret_key:
            return False
        with self._lock:
            row = self._conn.execute("SELECT secret_key FROM accounts WHERE account_id = ?", (account_id,)).fetchone()
        stored = row["secret_key"] if row else None
        # Compare against a dummy for unknown accounts so timing does not reveal which ids exist.
        return hmac.compare_digest((stored or "sk_unknown_account").encode(), secret_key.encode()) and stored is not None

    def account_for_secret(self, secret_key: str | None) -> str | None:
        """The account a secret belongs to, if any."""
        if not secret_key:
            return None
        with self._lock:
            row = self._conn.execute("SELECT account_id, secret_key FROM accounts WHERE secret_key = ?",
                                     (secret_key,)).fetchone()
        if row is None or not hmac.compare_digest(row["secret_key"].encode(), secret_key.encode()):
            return None
        return row["account_id"]

    # ------------------------------------------------------------------ payment intents

    def create_intent(self, req: PaymentIntentCreate, *, confirm: bool = False) -> tuple[PaymentIntent, bool]:
        """Create (and optionally confirm) an intent. Returns ``(intent, replayed)``.

        A repeated ``(payer_id, idempotency_key)`` with identical parameters returns the stored intent
        in its current state (``replayed=True``). The same payer and key with different parameters is
        an ``idempotency_conflict``: the key is never re-bound and the stored intent is not revealed.
        """
        with self._tx() as c:
            if req.idempotency_key:
                row = c.execute(
                    "SELECT * FROM payment_intents WHERE payer_id = ? AND idempotency_key = ?",
                    (req.payer_id, req.idempotency_key),
                ).fetchone()
                if row is not None:
                    existing = self._intent(row)
                    if not _same_request(existing, req):
                        raise AshreError(
                            ErrorCode.IDEMPOTENCY_CONFLICT,
                            "idempotency_key was already used with different parameters",
                            {"idempotency_key": req.idempotency_key},
                        )
                    return existing, True
            if c.execute("SELECT 1 FROM accounts WHERE account_id = ?", (req.destination,)).fetchone() is None:
                raise AshreError(
                    ErrorCode.INVALID_REQUEST,
                    f"destination account {req.destination!r} does not exist",
                    {"destination": req.destination},
                )
            now = self._now()
            intent_id = new_id("pi")
            c.execute(
                "INSERT INTO payment_intents(id, amount_minor, currency, destination, method, payer_id, "
                "metadata_json, status, idempotency_key, created_at, updated_at, failure_reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (intent_id, req.amount_minor, req.currency, req.destination, req.method, req.payer_id,
                 json.dumps(req.metadata, sort_keys=True), S.REQUIRES_CONFIRMATION.value, req.idempotency_key,
                 now, now),
            )
            if confirm:
                return self._confirm(c, intent_id), False
            return self._get(c, intent_id), False

    def get_intent(self, intent_id: str) -> PaymentIntent | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM payment_intents WHERE id = ?", (intent_id,)).fetchone()
        return self._intent(row) if row else None

    def list_intents(self, destination: str, *, status: PaymentIntentStatus | None = None,
                     limit: int = 100) -> list[PaymentIntent]:
        """Intents destined to ``destination``, newest first."""
        sql = "SELECT * FROM payment_intents WHERE destination = ?"
        args: list[object] = [destination]
        if status is not None:
            sql += " AND status = ?"
            args.append(status.value)
        sql += " ORDER BY rowid DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [self._intent(r) for r in rows]

    def confirm(self, intent_id: str) -> PaymentIntent:
        with self._tx() as c:
            return self._confirm(c, intent_id)

    def settle(self, intent_id: str) -> PaymentIntent:
        """Bank transfer cleared: ``processing`` → ``succeeded``."""
        with self._tx() as c:
            self._require(c, intent_id, S.PROCESSING, "settle")
            return self._set(c, intent_id, S.SUCCEEDED)

    def fail(self, intent_id: str, reason: str) -> PaymentIntent:
        """Admin control: ``processing`` or ``requires_confirmation`` → ``failed`` with ``reason``
        (e.g. a bank transfer that was returned; R1-15)."""
        with self._tx() as c:
            intent = self._get(c, intent_id)
            if intent.status not in (S.PROCESSING, S.REQUIRES_CONFIRMATION):
                raise AshreError(
                    ErrorCode.CONFLICT,
                    f"cannot fail a payment intent in status {intent.status.value!r} "
                    "(needs 'processing' or 'requires_confirmation')",
                    {"id": intent_id, "status": intent.status.value, "action": "fail"},
                )
            return self._set(c, intent_id, S.FAILED, reason)

    def refund(self, intent_id: str, *, account_id: str | None = None) -> PaymentIntent:
        """Full refund: ``succeeded`` → ``refunded``.

        With ``account_id``, only an intent destined to that account can be refunded; any other is
        ``not_found`` (indistinguishable from an unknown id). ``None`` is the admin override.
        """
        with self._tx() as c:
            if account_id is not None and self._get(c, intent_id).destination != account_id:
                raise AshreError(ErrorCode.NOT_FOUND, f"payment intent {intent_id!r} not found", {"id": intent_id})
            self._require(c, intent_id, S.SUCCEEDED, "refund")
            return self._set(c, intent_id, S.REFUNDED)

    # ------------------------------------------------------------------ transitions (inside a tx)

    def _get(self, c: sqlite3.Connection, intent_id: str) -> PaymentIntent:
        row = c.execute("SELECT * FROM payment_intents WHERE id = ?", (intent_id,)).fetchone()
        if row is None:
            raise AshreError(ErrorCode.NOT_FOUND, f"payment intent {intent_id!r} not found", {"id": intent_id})
        return self._intent(row)

    def _require(self, c: sqlite3.Connection, intent_id: str, expected: PaymentIntentStatus, action: str) -> PaymentIntent:
        intent = self._get(c, intent_id)
        if intent.status != expected:
            raise AshreError(
                ErrorCode.CONFLICT,
                f"cannot {action} a payment intent in status {intent.status.value!r} (needs {expected.value!r})",
                {"id": intent_id, "status": intent.status.value, "action": action},
            )
        return intent

    def _confirm(self, c: sqlite3.Connection, intent_id: str) -> PaymentIntent:
        intent = self._require(c, intent_id, S.REQUIRES_CONFIRMATION, "confirm")
        if intent.payer_id.endswith(DECLINE_SUFFIX):
            return self._set(c, intent_id, S.FAILED, "card_declined")
        if intent.method == "bank_transfer":
            return self._set(c, intent_id, S.PROCESSING)
        return self._set(c, intent_id, S.SUCCEEDED)

    def _set(self, c: sqlite3.Connection, intent_id: str, status: PaymentIntentStatus,
             reason: str | None = None) -> PaymentIntent:
        c.execute(
            "UPDATE payment_intents SET status = ?, failure_reason = ?, updated_at = ? WHERE id = ?",
            (status.value, reason, self._now(), intent_id),
        )
        return self._get(c, intent_id)


def _same_request(intent: PaymentIntent, req: PaymentIntentCreate) -> bool:
    return (
        intent.amount_minor == req.amount_minor
        and intent.currency == req.currency
        and intent.destination == req.destination
        and intent.method == req.method
        and intent.metadata == req.metadata
    )
