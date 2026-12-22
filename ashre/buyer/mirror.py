"""The buyer's local catalog mirror (SQLite): full sync, delta sync, digest, successor lookup.

A mirror holds the **catalog content** of each vendor (every SKU ever published, at its current
version) and never availability: ``stock``, ``available``, ``in_stock`` and ``purchasable`` are
dropped on write, because inventory is live data that quotes check (PLAN §4.7).

* ``full_sync`` pages through ``list_products`` (including inactive products), replaces the
  vendor's rows, records the catalog version of the **first** page and resumes ``catalog_changes``
  from it (PLAN §4.8 "mirror resume point"), so edits made while paging are not lost.
* ``delta_sync`` reads ``catalog_changes`` from the stored version, collects every page while
  ``has_more``, re-fetches each changed SKU **once** with ``get_product``, applies everything in
  one transaction and advances the version. ``resync_required`` (retention overflow) falls back to
  a full sync.
* ``digest`` equals the vendor's catalog digest exactly when the mirror is in sync.
* ``resolve_successor`` follows ``replaced_by`` up to 5 hops to the first purchasable product.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from ..protocol.canonical import catalog_digest
from ..protocol.clock import Clock, SystemClock, is_past, utc_iso
from ..protocol.models import ChangeFeed, Product, ProductPage, ProductStatus
from .vendor_session import VendorToolError

LIVE_FIELDS = ("stock", "available", "in_stock", "purchasable")
"""Inventory fields never stored in a mirror."""

SyncMode = Literal["full", "delta", "resync"]


class MirrorSource(Protocol):
    """What the mirror needs from a vendor (``VendorSession`` satisfies it)."""

    async def list_products(self, *, cursor: str | None = None, limit: int = 200,
                            include_inactive: bool = True) -> ProductPage: ...

    async def catalog_changes(self, since_version: int, *, limit: int = 500) -> ChangeFeed: ...

    async def get_product(self, sku: str) -> Product: ...


class MirrorError(Exception):
    """The vendor's feed or listing violated the contract in a way the mirror cannot recover from."""


@dataclass
class SyncResult:
    """What one sync did."""

    vendor_id: str
    mode: SyncMode
    from_version: int
    to_version: int
    products: int
    pages: int = 0
    events: int = 0
    refetched: list[str] = field(default_factory=list)
    digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"vendor_id": self.vendor_id, "mode": self.mode, "from_version": self.from_version,
                "to_version": self.to_version, "products": self.products, "pages": self.pages,
                "events": self.events, "refetched": len(self.refetched), "digest": self.digest}


@dataclass
class SuccessorResolution:
    """Result of following ``replaced_by`` from ``requested_sku``."""

    requested_sku: str
    product: Product | None
    chain: list[str]
    reason: str

    @property
    def hops(self) -> int:
        return max(0, len(self.chain) - 1)

    @property
    def found(self) -> bool:
        return self.product is not None

    @property
    def replaced(self) -> bool:
        """True when the purchasable product is a successor, not the SKU itself."""
        return self.product is not None and self.product.sku != self.requested_sku


_SCHEMA = """
CREATE TABLE IF NOT EXISTS mirror_products (
    vendor_id TEXT NOT NULL,
    sku TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    replaced_by TEXT,
    category TEXT,
    family TEXT,
    price TEXT,
    body_json TEXT NOT NULL,
    PRIMARY KEY (vendor_id, sku)
);
CREATE TABLE IF NOT EXISTS mirror_meta (
    vendor_id TEXT PRIMARY KEY,
    catalog_version INTEGER NOT NULL,
    digest TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    full_synced_at TEXT,
    full_syncs INTEGER NOT NULL DEFAULT 0,
    delta_syncs INTEGER NOT NULL DEFAULT 0
);
"""


def _strip_live(product: Product) -> dict[str, Any]:
    body = product.model_dump(mode="json")
    for k in LIVE_FIELDS:
        body.pop(k, None)
    return body


