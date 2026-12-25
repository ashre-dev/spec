"""SQLite persistence for one vendor agent (PLAN §8).

One connection (``check_same_thread=False``) guarded by a re-entrant lock. Writes that change
stock or commercial state run inside ``tx()``, which opens ``BEGIN IMMEDIATE`` so concurrent
writers (threads here, or another process on the same file) serialize and stock is never
oversold. ``tx()`` nests: an inner ``tx()`` joins the outer transaction.

The store is deliberately thin: it reads and writes rows. Business rules live in
``ashre.vendor.catalog`` and ``ashre.vendor.service``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
  sku TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL,
  tags_json TEXT NOT NULL DEFAULT '[]',
  brand TEXT,
  price TEXT NOT NULL,
  currency TEXT NOT NULL,
  stock INTEGER NOT NULL DEFAULT 0,
  attributes_json TEXT NOT NULL DEFAULT '{}',
  ships_to_json TEXT,
  family TEXT,
  url TEXT,
  status TEXT NOT NULL,
  version INTEGER NOT NULL,
  replaced_by TEXT,
  deprecated_at TEXT,
  sunset_at TEXT,
  discontinued_at TEXT,
  lifecycle_note TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog_events (
  version INTEGER PRIMARY KEY,
  type TEXT NOT NULL,
  sku TEXT NOT NULL,
  product_version INTEGER NOT NULL,
  at TEXT NOT NULL,
  changes_json TEXT NOT NULL,
  replaced_by TEXT
);
CREATE TABLE IF NOT EXISTS access_tokens (
  token_hash TEXT PRIMARY KEY,
  payer_id TEXT NOT NULL,
  payment_reference TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  expires_ts REAL NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS redeemed_payments (
  payment_reference TEXT PRIMARY KEY,
  purpose TEXT NOT NULL,
  used_at TEXT NOT NULL,
  ref_id TEXT
);
CREATE TABLE IF NOT EXISTS quotes (
  quote_id TEXT PRIMARY KEY,
  payer_id TEXT NOT NULL,
  token_hash TEXT,
  body_json TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  expires_ts REAL NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reservations (
  reservation_id TEXT PRIMARY KEY,
  quote_id TEXT NOT NULL,
  payer_id TEXT NOT NULL,
  token_hash TEXT,
  status TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  expires_ts REAL NOT NULL,
  lines_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS reservations_by_quote ON reservations(quote_id);
CREATE INDEX IF NOT EXISTS reservations_by_status ON reservations(status, expires_ts);
CREATE TABLE IF NOT EXISTS reservation_lines (
  reservation_id TEXT NOT NULL,
  sku TEXT NOT NULL,
  quantity INTEGER NOT NULL,
  PRIMARY KEY (reservation_id, sku)
);
CREATE TABLE IF NOT EXISTS orders (
  order_id TEXT PRIMARY KEY,
  payer_id TEXT NOT NULL,
  quote_id TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL,
  body_json TEXT NOT NULL,
  payment_reference TEXT NOT NULL,
  callback_url TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_by_status ON orders(status);
CREATE TABLE IF NOT EXISTS idempotency (
  payer_id TEXT NOT NULL,
  key TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  order_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (payer_id, key)
);
CREATE TABLE IF NOT EXISTS callback_deliveries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  order_id TEXT NOT NULL,
  url TEXT NOT NULL,
  status TEXT NOT NULL,
  at TEXT NOT NULL,
  delivered INTEGER NOT NULL,
  http_status INTEGER,
  error TEXT
);
CREATE INDEX IF NOT EXISTS callbacks_by_order ON callback_deliveries(order_id);
CREATE TABLE IF NOT EXISTS refunds (
  payment_reference TEXT PRIMARY KEY,
  reason TEXT NOT NULL,
  ref_id TEXT,
  status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  error TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT
);
CREATE INDEX IF NOT EXISTS refunds_by_status ON refunds(status);
"""

