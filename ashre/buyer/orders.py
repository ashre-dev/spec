"""The buyer's order book (SQLite): orders, receipts, receipt verification, status history.

    book = OrderBook("var/console.db", clock=clock)
    book.save(placed.order, raw=placed.raw, receipt_verification=result)
    book.apply_callback(callback_dict, verified=(await trust.verify(callback_dict, vendor_id)).ok)
    lines = book.lines_for_reorder(order_id)

Only **verified** callbacks whose ``sequence`` is greater than the last applied one change an
order's status (PLAN §4.13.10); replays and older callbacks are ignored. A saved order's own
``status_sequence`` (from checkout or ``order_status``) counts as applied on the same counter. Every callback is still kept
in the history (with ``applied`` and a reason) so the console can show rejected or stale updates.

The secret ``order_token`` (which authorizes the free ``order_status`` tool) is stored in its own
column and never appears in ``OrderRecord.raw``, ``order`` or history; ``order_token(order_id)``
returns it for ``order_status`` calls, and ``OrderRecord.order_token_hint`` is a redacted form.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from ..mcp.client import redact
from ..protocol.clock import Clock, SystemClock, utc_iso
from ..protocol.models import Order, OrderCallback, OrderStatus, Receipt

_SCHEMA = """
CREATE TABLE IF NOT EXISTS buyer_orders (
    order_id TEXT PRIMARY KEY,
    vendor_id TEXT NOT NULL,
    quote_id TEXT NOT NULL,
    payer_id TEXT NOT NULL,
    status TEXT NOT NULL,
    status_at TEXT NOT NULL,
    total TEXT NOT NULL,
    currency TEXT NOT NULL,
    payment_reference TEXT NOT NULL,
    tracking_number TEXT,
    session_id TEXT,
    order_token TEXT,
    callback_sequence INTEGER NOT NULL DEFAULT 0,
    callbacks TEXT,
    body_json TEXT NOT NULL,
    receipt_json TEXT,
    receipt_verified INTEGER NOT NULL DEFAULT 0,
    receipt_kid TEXT,
    receipt_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS buyer_order_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL,
    status TEXT NOT NULL,
    at TEXT NOT NULL,
    source TEXT NOT NULL,
    verified INTEGER NOT NULL,
    applied INTEGER NOT NULL,
    reason TEXT,
    payload_json TEXT,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS buyer_order_history_order ON buyer_order_history(order_id, id);
"""

_RANK = {"pending_payment": 0, "confirmed": 1, "packed": 2, "shipped": 3, "delivered": 4, "cancelled": 5}
"""Order progression; a re-saved order (e.g. from ``order_status``) never moves backwards."""


@dataclass
class HistoryEntry:
    """One status report about an order (checkout, poll, or vendor callback)."""

    status: str
    at: str
    source: str
    verified: bool
    applied: bool
    reason: str | None = None
    payload: dict[str, Any] | None = None


@dataclass
class OrderRecord:
    """An order as the buyer stores it."""

    order: Order
    raw: dict[str, Any]
    status: OrderStatus
    receipt_raw: dict[str, Any] | None
    receipt_verified: bool
    receipt_kid: str | None
    receipt_reason: str | None
    tracking_number: str | None
    session_id: str | None
    created_at: str
    updated_at: str
    history: list[HistoryEntry] = field(default_factory=list)
    callback_sequence: int = 0
    """Highest status sequence applied: a vendor callback's ``sequence`` or a saved order's
    ``status_sequence`` (0 = none)."""
    order_token_hint: str | None = None
    callbacks: str | None = None
    """``on`` (the vendor pushes signed status callbacks), ``off`` (follow the order by polling
    ``refresh_order``: no callback URL, or the vendor refused it, R2-01) or None (unknown)."""
    """Redacted ``order_token`` (``abc…wxyz``), safe to show; the secret is ``OrderBook.order_token``."""

    @property
    def order_id(self) -> str:
        return self.order.order_id

    @property
    def vendor_id(self) -> str:
        return self.order.vendor_id

    def public_dict(self) -> dict[str, Any]:
        """Everything the console may show about this order (no secrets)."""
        return {
            "order": self.raw, "status": self.status.value, "receipt": self.receipt_raw,
            "receipt_verified": self.receipt_verified, "receipt_kid": self.receipt_kid,
            "receipt_reason": self.receipt_reason, "tracking_number": self.tracking_number,
            "session_id": self.session_id, "created_at": self.created_at, "updated_at": self.updated_at,
            "callback_sequence": self.callback_sequence, "order_token_hint": self.order_token_hint,
            "callbacks": self.callbacks,
            "history": [h.__dict__ for h in self.history],
        }


@dataclass
class CallbackOutcome:
    """What ``apply_callback`` did with one callback."""

    applied: bool
    reason: str
    record: OrderRecord | None


@dataclass
class ReorderLine:
    """One line of a past order, for building a reorder (resolve successors before quoting)."""

    sku: str
    quantity: int
    name: str
    unit_price: str
    product_version: int
    replaced_by: str | None = None
    """Successor hint the vendor gave on the original quote line, if any."""


def _ver(result: Any) -> tuple[bool, str | None, str | None]:
    """Normalise a verification result (``VerificationResult``, dict, bool or None)."""
    if result is None:
        return False, None, "not verified"
    if isinstance(result, bool):
        return result, None, None if result else "verification failed"
    if isinstance(result, dict):
        return bool(result.get("ok")), result.get("kid"), result.get("reason")
    return bool(getattr(result, "ok", False)), getattr(result, "kid", None), getattr(result, "reason", None)


class OrderBook:
    """Persistent store of the buyer's orders."""

    def __init__(self, db_path: str = ":memory:", *, clock: Clock | None = None) -> None:
        self.clock = clock or SystemClock()
        self._lock = threading.RLock()
        self._db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(_SCHEMA)
            columns = {r["name"] for r in self._db.execute("PRAGMA table_info(buyer_orders)")}
            if "callbacks" not in columns:  # order books created before R2-01
                self._db.execute("ALTER TABLE buyer_orders ADD COLUMN callbacks TEXT")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ----------------------------------------------------------------- writes

    def save(
        self,
        order: Order | dict[str, Any],
        *,
        raw: dict[str, Any] | None = None,
        receipt_verification: Any = None,
        session_id: str | None = None,
        source: str = "checkout",
        callbacks: str | None = None,
    ) -> OrderRecord:
        """Insert or replace an order with its receipt and the receipt's verification result.

        ``raw`` is the order dict as received (its ``receipt`` is stored verbatim for later
        re-verification). Saving an order again (e.g. ``pending_payment`` → ``confirmed`` after
        ``order_status``) updates it and appends to its history. ``callbacks`` (``on``/``off``) records
        whether the vendor will push status callbacks for this order; None keeps the stored value.
        """
        raw_dict = dict(raw) if raw is not None else (dict(order) if isinstance(order, dict) else order.model_dump(mode="json"))
        token = raw_dict.pop("order_token", None) or (order.order_token if isinstance(order, Order) else None)
        model = Order.model_validate(raw_dict)  # parsed from the token-free dict: no secret in the model
        receipt_raw = raw_dict.get("receipt") if isinstance(raw_dict.get("receipt"), dict) else None
        verified, kid, reason = _ver(receipt_verification) if receipt_raw is not None else (False, None, "no receipt yet")
        now = utc_iso(self.clock.now())
        with self._lock:
            existing = self._db.execute(
                "SELECT created_at, session_id, order_token, callback_sequence, status, status_at, tracking_number,"
                " callbacks"
                " FROM buyer_orders WHERE order_id = ?", (model.order_id,)).fetchone()
            created = existing["created_at"] if existing else now
            sess = session_id or (existing["session_id"] if existing else None)
            token = token or (existing["order_token"] if existing else None)
            last = int(existing["callback_sequence"]) if existing else 0
            # A polled/checkout Order and vendor callbacks share one counter (PLAN §4.13.10): the order's
            # ``status_sequence`` counts as applied, so a callback replaying it is ignored later.
            sequence = max(last, model.status_sequence)
            status, status_at, tracking = model.status.value, model.updated_at, model.tracking_number
            if existing is not None and (model.status_sequence < last or _RANK[existing["status"]] > _RANK[status]):
                # A verified callback already moved the order further on; a re-save never rolls it back.
                status, status_at = existing["status"], existing["status_at"]
            if existing is not None:
                tracking = tracking or existing["tracking_number"]
                callbacks = callbacks or existing["callbacks"]
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "INSERT OR REPLACE INTO buyer_orders (order_id, vendor_id, quote_id, payer_id, status, status_at,"
                    " total, currency, payment_reference, tracking_number, session_id, order_token, callback_sequence,"
                    " body_json, receipt_json, receipt_verified, receipt_kid, receipt_reason, created_at, updated_at,"
                    " callbacks) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (model.order_id, model.vendor_id, model.quote_id, model.payer_id, status,
                     status_at, model.total, model.currency, model.payment_reference, tracking,
                     sess, token, sequence, json.dumps(raw_dict, sort_keys=True, ensure_ascii=False),
                     json.dumps(receipt_raw, sort_keys=True, ensure_ascii=False) if receipt_raw is not None else None,
                     1 if verified else 0, kid, reason, created, now, callbacks),
                )
                self._history(model.order_id, model.status.value, model.updated_at, source, verified=True,
                              applied=True, reason=None, payload=None)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        record = self.get(model.order_id)
        assert record is not None
        return record

    def _history(self, order_id: str, status: str, at: str, source: str, *, verified: bool, applied: bool,
                 reason: str | None, payload: dict[str, Any] | None) -> None:
        self._db.execute(
            "INSERT INTO buyer_order_history (order_id, status, at, source, verified, applied, reason, payload_json,"
            " recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (order_id, status, at, source, 1 if verified else 0, 1 if applied else 0, reason,
             json.dumps(payload, sort_keys=True, ensure_ascii=False) if payload is not None else None,
             utc_iso(self.clock.now())),
        )

    def apply_callback(self, callback: dict[str, Any], verified: bool) -> CallbackOutcome:
        """Record a vendor ``order.status_changed`` callback; apply it only if ``verified`` and new.

        Applied only when the signature was verified (by the caller, e.g.
        ``TrustStore.verify_callback``), the vendor owns the order, and ``sequence`` is greater than
        the last applied one. Replays and out-of-order callbacks are kept in history, not applied.
        """
        try:
            cb = OrderCallback.model_validate(callback)
        except ValidationError as exc:
            return CallbackOutcome(False, f"malformed callback: {exc.error_count()} errors", None)
        with self._lock:
            row = self._db.execute("SELECT vendor_id, callback_sequence FROM buyer_orders WHERE order_id = ?",
                                   (cb.order_id,)).fetchone()
            if row is None:
                return CallbackOutcome(False, "unknown order", None)
            last = int(row["callback_sequence"])
            reason: str | None = None
            if not verified:
                reason = "signature not verified"
            elif cb.vendor_id != row["vendor_id"]:
                reason = f"vendor {cb.vendor_id} does not own this order"
            elif cb.sequence <= last:
                reason = f"replayed or out of order: sequence {cb.sequence} <= last applied {last}"
            applied = reason is None
            self._db.execute("BEGIN IMMEDIATE")
            try:
                if applied:
                    self._db.execute(
                        "UPDATE buyer_orders SET status = ?, status_at = ?, callback_sequence = ?,"
                        " tracking_number = COALESCE(?, tracking_number), updated_at = ? WHERE order_id = ?",
                        (cb.status.value, cb.at, cb.sequence, cb.tracking_number, utc_iso(self.clock.now()),
                         cb.order_id),
                    )
                self._history(cb.order_id, cb.status.value, cb.at, "callback", verified=verified, applied=applied,
                              reason=reason, payload=dict(callback))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return CallbackOutcome(applied, reason or "applied", self.get(cb.order_id))

    # ----------------------------------------------------------------- reads

    def _record(self, row: sqlite3.Row) -> OrderRecord:
        raw = json.loads(row["body_json"])
        hist = [
            HistoryEntry(status=h["status"], at=h["at"], source=h["source"], verified=bool(h["verified"]),
                         applied=bool(h["applied"]), reason=h["reason"],
                         payload=json.loads(h["payload_json"]) if h["payload_json"] else None)
            for h in self._db.execute(
                "SELECT * FROM buyer_order_history WHERE order_id = ? ORDER BY id", (row["order_id"],))
        ]
        return OrderRecord(
            order=Order.model_validate(raw), raw=raw, status=OrderStatus(row["status"]),
            receipt_raw=json.loads(row["receipt_json"]) if row["receipt_json"] else None,
            receipt_verified=bool(row["receipt_verified"]), receipt_kid=row["receipt_kid"],
            receipt_reason=row["receipt_reason"], tracking_number=row["tracking_number"],
            session_id=row["session_id"], created_at=row["created_at"], updated_at=row["updated_at"], history=hist,
            callback_sequence=int(row["callback_sequence"]),
            order_token_hint=redact({"order_token": row["order_token"]})["order_token"] if row["order_token"] else None,
            callbacks=row["callbacks"],
        )

    def get(self, order_id: str) -> OrderRecord | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM buyer_orders WHERE order_id = ?", (order_id,)).fetchone()
            return None if row is None else self._record(row)

    def list(self, *, vendor_id: str | None = None, status: str | None = None, limit: int = 100) -> list[OrderRecord]:
        """Orders, newest first, optionally filtered."""
        sql, args = "SELECT * FROM buyer_orders WHERE 1=1", []
        if vendor_id:
            sql += " AND vendor_id = ?"
            args.append(vendor_id)
        if status:
            sql += " AND status = ?"
            args.append(status)
        sql += " ORDER BY created_at DESC, order_id DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            return [self._record(r) for r in self._db.execute(sql, args).fetchall()]

    def order_token(self, order_id: str) -> str | None:
        """The secret ``order_token`` for ``VendorSession.order_status``. Never show it to users."""
        with self._lock:
            row = self._db.execute("SELECT order_token FROM buyer_orders WHERE order_id = ?", (order_id,)).fetchone()
        return None if row is None else row["order_token"]

    def receipt(self, order_id: str) -> Receipt | None:
        record = self.get(order_id)
        return None if record is None or record.receipt_raw is None else Receipt.model_validate(record.receipt_raw)

    def lines_for_reorder(self, order_id: str) -> list[ReorderLine]:
        """The lines of a past order (SKU, quantity, what was paid). Raises ``KeyError`` if unknown."""
        record = self.get(order_id)
        if record is None:
            raise KeyError(order_id)
        return [ReorderLine(sku=line.sku, quantity=line.quantity, name=line.name, unit_price=line.unit_price,
                            product_version=line.product_version, replaced_by=line.replaced_by)
                for line in record.order.lines]