class CatalogMirror:
    """SQLite-backed mirror of one or more vendors' catalogs."""

    def __init__(self, db_path: str = ":memory:", *, clock: Clock | None = None) -> None:
        self.clock = clock or SystemClock()
        self._lock = threading.RLock()
        self._db = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ----------------------------------------------------------------- storage

    def _upsert_rows(self, vendor_id: str, products: list[Product]) -> None:
        self._db.executemany(
            "INSERT INTO mirror_products (vendor_id, sku, version, status, replaced_by, category, family, price, body_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(vendor_id, sku) DO UPDATE SET version=excluded.version,"
            " status=excluded.status, replaced_by=excluded.replaced_by, category=excluded.category,"
            " family=excluded.family, price=excluded.price, body_json=excluded.body_json",
            [(vendor_id, p.sku, p.version, p.status.value, p.replaced_by, p.category, p.family, p.price,
              json.dumps(_strip_live(p), sort_keys=True, ensure_ascii=False)) for p in products],
        )

    def _write_meta(self, vendor_id: str, version: int, *, full: bool) -> str:
        d = self._compute_digest(vendor_id)
        now = utc_iso(self.clock.now())
        self._db.execute(
            "INSERT INTO mirror_meta (vendor_id, catalog_version, digest, synced_at, full_synced_at, full_syncs, delta_syncs)"
            " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(vendor_id) DO UPDATE SET catalog_version=excluded.catalog_version,"
            " digest=excluded.digest, synced_at=excluded.synced_at,"
            " full_synced_at=COALESCE(excluded.full_synced_at, mirror_meta.full_synced_at),"
            " full_syncs=mirror_meta.full_syncs + excluded.full_syncs,"
            " delta_syncs=mirror_meta.delta_syncs + excluded.delta_syncs",
            (vendor_id, version, d, now, now if full else None, 1 if full else 0, 0 if full else 1),
        )
        return d

    def _compute_digest(self, vendor_id: str) -> str:
        rows = self._db.execute("SELECT sku, version FROM mirror_products WHERE vendor_id = ?", (vendor_id,)).fetchall()
        return catalog_digest([(r["sku"], r["version"]) for r in rows])

    def version(self, vendor_id: str) -> int | None:
        """The catalog version the mirror is synced to, or None if never synced."""
        with self._lock:
            row = self._db.execute("SELECT catalog_version FROM mirror_meta WHERE vendor_id = ?", (vendor_id,)).fetchone()
        return None if row is None else int(row["catalog_version"])

    # ----------------------------------------------------------------- sync

    async def full_sync(self, session: MirrorSource, vendor_id: str, *, page_limit: int = 200) -> SyncResult:
        """Rebuild the vendor's mirror from ``list_products``, then catch up with the change feed."""
        products: dict[str, Product] = {}
        cursor: str | None = None
        first_version: int | None = None
        pages = 0
        seen_cursors: set[str] = set()
        while True:
            page = await session.list_products(cursor=cursor, limit=page_limit, include_inactive=True)
            pages += 1
            if first_version is None:
                first_version = page.catalog_version
            for p in page.items:
                products[p.sku] = p
            cursor = page.next_cursor
            if not cursor:
                break
            if cursor in seen_cursors:
                raise MirrorError(f"{vendor_id}: list_products repeated cursor {cursor!r}")
            seen_cursors.add(cursor)
        start = first_version or 0
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute("DELETE FROM mirror_products WHERE vendor_id = ?", (vendor_id,))
                self._upsert_rows(vendor_id, list(products.values()))
                self._write_meta(vendor_id, start, full=True)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        # Changes made while we were paging are in the feed after the first page's version.
        catch_up = await self._delta(session, vendor_id, allow_resync=False)
        d = self.digest(vendor_id)
        return SyncResult(vendor_id, "full", start, catch_up.to_version, len(products), pages=pages,
                          events=catch_up.events, refetched=catch_up.refetched, digest=d)

    async def delta_sync(self, session: MirrorSource, vendor_id: str) -> SyncResult:
        """Apply the change feed since the stored version (full sync if never synced)."""
        if self.version(vendor_id) is None:
            return await self.full_sync(session, vendor_id)
        return await self._delta(session, vendor_id, allow_resync=True)

    async def _delta(self, session: MirrorSource, vendor_id: str, *, allow_resync: bool) -> SyncResult:
        start = self.version(vendor_id) or 0
        since = start
        events = 0
        changed: list[str] = []
        while True:
            try:
                feed = await session.catalog_changes(since)
            except VendorToolError as exc:
                # since_version > current_version (PLAN §4.8): the vendor's catalog went backwards
                # (e.g. restored from a backup). Our history is meaningless; rebuild from scratch.
                if exc.code != "invalid_request" or not allow_resync:
                    raise
                feed = ChangeFeed(from_version=since, to_version=since, current_version=0, events=[],
                                  has_more=False, resync_required=True)
            if feed.resync_required:
                if not allow_resync:
                    raise MirrorError(f"{vendor_id}: change feed requires resync right after a full sync")
                result = await self.full_sync(session, vendor_id)
                result.mode = "resync"
                result.from_version = start
                return result
            for ev in feed.events:
                events += 1
                if ev.sku not in changed:
                    changed.append(ev.sku)
            if feed.events:
                to = max(feed.to_version, feed.events[-1].version)
            else:
                to = max(feed.to_version, since)
            if feed.has_more and to <= since:
                raise MirrorError(f"{vendor_id}: change feed has_more but did not advance past {since}")
            since = to
            if not feed.has_more:
                break

        refetched = [await session.get_product(sku) for sku in changed]
        if not allow_resync and not refetched and since == start:
            # Full-sync catch-up with nothing new: leave the full sync's metadata as written.
            return SyncResult(vendor_id, "delta", start, since, self.count(vendor_id), digest=self.digest(vendor_id))
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._upsert_rows(vendor_id, refetched)
                d = self._write_meta(vendor_id, since, full=False)
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return SyncResult(vendor_id, "delta", start, since, self.count(vendor_id), events=events,
                          refetched=[p.sku for p in refetched], digest=d)

    # ----------------------------------------------------------------- reads

    def digest(self, vendor_id: str) -> str:
        """``catalog_digest`` over the mirror's ``(sku, version)`` pairs for this vendor."""
        with self._lock:
            return self._compute_digest(vendor_id)

    def count(self, vendor_id: str) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) AS n FROM mirror_products WHERE vendor_id = ?", (vendor_id,)).fetchone()
        return int(row["n"])

    def get(self, vendor_id: str, sku: str) -> Product | None:
        """The mirrored product (content only: availability fields are defaults, never live)."""
        with self._lock:
            row = self._db.execute("SELECT body_json FROM mirror_products WHERE vendor_id = ? AND sku = ?",
                                   (vendor_id, sku.upper())).fetchone()
        return None if row is None else Product.model_validate(json.loads(row["body_json"]))

    def is_purchasable(self, product: Product) -> bool:
        """Lifecycle purchasability: active, or deprecated before its sunset. Stock is not considered."""
        if product.status == ProductStatus.ACTIVE:
            return True
        if product.status == ProductStatus.DEPRECATED:
            return product.sunset_at is None or not is_past(product.sunset_at, self.clock)
        return False

    def resolve_successor(self, vendor_id: str, sku: str, max_hops: int = 5, *,
                          prefer_active: bool = True) -> SuccessorResolution:
        """Follow ``replaced_by`` from ``sku`` to the first purchasable product (at most ``max_hops``).

        With ``prefer_active`` (the default, what a reorder wants) a deprecated product that names
        a successor is skipped in favour of that successor; it is returned itself only when no
        purchasable successor is found and it is still before its sunset. With
        ``prefer_active=False`` the first lifecycle-purchasable product wins, deprecated or not.
        """
        chain: list[str] = []
        fallback: Product | None = None
        fallback_chain: list[str] = []

        def give_up(reason: str) -> SuccessorResolution:
            if fallback is not None:
                return SuccessorResolution(sku, fallback, fallback_chain,
                                           f"{fallback.sku} is deprecated and {reason}; it is still purchasable")
            return SuccessorResolution(sku, None, chain, reason)

        current: str | None = sku.upper()
        while current is not None:
            if current in chain:
                chain.append(current)
                return give_up("its replacement chain has a cycle")
            product = self.get(vendor_id, current)
            chain.append(current)
            if product is None:
                return give_up("unknown sku" if len(chain) == 1 else f"successor {current} is not in the mirror")
            purchasable = self.is_purchasable(product)
            if purchasable and (product.status == ProductStatus.ACTIVE or not prefer_active or not product.replaced_by):
                reason = "purchasable" if len(chain) == 1 else f"replaced by {product.sku}"
                return SuccessorResolution(sku, product, list(chain), reason)
            if purchasable and fallback is None:
                fallback, fallback_chain = product, list(chain)
            if not product.replaced_by:
                return give_up(f"{product.sku} is {product.status.value} without a successor")
            if len(chain) > max_hops:
                return give_up(f"no purchasable successor within {max_hops} hops")
            current = product.replaced_by.upper()
        return give_up("no successor")  # pragma: no cover

    def alternatives(self, vendor_id: str, sku: str, *, limit: int = 5) -> list[Product]:
        """Purchasable products like ``sku``: same family first, then same category, closest price."""
        base = self.get(vendor_id, sku)
        if base is None:
            return []
        with self._lock:
            rows = self._db.execute(
                "SELECT body_json FROM mirror_products WHERE vendor_id = ? AND sku != ? AND status != 'discontinued'"
                " AND (category = ? OR (family IS NOT NULL AND family = ?))",
                (vendor_id, base.sku, base.category, base.family),
            ).fetchall()
        candidates = [Product.model_validate(json.loads(r["body_json"])) for r in rows]
        candidates = [p for p in candidates if self.is_purchasable(p)]
        base_price = float(base.price)
        candidates.sort(key=lambda p: (0 if base.family and p.family == base.family else 1,
                                       abs(float(p.price) - base_price), p.sku))
        return candidates[:limit]

    def skus(self, vendor_id: str) -> list[str]:
        with self._lock:
            rows = self._db.execute("SELECT sku FROM mirror_products WHERE vendor_id = ? ORDER BY sku", (vendor_id,)).fetchall()
        return [r["sku"] for r in rows]

    def stats(self, vendor_id: str) -> dict[str, Any]:
        """Counts by lifecycle status plus sync metadata."""
        with self._lock:
            counts = {r["status"]: int(r["n"]) for r in self._db.execute(
                "SELECT status, COUNT(*) AS n FROM mirror_products WHERE vendor_id = ? GROUP BY status", (vendor_id,))}
            meta = self._db.execute("SELECT * FROM mirror_meta WHERE vendor_id = ?", (vendor_id,)).fetchone()
        return {
            "vendor_id": vendor_id,
            "product_count": sum(counts.values()),
            "active_count": counts.get("active", 0),
            "deprecated_count": counts.get("deprecated", 0),
            "discontinued_count": counts.get("discontinued", 0),
            "catalog_version": None if meta is None else int(meta["catalog_version"]),
            "digest": self.digest(vendor_id),
            "synced_at": None if meta is None else meta["synced_at"],
            "full_synced_at": None if meta is None else meta["full_synced_at"],
            "full_syncs": 0 if meta is None else int(meta["full_syncs"]),
            "delta_syncs": 0 if meta is None else int(meta["delta_syncs"]),
        }