_MIGRATIONS = (
    ("quotes", "token_hash", "ALTER TABLE quotes ADD COLUMN token_hash TEXT"),
    ("reservations", "token_hash", "ALTER TABLE reservations ADD COLUMN token_hash TEXT"),
    ("refunds", "attempts", "ALTER TABLE refunds ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"),
    ("refunds", "next_attempt_at", "ALTER TABLE refunds ADD COLUMN next_attempt_at TEXT"),
    ("products", "url", "ALTER TABLE products ADD COLUMN url TEXT"),
)
"""Columns added after v0.2 wave 1: ``(table, column, DDL)`` applied to older database files."""

REFUND_DUE = ("pending", "on_settle")
"""Refund rows the vendor still has to act on: ``pending`` (refund now / retry), ``on_settle`` (wait for
the processing payment to settle, then refund). ``refunding`` rows are in flight and become due only
when stale (a crash between claim and refund); ``refunded`` and ``void`` are final."""

_PRODUCT_COLUMNS = (
    "sku", "name", "description", "category", "tags_json", "brand", "price", "currency", "stock",
    "attributes_json", "ships_to_json", "family", "url", "status", "version", "replaced_by", "deprecated_at",
    "sunset_at", "discontinued_at", "lifecycle_note", "created_at", "updated_at",
)
_PRODUCT_INSERT = (
    f"INSERT OR REPLACE INTO products ({', '.join(_PRODUCT_COLUMNS)}) "
    f"VALUES ({', '.join('?' for _ in _PRODUCT_COLUMNS)})"
)


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _product_from_row(r: sqlite3.Row) -> dict[str, Any]:
    return {
        "sku": r["sku"],
        "name": r["name"],
        "description": r["description"],
        "category": r["category"],
        "tags": json.loads(r["tags_json"]),
        "brand": r["brand"],
        "price": r["price"],
        "currency": r["currency"],
        "stock": int(r["stock"]),
        "attributes": json.loads(r["attributes_json"]),
        "ships_to": json.loads(r["ships_to_json"]) if r["ships_to_json"] is not None else None,
        "family": r["family"],
        "url": r["url"],
        "status": r["status"],
        "version": int(r["version"]),
        "replaced_by": r["replaced_by"],
        "deprecated_at": r["deprecated_at"],
        "sunset_at": r["sunset_at"],
        "discontinued_at": r["discontinued_at"],
        "lifecycle_note": r["lifecycle_note"],
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


def _product_params(p: dict[str, Any]) -> tuple[Any, ...]:
    return (
        p["sku"], p["name"], p.get("description") or "", p["category"], _dumps(list(p.get("tags") or [])),
        p.get("brand"), p["price"], p["currency"], int(p.get("stock") or 0), _dumps(dict(p.get("attributes") or {})),
        _dumps(p["ships_to"]) if p.get("ships_to") is not None else None, p.get("family"), p.get("url"), p["status"],
        int(p["version"]), p.get("replaced_by"), p.get("deprecated_at"), p.get("sunset_at"),
        p.get("discontinued_at"), p.get("lifecycle_note"), p["created_at"], p["updated_at"],
    )


class VendorStore:
    """SQLite-backed rows for products, events, tokens, quotes, reservations and orders."""

    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self.lock = threading.RLock()
        self._tx_depth = 0
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            if path != ":memory:" and "mode=memory" not in path:
                self.conn.execute("PRAGMA journal_mode=WAL")
                self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA busy_timeout=5000")
            self.conn.executescript(SCHEMA)
            for table, column, ddl in _MIGRATIONS:
                columns = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
                if column not in columns:
                    self.conn.execute(ddl)

    def close(self) -> None:
        """Close the connection."""
        with self.lock:
            self.conn.close()

    # ----------------------------------------------------------------- plumbing

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """``BEGIN IMMEDIATE`` … ``COMMIT`` (``ROLLBACK`` on error). Nested calls join the outer one."""
        with self.lock:
            if self._tx_depth:
                self._tx_depth += 1
                try:
                    yield self.conn
                finally:
                    self._tx_depth -= 1
                return
            self.conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield self.conn
            except BaseException:
                self._tx_depth = 0
                self.conn.execute("ROLLBACK")
                raise
            else:
                self._tx_depth = 0
                self.conn.execute("COMMIT")

    def _all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def _one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    def _exec(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        with self.lock:
            return self.conn.execute(sql, params).rowcount

    # ----------------------------------------------------------------- meta

    def meta_get(self, key: str, default: str | None = None) -> str | None:
        row = self._one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else default

    def meta_set(self, key: str, value: str) -> None:
        self._exec("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                   (key, value))

    # ----------------------------------------------------------------- products

    def product_get(self, sku: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM products WHERE sku = ?", (sku,))
        return _product_from_row(row) if row else None

    def product_all(self) -> list[dict[str, Any]]:
        return [_product_from_row(r) for r in self._all("SELECT * FROM products ORDER BY sku")]

    def product_count(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM products")
        return int(row["n"]) if row else 0

    def product_put(self, product: dict[str, Any]) -> None:
        """Insert or fully replace a product row."""
        self._exec(_PRODUCT_INSERT, _product_params(product))

    def product_put_many(self, products: list[dict[str, Any]]) -> None:
        with self.lock:
            self.conn.executemany(_PRODUCT_INSERT, [_product_params(p) for p in products])

    def product_set_stock(self, sku: str, stock: int) -> None:
        """Inventory only: never touches version, updated_at or the change feed."""
        self._exec("UPDATE products SET stock = ? WHERE sku = ?", (int(stock), sku))

    # ----------------------------------------------------------------- catalog events

    def event_insert(self, ev: dict[str, Any]) -> None:
        self._exec(
            "INSERT INTO catalog_events (version, type, sku, product_version, at, changes_json, replaced_by) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ev["version"], ev["type"], ev["sku"], ev["product_version"], ev["at"], _dumps(ev["changes"]),
             ev.get("replaced_by")),
        )

    def event_insert_many(self, events: list[dict[str, Any]]) -> None:
        with self.lock:
            self.conn.executemany(
                "INSERT INTO catalog_events (version, type, sku, product_version, at, changes_json, replaced_by) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(e["version"], e["type"], e["sku"], e["product_version"], e["at"], _dumps(e["changes"]),
                  e.get("replaced_by")) for e in events],
            )

    def events_after(self, since_version: int, limit: int) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM catalog_events WHERE version > ? ORDER BY version LIMIT ?",
                         (int(since_version), int(limit)))
        return [
            {"version": r["version"], "type": r["type"], "sku": r["sku"], "product_version": r["product_version"],
             "at": r["at"], "changes": json.loads(r["changes_json"]), "replaced_by": r["replaced_by"]}
            for r in rows
        ]

    def events_prune(self, oldest_kept_version: int) -> None:
        self._exec("DELETE FROM catalog_events WHERE version < ?", (int(oldest_kept_version),))

    def event_count(self) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM catalog_events")
        return int(row["n"]) if row else 0

    def event_oldest_version(self) -> int | None:
        """Version of the oldest retained event, or ``None`` when no events are kept."""
        row = self._one("SELECT MIN(version) AS v FROM catalog_events")
        return int(row["v"]) if row and row["v"] is not None else None

    # ----------------------------------------------------------------- access tokens & payments

    def token_insert(self, token_hash: str, payer_id: str, payment_reference: str, expires_at: str,
                     expires_ts: float, created_at: str) -> None:
        self._exec(
            "INSERT INTO access_tokens (token_hash, payer_id, payment_reference, expires_at, expires_ts, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (token_hash, payer_id, payment_reference, expires_at, expires_ts, created_at),
        )

    def token_get(self, token_hash: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM access_tokens WHERE token_hash = ?", (token_hash,))
        return dict(row) if row else None

    def tokens_active(self, now_ts: float) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM access_tokens WHERE expires_ts > ?", (now_ts,))
        return int(row["n"]) if row else 0

    def redeemed_get(self, payment_reference: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM redeemed_payments WHERE payment_reference = ?", (payment_reference,))
        return dict(row) if row else None

    def redeemed_insert(self, payment_reference: str, purpose: str, used_at: str, ref_id: str | None) -> None:
        self._exec("INSERT INTO redeemed_payments (payment_reference, purpose, used_at, ref_id) VALUES (?, ?, ?, ?)",
                   (payment_reference, purpose, used_at, ref_id))

    def redeemed_claim(self, payment_reference: str, purpose: str, used_at: str, ref_id: str | None) -> bool:
        """Atomically claim a payment reference; ``False`` when it was already used (single-use table)."""
        return self._exec(
            "INSERT OR IGNORE INTO redeemed_payments (payment_reference, purpose, used_at, ref_id) VALUES (?, ?, ?, ?)",
            (payment_reference, purpose, used_at, ref_id)) == 1

    # ----------------------------------------------------------------- refunds (PLAN §4.13.13)

    def refund_insert(self, payment_reference: str, reason: str, ref_id: str | None, status: str, at: str) -> bool:
        """Record a refund obligation once per payment; ``False`` if one already exists."""
        return self._exec(
            "INSERT OR IGNORE INTO refunds (payment_reference, reason, ref_id, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", (payment_reference, reason, ref_id, status, at, at)) == 1

    def refund_update(self, payment_reference: str, status: str, at: str, error: str | None = None) -> None:
        self._exec("UPDATE refunds SET status = ?, updated_at = ?, error = ?, next_attempt_at = NULL "
                   "WHERE payment_reference = ?", (status, at, error, payment_reference))

    def refund_defer(self, payment_reference: str, status: str, at: str, next_attempt_at: str,
                     error: str | None = None) -> int:
        """Keep a refund due, but not before ``next_attempt_at`` (exponential backoff). Returns attempts so far."""
        self._exec("UPDATE refunds SET status = ?, updated_at = ?, error = ?, attempts = attempts + 1, "
                   "next_attempt_at = ? WHERE payment_reference = ?",
                   (status, at, error, next_attempt_at, payment_reference))
        row = self.refund_get(payment_reference)
        return int(row["attempts"]) if row else 0

    def refund_get(self, payment_reference: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM refunds WHERE payment_reference = ?", (payment_reference,))
        return dict(row) if row else None

    def refunds_due(self, limit: int = 100, stale_before: str = "", now: str | None = None) -> list[dict[str, Any]]:
        """Due refunds, plus ``refunding`` rows last touched before ``stale_before`` (ISO timestamp). With
        ``now``, rows whose ``next_attempt_at`` is still in the future are left for later (backoff)."""
        marks = ", ".join("?" for _ in REFUND_DUE)
        backoff, params = ("AND (next_attempt_at IS NULL OR next_attempt_at <= ?)", (now,)) if now else ("", ())
        return [dict(r) for r in self._all(
            f"SELECT * FROM refunds WHERE (status IN ({marks}) OR (status = 'refunding' AND updated_at < ?)) {backoff} "
            "ORDER BY created_at, payment_reference LIMIT ?", (*REFUND_DUE, stale_before, *params, int(limit)))]

    def refunds_due_count(self, stale_before: str = "") -> int:
        marks = ", ".join("?" for _ in REFUND_DUE)
        row = self._one(f"SELECT COUNT(*) AS n FROM refunds WHERE status IN ({marks}) "
                        "OR (status = 'refunding' AND updated_at < ?)", (*REFUND_DUE, stale_before))
        return int(row["n"]) if row else 0

    def refunds_list(self, status: str | None = None) -> list[dict[str, Any]]:
        where, params = ("WHERE status = ?", (status,)) if status else ("", ())
        return [dict(r) for r in self._all(f"SELECT * FROM refunds {where} ORDER BY created_at, payment_reference",
                                           params)]

    def refunds_by_status(self) -> dict[str, int]:
        return {r["status"]: int(r["n"]) for r in self._all("SELECT status, COUNT(*) AS n FROM refunds GROUP BY status")}

    # ----------------------------------------------------------------- quotes

    def quote_insert(self, quote_id: str, payer_id: str, body: dict[str, Any], expires_at: str, expires_ts: float,
                     created_at: str, token_hash: str | None = None) -> None:
        self._exec(
            "INSERT INTO quotes (quote_id, payer_id, token_hash, body_json, expires_at, expires_ts, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (quote_id, payer_id, token_hash, _dumps(body), expires_at, expires_ts, created_at),
        )

    def quote_get(self, quote_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM quotes WHERE quote_id = ?", (quote_id,))
        if row is None:
            return None
        out = dict(row)
        out["body"] = json.loads(out.pop("body_json"))
        return out

    # ----------------------------------------------------------------- reservations

    def reservation_insert(self, res: dict[str, Any], payer_id: str, expires_ts: float, created_at: str,
                           token_hash: str | None = None) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO reservations (reservation_id, quote_id, payer_id, token_hash, status, expires_at, expires_ts, "
                "lines_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (res["reservation_id"], res["quote_id"], payer_id, token_hash, res["status"], res["expires_at"],
                 expires_ts, _dumps(res["lines"]), created_at),
            )
            self.conn.executemany(
                "INSERT INTO reservation_lines (reservation_id, sku, quantity) VALUES (?, ?, ?)",
                [(res["reservation_id"], ln["sku"], int(ln["quantity"])) for ln in res["lines"]],
            )

    @staticmethod
    def _reservation(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out["lines"] = json.loads(out.pop("lines_json"))
        return out

    def reservation_get(self, reservation_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,))
        return self._reservation(row) if row else None

    def reservation_for_quote(self, quote_id: str, statuses: tuple[str, ...]) -> dict[str, Any] | None:
        marks = ", ".join("?" for _ in statuses)
        row = self._one(
            f"SELECT * FROM reservations WHERE quote_id = ? AND status IN ({marks}) ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (quote_id, *statuses),
        )
        return self._reservation(row) if row else None

    def reservation_set_status(self, reservation_id: str, status: str) -> None:
        self._exec("UPDATE reservations SET status = ? WHERE reservation_id = ?", (status, reservation_id))

    def reservations_expire(self, now_ts: float) -> int:
        """Mark held reservations whose expiry passed as ``expired`` (lazy expiry)."""
        return self._exec("UPDATE reservations SET status = 'expired' WHERE status = 'held' AND expires_ts <= ?", (now_ts,))

    def active_holds(self, now_ts: float) -> dict[str, int]:
        """Units held per SKU by reservations that are ``held`` and unexpired at ``now_ts``."""
        rows = self._all(
            "SELECT rl.sku AS sku, SUM(rl.quantity) AS qty FROM reservation_lines rl "
            "JOIN reservations r ON r.reservation_id = rl.reservation_id "
            "WHERE r.status = 'held' AND r.expires_ts > ? GROUP BY rl.sku",
            (now_ts,),
        )
        return {r["sku"]: int(r["qty"]) for r in rows}

    def reservations_held_by(self, payer_id: str, now_ts: float) -> int:
        """Held, unexpired reservations of one payer."""
        row = self._one("SELECT COUNT(*) AS n FROM reservations WHERE payer_id = ? AND status = 'held' AND expires_ts > ?",
                        (payer_id, now_ts))
        return int(row["n"]) if row else 0

    def held_units_by(self, payer_id: str, now_ts: float) -> int:
        """Units held by one payer's held, unexpired reservations (R1-16 cap)."""
        row = self._one(
            "SELECT COALESCE(SUM(rl.quantity), 0) AS n FROM reservation_lines rl "
            "JOIN reservations r ON r.reservation_id = rl.reservation_id "
            "WHERE r.payer_id = ? AND r.status = 'held' AND r.expires_ts > ?", (payer_id, now_ts))
        return int(row["n"]) if row else 0

    def held_units_by_token(self, token_hash: str, now_ts: float) -> dict[str, int]:
        """Units held per SKU by one access token's held, unexpired reservations (R2-09 cap)."""
        rows = self._all(
            "SELECT rl.sku AS sku, SUM(rl.quantity) AS qty FROM reservation_lines rl "
            "JOIN reservations r ON r.reservation_id = rl.reservation_id "
            "WHERE r.token_hash = ? AND r.status = 'held' AND r.expires_ts > ? GROUP BY rl.sku", (token_hash, now_ts))
        return {r["sku"]: int(r["qty"]) for r in rows}

    def held_reservations_for_sku(self, sku: str, now_ts: float) -> list[dict[str, Any]]:
        """Held, unexpired reservations holding ``sku``, newest first, with the held quantity."""
        rows = self._all(
            "SELECT r.reservation_id AS reservation_id, rl.quantity AS quantity FROM reservation_lines rl "
            "JOIN reservations r ON r.reservation_id = rl.reservation_id "
            "WHERE rl.sku = ? AND r.status = 'held' AND r.expires_ts > ? ORDER BY r.created_at DESC, r.rowid DESC",
            (sku, now_ts))
        return [{"reservation_id": r["reservation_id"], "quantity": int(r["quantity"])} for r in rows]

    def reservations_active_count(self, now_ts: float) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM reservations WHERE status = 'held' AND expires_ts > ?", (now_ts,))
        return int(row["n"]) if row else 0

    # ----------------------------------------------------------------- orders

    @staticmethod
    def _order(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out["body"] = json.loads(out.pop("body_json"))
        return out

    def order_insert(self, body: dict[str, Any], callback_url: str | None) -> None:
        self._exec(
            "INSERT INTO orders (order_id, payer_id, quote_id, status, body_json, payment_reference, callback_url, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (body["order_id"], body["payer_id"], body["quote_id"], body["status"], _dumps(body),
             body["payment_reference"], callback_url, body["created_at"], body["updated_at"]),
        )

    def order_update(self, body: dict[str, Any]) -> None:
        self._exec("UPDATE orders SET status = ?, body_json = ?, updated_at = ? WHERE order_id = ?",
                   (body["status"], _dumps(body), body["updated_at"], body["order_id"]))

    def order_get(self, order_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM orders WHERE order_id = ?", (order_id,))
        return self._order(row) if row else None

    def order_for_quote(self, quote_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM orders WHERE quote_id = ?", (quote_id,))
        return self._order(row) if row else None

    def orders_list(self, status: str | None, limit: int, offset: int) -> tuple[int, list[dict[str, Any]]]:
        where, params = ("WHERE status = ?", (status,)) if status else ("", ())
        total_row = self._one(f"SELECT COUNT(*) AS n FROM orders {where}", params)
        rows = self._all(f"SELECT * FROM orders {where} ORDER BY created_at DESC, order_id LIMIT ? OFFSET ?",
                         (*params, int(limit), int(offset)))
        return (int(total_row["n"]) if total_row else 0), [self._order(r) for r in rows]

    def order_totals_by_status(self) -> dict[str, tuple[int, list[str]]]:
        """``{status: (count, [order totals as strings])}``."""
        out: dict[str, tuple[int, list[str]]] = {}
        for r in self._all("SELECT status, body_json FROM orders"):
            count, totals = out.get(r["status"], (0, []))
            totals.append(json.loads(r["body_json"])["total"])
            out[r["status"]] = (count + 1, totals)
        return out

    # ----------------------------------------------------------------- idempotency

    def idem_get(self, payer_id: str, key: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM idempotency WHERE payer_id = ? AND key = ?", (payer_id, key))
        return dict(row) if row else None

    def idem_insert(self, payer_id: str, key: str, request_hash: str, order_id: str, created_at: str) -> None:
        self._exec("INSERT INTO idempotency (payer_id, key, request_hash, order_id, created_at) VALUES (?, ?, ?, ?, ?)",
                   (payer_id, key, request_hash, order_id, created_at))

    # ----------------------------------------------------------------- callbacks

    def callback_insert(self, order_id: str, url: str, status: str, at: str, delivered: bool, http_status: int | None,
                        error: str | None) -> None:
        self._exec(
            "INSERT INTO callback_deliveries (order_id, url, status, at, delivered, http_status, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (order_id, url, status, at, 1 if delivered else 0, http_status, error),
        )

    def callbacks_for(self, order_id: str) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM callback_deliveries WHERE order_id = ? ORDER BY id", (order_id,))
        return [
            {"url": r["url"], "status": r["status"], "at": r["at"], "delivered": bool(r["delivered"]),
             "http_status": r["http_status"], "error": r["error"]}
            for r in rows
        ]
