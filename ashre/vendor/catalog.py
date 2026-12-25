"""Catalog engine: products, lifecycle, versioning, change feed, search, import and refresh plans.

Catalog **content** (name, description, price, category, tags, brand, attributes, ships_to,
family, and lifecycle state) is versioned: every content change bumps the product ``version``
and the vendor's monotonic ``catalog_version`` and appends exactly one ``CatalogEvent`` whose
``changes`` maps each changed field to ``[old, new]``. **Inventory** (``stock``) is live data and
bumps nothing.

SQLite is the source of truth. An in-memory mirror of the product rows plus a search index is
kept for fast reads; it is refreshed from the store after every committed write, always under
the store lock.
"""

from __future__ import annotations

import base64
import binascii
import json
from bisect import bisect_right, insort
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Iterable

from pydantic import ValidationError

from ..protocol import money
from ..protocol.canonical import catalog_digest
from ..protocol.clock import Clock, parse_iso, utc_iso
from ..protocol.errors import AshreError, ErrorCode
from ..protocol.models import (
    CatalogEvent,
    CatalogStats,
    CategoryCount,
    ChangeFeed,
    EventType,
    ListProductsParams,
    Product,
    ProductInput,
    ProductPage,
    ProductStatus,
    ProductSummary,
    SearchParams,
    SearchResult,
)
from ..seed.models import RefreshPlan
from . import lifecycle
from .config import VendorConfig
from .lifecycle import ACTIVE, DEPRECATED, DISCONTINUED
from .search import SearchIndex
from .store import VendorStore

CONTENT_FIELDS = ("name", "description", "category", "tags", "brand", "price", "currency", "attributes", "ships_to",
                  "family", "url")
LIFECYCLE_FIELDS = ("status", "replaced_by", "deprecated_at", "sunset_at", "discontinued_at", "lifecycle_note")
INDEX_FIELDS = ("name", "description", "category", "tags", "brand", "attributes")
SUMMARY_CHARS = 200


def validation_details(exc: ValidationError) -> list[dict[str, Any]]:
    """JSON-safe summary of a pydantic ``ValidationError``."""
    return [
        {"loc": [str(p) for p in e.get("loc", ())], "msg": e.get("msg", ""), "type": e.get("type", "")}
        for e in exc.errors()
    ]


def content_of(inp: ProductInput) -> dict[str, Any]:
    """The versioned content fields of a ``ProductInput``."""
    return {
        "name": inp.name,
        "description": inp.description,
        "category": inp.category,
        "tags": list(inp.tags),
        "brand": inp.brand,
        "price": inp.price,
        "currency": inp.currency,
        "attributes": dict(inp.attributes),
        "ships_to": list(inp.ships_to) if inp.ships_to is not None else None,
        "family": inp.family,
        "url": inp.url,
    }


def _diff(before: dict[str, Any], after: dict[str, Any], fields: Iterable[str]) -> dict[str, list[Any]]:
    return {f: [before.get(f), after.get(f)] for f in fields if before.get(f) != after.get(f)}


def encode_cursor(sku: str) -> str:
    """Opaque ``list_products`` cursor positioned after ``sku``."""
    raw = json.dumps({"v": 1, "after": sku}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def decode_cursor(cursor: str) -> str:
    """Inverse of ``encode_cursor``; ``invalid_request`` for anything else."""
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        data = json.loads(raw)
        after = data["after"]
        if data.get("v") != 1 or not isinstance(after, str):
            raise ValueError
        return after
    except (binascii.Error, ValueError, KeyError, TypeError, UnicodeDecodeError):
        raise AshreError(ErrorCode.INVALID_REQUEST, "invalid cursor", {"cursor": cursor}) from None


class Catalog:
    """Products and their lifecycle for one vendor."""

    def __init__(self, config: VendorConfig, store: VendorStore, clock: Clock) -> None:
        self.config = config
        self.store = store
        self.clock = clock
        self.lock = store.lock
        self._rows: dict[str, dict[str, Any]] = {}
        self._skus: list[str] = []
        self._index = SearchIndex()
        self._digest: str | None = None
        with self.lock:
            for row in store.product_all():
                self._cache(row)

    # ================================================================= cache

    def _cache(self, row: dict[str, Any]) -> None:
        sku = row["sku"]
        old = self._rows.get(sku)
        self._rows[sku] = row
        if old is None:
            insort(self._skus, sku)
        if old is None or any(old.get(f) != row.get(f) for f in INDEX_FIELDS):
            self._index.upsert(sku, row)
        if old is None or old["version"] != row["version"]:
            self._digest = None

    def refresh(self, skus: Iterable[str]) -> None:
        """Reload ``skus`` from the store into the in-memory mirror (call after commits)."""
        with self.lock:
            for sku in dict.fromkeys(skus):
                row = self.store.product_get(sku)
                if row is not None:
                    self._cache(row)

    # ================================================================= basic reads

    def now(self) -> datetime:
        return self.clock.now()

    def _iso(self, dt: datetime | None = None) -> str:
        return utc_iso(dt or self.clock.now())

    def row(self, sku: str) -> dict[str, Any] | None:
        """Cached product row (or ``None``)."""
        return self._rows.get(sku)

    def rows(self) -> list[dict[str, Any]]:
        """All cached product rows in SKU order."""
        with self.lock:
            return [self._rows[s] for s in self._skus]

    def product_count(self) -> int:
        return len(self._rows)

    def version(self) -> int:
        """Current catalog version (0 before any product exists)."""
        return int(self.store.meta_get("catalog_version", "0") or 0)

    def digest(self) -> str:
        """``catalog_digest`` over ``(sku, version)`` of every product ever published."""
        with self.lock:
            if self._digest is None:
                self._digest = catalog_digest({s: r["version"] for s, r in self._rows.items()})
            return self._digest

    def ships_to(self, row: dict[str, Any]) -> list[str]:
        """Effective destinations: the product's own list, else the vendor's."""
        own = row.get("ships_to")
        return list(own) if own is not None else list(self.config.ships_to)

    def holds(self, now: datetime | None = None) -> dict[str, int]:
        """Units held by active reservations, per SKU."""
        return self.store.active_holds((now or self.clock.now()).timestamp())

    @staticmethod
    def available(row: dict[str, Any], holds: dict[str, int]) -> int:
        """``stock`` minus active holds, never below zero."""
        return max(0, int(row["stock"]) - holds.get(row["sku"], 0))

    def is_purchasable(self, row: dict[str, Any], now: datetime | None = None) -> bool:
        return lifecycle.is_purchasable(row, now or self.clock.now())

    def successor(self, sku: str, now: datetime | None = None) -> str | None:
        """First purchasable product reached via ``replaced_by`` (≤ 5 hops), if any."""
        with self.lock:
            return lifecycle.resolve_successor(sku, self._rows.get, now or self.clock.now())

    def to_product(self, row: dict[str, Any], holds: dict[str, int], now: datetime) -> Product:
        available = self.available(row, holds)
        return Product(
            sku=row["sku"], name=row["name"], description=row["description"], category=row["category"],
            tags=list(row["tags"]), brand=row["brand"], price=row["price"], currency=row["currency"],
            stock=row["stock"], available=available, in_stock=available > 0,
            purchasable=lifecycle.is_purchasable(row, now) and available > 0,  # spec §8.4 [ASHRE-TOOL-013]
            attributes=dict(row["attributes"]),
            ships_to=self.ships_to(row), family=row["family"], url=row.get("url"), status=ProductStatus(row["status"]),
            version=row["version"], replaced_by=row["replaced_by"], deprecated_at=row["deprecated_at"],
            sunset_at=row["sunset_at"], discontinued_at=row["discontinued_at"], lifecycle_note=row["lifecycle_note"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    def _summary(self, row: dict[str, Any], available: int, score: float | None) -> ProductSummary:
        desc = row["description"] or ""
        summary = desc if len(desc) <= SUMMARY_CHARS else desc[: SUMMARY_CHARS - 1].rstrip() + "…"
        return ProductSummary(
            sku=row["sku"], name=row["name"], category=row["category"], brand=row["brand"], price=row["price"],
            currency=row["currency"], status=ProductStatus(row["status"]), in_stock=available > 0,
            available=available, replaced_by=row["replaced_by"], summary=summary, tags=list(row["tags"]),
            attributes=dict(row["attributes"]), score=score, url=row.get("url"),
        )

    def get_product(self, sku: str) -> Product:
        """Any SKU ever published, including tombstones; ``not_found`` otherwise."""
        with self.lock:
            row = self._rows.get(sku)
            if row is None:
                raise AshreError(ErrorCode.NOT_FOUND, f"no product with SKU {sku}", {"sku": sku})
            now = self.clock.now()
            return self.to_product(row, self.holds(now), now)

    def stats(self) -> CatalogStats:
        with self.lock:
            counts = {ACTIVE: 0, DEPRECATED: 0, DISCONTINUED: 0}
            for row in self._rows.values():
                counts[row["status"]] = counts.get(row["status"], 0) + 1
            return CatalogStats(
                version=self.version(), product_count=len(self._rows), active_count=counts[ACTIVE],
                deprecated_count=counts[DEPRECATED], discontinued_count=counts[DISCONTINUED], digest=self.digest(),
                updated_at=self.store.meta_get("catalog_updated_at"),
            )

    def category_counts(self) -> list[CategoryCount]:
        """Categories of non-discontinued products with their counts, by name."""
        with self.lock:
            counts: dict[str, int] = {}
            for row in self._rows.values():
                if row["status"] != DISCONTINUED:
                    counts[row["category"]] = counts.get(row["category"], 0) + 1
            return [CategoryCount(name=k, count=v) for k, v in sorted(counts.items())]

    # ================================================================= search & listing

    def search(self, p: SearchParams) -> SearchResult:
        """Ranked search with filters. Discontinued and past-sunset products never appear."""
        min_price = Decimal(p.min_price) if p.min_price is not None else None
        max_price = Decimal(p.max_price) if p.max_price is not None else None
        if min_price is not None and max_price is not None and min_price > max_price:
            raise AshreError(ErrorCode.INVALID_REQUEST, "min_price must not exceed max_price",
                             {"min_price": p.min_price, "max_price": p.max_price})
        with self.lock:
            now = self.clock.now()
            holds = self.holds(now)
            query = (p.query or "").strip()
            scores = self._index.score(query) if query else None
            if query and scores is None:  # only stop words or punctuation: nothing matches (R1-27)
                return SearchResult(total=0, page=p.page, page_size=p.page_size, catalog_version=self.version(),
                                    results=[])
            hits: list[tuple[dict[str, Any], int, float | None]] = []
            for sku in self._skus:
                row = self._rows[sku]
                status = row["status"]
                if status == DISCONTINUED:
                    continue
                if status == DEPRECATED and (not p.include_deprecated or lifecycle.is_past_sunset(row, now)):
                    continue
                if p.category and row["category"] != p.category:
                    continue
                price = Decimal(row["price"])
                if min_price is not None and price < min_price:
                    continue
                if max_price is not None and price > max_price:
                    continue
                if p.ships_to and p.ships_to not in self.ships_to(row):
                    continue
                available = self.available(row, holds)
                if p.in_stock and available <= 0:
                    continue
                score: float | None = None
                if scores is not None:
                    score = scores.get(sku)
                    if not score:
                        continue
                hits.append((row, available, score))
            self._sort(hits, p.sort)
            start = (p.page - 1) * p.page_size
            page = hits[start:start + p.page_size]
            return SearchResult(
                total=len(hits), page=p.page, page_size=p.page_size, catalog_version=self.version(),
                results=[self._summary(r, a, s) for r, a, s in page],
            )

    @staticmethod
    def _sort(hits: list[tuple[dict[str, Any], int, float | None]], order: str) -> None:
        """Sort in place; every order breaks ties by SKU so paging is stable."""
        if order == "price_asc":
            hits.sort(key=lambda h: (Decimal(h[0]["price"]), h[0]["sku"]))
        elif order == "price_desc":
            hits.sort(key=lambda h: (-Decimal(h[0]["price"]), h[0]["sku"]))
        elif order == "newest":
            hits.sort(key=lambda h: h[0]["sku"])
            hits.sort(key=lambda h: h[0]["created_at"], reverse=True)
        elif order == "name":
            hits.sort(key=lambda h: (h[0]["name"].lower(), h[0]["sku"]))
        else:  # relevance (SKU order when there is no query)
            hits.sort(key=lambda h: (-(h[2] or 0.0), h[0]["sku"]))

    def list_products(self, p: ListProductsParams) -> ProductPage:
        """Cursor-paged listing in SKU order. ``include_inactive=False`` lists only ``active`` products."""
        after = decode_cursor(p.cursor) if p.cursor else None
        with self.lock:
            now = self.clock.now()
            holds = self.holds(now)

            def wanted(row: dict[str, Any]) -> bool:
                return p.include_inactive or row["status"] == ACTIVE

            i = bisect_right(self._skus, after) if after is not None else 0
            items: list[Product] = []
            while i < len(self._skus) and len(items) < p.limit:
                row = self._rows[self._skus[i]]
                i += 1
                if wanted(row):
                    items.append(self.to_product(row, holds, now))
            more = any(wanted(self._rows[s]) for s in self._skus[i:])
            next_cursor = encode_cursor(items[-1].sku) if more and items else None
            return ProductPage(items=items, next_cursor=next_cursor, catalog_version=self.version())

    def oldest_retained_version(self) -> int:
        """Version of the oldest event still kept (``current_version + 1`` when none are kept)."""
        oldest = self.store.event_oldest_version()
        return oldest if oldest is not None else self.version() + 1

    def changes(self, since_version: int, limit: int = 500) -> ChangeFeed:
        """Change feed per PLAN §4.8.

        Events with ``version > since_version`` ascending, at most ``limit``. ``since_version``
        beyond the current version → ``invalid_request``. When ``since_version < current_version``
        and ``since_version + 1 < oldest_retained_version`` the history is gone:
        ``resync_required`` with no events.
        """
        with self.lock:
            current = self.version()
            oldest = self.oldest_retained_version()
            if since_version > current:
                raise AshreError(ErrorCode.INVALID_REQUEST,
                                 f"since_version {since_version} is ahead of the current catalog version {current}",
                                 {"since_version": since_version, "current_version": current})
            if since_version < current and since_version + 1 < oldest:
                return ChangeFeed(from_version=since_version, to_version=since_version, current_version=current,
                                  oldest_retained_version=oldest, events=[], has_more=False, resync_required=True)
            events = self.store.events_after(since_version, limit)
            to_version = events[-1]["version"] if events else since_version
            return ChangeFeed(
                from_version=since_version, to_version=to_version, current_version=current,
                oldest_retained_version=oldest, events=[CatalogEvent.model_validate(e) for e in events],
                has_more=to_version < current,
            )

    def admin_list(self, q: str | None, status: str | None, category: str | None, page: int,
                   page_size: int) -> dict[str, Any]:
        """Back-office listing over every status, always in SKU order (console-ux §12.7).

        ``q`` keeps products whose SKU contains it (case-insensitive) or that match **every**
        query term (name, tags, brand, description, attributes, SKU); a ``q`` without usable terms
        (only stop words) matches only by SKU substring, like the public search (R1-27).
        """
        with self.lock:
            now = self.clock.now()
            holds = self.holds(now)
            needle = q.strip().upper() if q else ""
            matching = (self._index.matches_all(q) or set()) if needle else None
            hits: list[str] = []
            for sku in self._skus:
                row = self._rows[sku]
                if status and row["status"] != status:
                    continue
                if category and row["category"] != category:
                    continue
                if matching is not None and sku not in matching and needle not in sku:
                    continue
                hits.append(sku)
            start = (page - 1) * page_size
            items = [self.to_product(self._rows[s], holds, now).model_dump(mode="json")
                     for s in hits[start:start + page_size]]
            return {"total": len(hits), "page": page, "page_size": page_size, "catalog_version": self.version(),
                    "items": items}

    def alternatives(self, row: dict[str, Any], country: str, quantity: int, exclude: set[str],
                     holds: dict[str, int], limit: int = 3) -> list[str]:
        """Up to ``limit`` active, in-stock SKUs in the same category that ship to ``country``,
        ranked by search relevance against the product's name and tags."""
        with self.lock:
            scores = self._index.score(" ".join([row["name"], *row["tags"]])) or {}
            candidates: list[tuple[float, str]] = []
            for sku in self._skus:
                other = self._rows[sku]
                if sku in exclude or other["category"] != row["category"] or other["status"] != ACTIVE:
                    continue
                if self.available(other, holds) < max(1, quantity) or country not in self.ships_to(other):
                    continue
                candidates.append((-scores.get(sku, 0.0), sku))
            candidates.sort()
            return [sku for _, sku in candidates[:limit]]

    # ================================================================= writes (internal)

    def _check_currency(self, currency: str) -> None:
        if currency != self.config.currency:
            raise AshreError(ErrorCode.INVALID_REQUEST,
                             f"products must be priced in {self.config.currency}, got {currency}",
                             {"currency": currency, "expected": self.config.currency})

    def _require_stored(self, sku: str) -> dict[str, Any]:
        row = self.store.product_get(sku)
        if row is None:
            raise AshreError(ErrorCode.NOT_FOUND, f"no product with SKU {sku}", {"sku": sku})
        return row

    def _new_row(self, inp: ProductInput, now: str) -> tuple[dict[str, Any], dict[str, list[Any]]]:
        content = content_of(inp)
        row = {"sku": inp.sku, **content, "stock": inp.stock, "status": ACTIVE, "version": 1, "replaced_by": None,
               "deprecated_at": None, "sunset_at": None, "discontinued_at": None, "lifecycle_note": None,
               "created_at": now, "updated_at": now}
        changes: dict[str, list[Any]] = {f: [None, v] for f, v in content.items() if v not in (None, "", [], {})}
        changes["status"] = [None, ACTIVE]
        return row, changes

    def _prune(self, current_version: int) -> None:
        oldest = current_version - self.config.policies.feed_retention_events + 1
        if oldest > 1:
            self.store.events_prune(oldest)
            self.store.meta_set("oldest_retained_version", str(oldest))

    def prune(self) -> int:
        """Apply the current ``feed_retention_events`` policy now; returns ``oldest_retained_version``."""
        with self.lock:
            with self.store.tx():
                self._prune(self.version())
            return self.oldest_retained_version()

    def _record(self, before: dict[str, Any] | None, after: dict[str, Any], etype: EventType,
                changes: dict[str, list[Any]]) -> dict[str, Any]:
        """Persist a content change: bump versions, write the row, append one event. Inside ``tx()``."""
        now = self._iso()
        cv = self.version() + 1
        row = dict(after)
        row["version"] = 1 if before is None else int(before["version"]) + 1
        row["updated_at"] = now
        if before is None:
            row["created_at"] = now
        self.store.product_put(row)
        event = {"version": cv, "type": etype.value, "sku": row["sku"], "product_version": row["version"], "at": now,
                 "changes": changes, "replaced_by": row.get("replaced_by")}
        self.store.event_insert(event)
        self.store.meta_set("catalog_version", str(cv))
        self.store.meta_set("catalog_updated_at", now)
        self._prune(cv)
        return event

    def _get_stored(self, sku: str) -> dict[str, Any] | None:
        return self.store.product_get(sku)

    # ================================================================= writes (public)

    def seed(self, products: Iterable[ProductInput]) -> int:
        """Load products into an **empty** store (status active, version 1, one ``product.added`` each)."""
        products = list(products)
        with self.lock:
            with self.store.tx():
                if self.store.product_count():
                    return 0
                now = self._iso()
                cv = self.version()
                rows, events, seen = [], [], set()
                for inp in products:
                    if inp.sku in seen:
                        raise ValueError(f"duplicate SKU in seed catalog: {inp.sku}")
                    seen.add(inp.sku)
                    self._check_currency(inp.currency)
                    row, changes = self._new_row(inp, now)
                    cv += 1
                    rows.append(row)
                    events.append({"version": cv, "type": EventType.ADDED.value, "sku": inp.sku, "product_version": 1,
                                   "at": now, "changes": changes, "replaced_by": None})
                if not rows:
                    return 0
                self.store.product_put_many(rows)
                self.store.event_insert_many(events)
                self.store.meta_set("catalog_version", str(cv))
                self.store.meta_set("catalog_updated_at", now)
                self._prune(cv)
            for row in rows:
                self._cache(row)
            return len(rows)

    def create_product(self, inp: ProductInput) -> Product:
        """Publish a new product. An existing SKU (even discontinued) → ``conflict``: SKUs are never reused."""
        self._check_currency(inp.currency)
        with self.lock:
            with self.store.tx():
                existing = self.store.product_get(inp.sku)
                if existing is not None:
                    raise AshreError(ErrorCode.CONFLICT,
                                     f"SKU {inp.sku} already exists ({existing['status']}); SKUs are never reused",
                                     {"sku": inp.sku, "status": existing["status"]})
                row, changes = self._new_row(inp, self._iso())
                self._record(None, row, EventType.ADDED, changes)
            self.refresh([inp.sku])
            return self.get_product(inp.sku)

    def update_product(self, sku: str, patch: dict[str, Any], *, force: bool = False) -> Product:
        """Edit content fields and/or ``stock``.

        Content changes bump versions and emit one event (``product.price_changed`` when the price
        is among the changes, else ``product.updated``). Stock changes bump nothing. Content edits
        to discontinued tombstones are refused (``conflict``).
        """
        patch = dict(patch)
        stock = patch.pop("stock", None)
        unknown = sorted(set(patch) - set(CONTENT_FIELDS))
        if unknown:
            raise AshreError(ErrorCode.INVALID_REQUEST, f"fields not editable: {', '.join(unknown)}",
                             {"fields": unknown})
        if "currency" in patch:
            self._check_currency(patch["currency"])
        if "price" in patch:
            try:
                patch["price"] = money.normalize(patch["price"])
            except ValueError as exc:
                raise AshreError(ErrorCode.INVALID_REQUEST, str(exc), {"price": str(patch["price"])}) from None
        if stock is not None and (not isinstance(stock, int) or stock < 0):
            raise AshreError(ErrorCode.INVALID_REQUEST, "stock must be a non-negative integer", {"stock": stock})
        with self.lock:
            with self.store.tx():
                before = self._require_stored(sku)
                after = {**before, **patch}
                changes = _diff(before, after, patch.keys())
                if changes:
                    if before["status"] == DISCONTINUED:
                        raise AshreError(ErrorCode.CONFLICT, f"{sku} is discontinued; tombstones are immutable",
                                         {"sku": sku, "status": DISCONTINUED})
                    etype = EventType.PRICE_CHANGED if "price" in changes else EventType.UPDATED
                    self._record(before, after, etype, changes)
                if stock is not None and stock != before["stock"]:
                    self._guard_stock(sku, stock, force)
                    self.store.product_set_stock(sku, stock)
            self.refresh([sku])
            return self.get_product(sku)

    def _guard_stock(self, sku: str, new: int, force: bool) -> list[str]:
        """Refuse stock below the units held by active reservations (``conflict``) unless ``force``, which
        releases the newest holds of ``sku`` until they fit (R1-17). Returns released reservation ids.
        Inside ``tx()``."""
        now_ts = self.clock.now().timestamp()
        held = self.store.active_holds(now_ts).get(sku, 0)
        if new >= held:
            return []
        if not force:
            raise AshreError(ErrorCode.CONFLICT,
                             f"stock {new} for {sku} is below the {held} units held by active reservations; "
                             "pass force=true to release those holds",
                             {"sku": sku, "stock": new, "held": held})
        released: list[str] = []
        for res in self.store.held_reservations_for_sku(sku, now_ts):
            if held <= new:
                break
            self.store.reservation_set_status(res["reservation_id"], "released")
            released.append(res["reservation_id"])
            held -= res["quantity"]
        return released

    def set_stock(self, sku: str, *, set_to: int | None = None, delta: int | None = None,
                  force: bool = False) -> Product:
        """Inventory change (absolute ``set_to`` or relative ``delta``). Never versioned. Going below the
        units held by active reservations needs ``force`` (which releases the newest holds)."""
        if (set_to is None) == (delta is None):
            raise AshreError(ErrorCode.INVALID_REQUEST, "give exactly one of 'stock', 'set' or 'delta'")
        with self.lock:
            with self.store.tx():
                before = self._require_stored(sku)
                new = set_to if set_to is not None else int(before["stock"]) + int(delta or 0)
                if new < 0:
                    raise AshreError(ErrorCode.INVALID_REQUEST, f"stock for {sku} cannot go below zero",
                                     {"sku": sku, "stock": before["stock"], "requested": new})
                self._guard_stock(sku, new, force)
                self.store.product_set_stock(sku, new)
            self.refresh([sku])
            return self.get_product(sku)

    def deprecate(self, sku: str, replaced_by: str | None = None, sunset_at: str | None = None,
                  reason: str | None = None) -> Product:
        """Mark ``sku`` deprecated (still purchasable until ``sunset_at``).

        ``sunset_at`` defaults to now + ``deprecation_notice_days`` (an already deprecated product
        keeps its sunset). Calling it again on a deprecated product updates successor/sunset/note.
        """
        with self.lock:
            with self.store.tx():
                before = self._require_stored(sku)
                if before["status"] == DISCONTINUED:
                    raise AshreError(ErrorCode.CONFLICT, f"{sku} is discontinued; discontinued is terminal",
                                     {"sku": sku, "status": DISCONTINUED})
                if replaced_by is not None:
                    lifecycle.validate_replaced_by(sku, replaced_by, self._get_stored)
                now = self.clock.now()
                if sunset_at is not None:
                    try:
                        sunset = utc_iso(parse_iso(sunset_at))
                    except (ValueError, TypeError):
                        raise AshreError(ErrorCode.INVALID_REQUEST, "sunset_at must be an ISO-8601 timestamp",
                                         {"sunset_at": sunset_at}) from None
                elif before["status"] == DEPRECATED and before["sunset_at"]:
                    sunset = before["sunset_at"]
                else:
                    sunset = utc_iso(now + timedelta(days=self.config.policies.deprecation_notice_days))
                after = {
                    **before,
                    "status": DEPRECATED,
                    "replaced_by": replaced_by if replaced_by is not None else before["replaced_by"],
                    "sunset_at": sunset,
                    "deprecated_at": before["deprecated_at"] or utc_iso(now),
                    "lifecycle_note": reason if reason is not None else before["lifecycle_note"],
                }
                changes = _diff(before, after, LIFECYCLE_FIELDS)
                if changes:
                    self._record(before, after, EventType.DEPRECATED, changes)
            self.refresh([sku])
            return self.get_product(sku)

    def discontinue(self, sku: str, replaced_by: str | None = None, reason: str | None = None) -> Product:
        """Turn ``sku`` into a terminal, non-purchasable tombstone (still resolvable by ``get_product``)."""
        with self.lock:
            with self.store.tx():
                before = self._require_stored(sku)
                if before["status"] == DISCONTINUED:
                    raise AshreError(ErrorCode.CONFLICT, f"{sku} is already discontinued",
                                     {"sku": sku, "status": DISCONTINUED})
                if replaced_by is not None:
                    lifecycle.validate_replaced_by(sku, replaced_by, self._get_stored)
                after = {
                    **before,
                    "status": DISCONTINUED,
                    "replaced_by": replaced_by if replaced_by is not None else before["replaced_by"],
                    "discontinued_at": self._iso(),
                    "lifecycle_note": reason if reason is not None else before["lifecycle_note"],
                }
                self._record(before, after, EventType.DISCONTINUED, _diff(before, after, LIFECYCLE_FIELDS))
            self.refresh([sku])
            return self.get_product(sku)

    def reactivate(self, sku: str, reason: str | None = None) -> Product:
        """Deprecated → active (clears successor and sunset). Anything else → ``conflict``."""
        with self.lock:
            with self.store.tx():
                before = self._require_stored(sku)
                if before["status"] != DEPRECATED:
                    raise AshreError(ErrorCode.CONFLICT, f"only deprecated products can be reactivated ({sku} is "
                                     f"{before['status']})", {"sku": sku, "status": before["status"]})
                after = {**before, "status": ACTIVE, "replaced_by": None, "deprecated_at": None, "sunset_at": None,
                         "lifecycle_note": reason}
                self._record(before, after, EventType.REACTIVATED, _diff(before, after, LIFECYCLE_FIELDS))
            self.refresh([sku])
            return self.get_product(sku)

    def upsert(self, inp: ProductInput, *, set_stock: bool = True) -> tuple[str, bool]:
        """Create or update from a full ``ProductInput``. Returns (``created``|``updated``|``unchanged``,
        stock_changed). ``set_stock`` applies ``inp.stock`` to an existing product."""
        self._check_currency(inp.currency)
        with self.lock:
            with self.store.tx():
                before = self.store.product_get(inp.sku)
                stock_changed = False
                if before is None:
                    row, changes = self._new_row(inp, self._iso())
                    self._record(None, row, EventType.ADDED, changes)
                    outcome = "created"
                else:
                    content = content_of(inp)
                    after = {**before, **content}
                    changes = _diff(before, after, CONTENT_FIELDS)
                    outcome = "unchanged"
                    if changes:
                        if before["status"] == DISCONTINUED:
                            raise AshreError(ErrorCode.CONFLICT, f"{inp.sku} is discontinued; tombstones are immutable",
                                             {"sku": inp.sku, "status": DISCONTINUED})
                        etype = EventType.PRICE_CHANGED if "price" in changes else EventType.UPDATED
                        self._record(before, after, etype, changes)
                        outcome = "updated"
                    if set_stock and inp.stock != before["stock"]:
                        self._guard_stock(inp.sku, inp.stock, False)
                        self.store.product_set_stock(inp.sku, inp.stock)
                        stock_changed = True
            self.refresh([inp.sku])
            return outcome, stock_changed

    def import_products(self, items: Iterable[Any]) -> dict[str, Any]:
        """Upsert a batch of ``ProductInput``-shaped items; bad items are reported, not fatal.

        Stock is applied to existing products only when the item sets ``stock`` explicitly.
        """
        result: dict[str, Any] = {"created": 0, "updated": 0, "unchanged": 0, "stock_updated": 0, "errors": [],
                                  "skus": {"created": [], "updated": [], "unchanged": []}}
        for index, raw in enumerate(items):
            sku = raw.get("sku") if isinstance(raw, dict) else getattr(raw, "sku", None)
            try:
                inp = raw if isinstance(raw, ProductInput) else ProductInput.model_validate(raw)
            except ValidationError as exc:
                result["errors"].append({"index": index, "sku": sku, "code": ErrorCode.INVALID_REQUEST.value,
                                         "message": "invalid product", "details": {"errors": validation_details(exc)}})
                continue
            try:
                outcome, stock_changed = self.upsert(inp, set_stock="stock" in inp.model_fields_set)
            except AshreError as exc:
                result["errors"].append({"index": index, "sku": inp.sku, "code": str(exc.code),
                                         "message": exc.message, "details": exc.details})
                continue
            result[outcome] += 1
            result["skus"][outcome].append(inp.sku)
            result["stock_updated"] += int(stock_changed)
        result["catalog_version"] = self.version()
        return result

    def apply_plan(self, plan: RefreshPlan) -> dict[str, Any]:
        """Apply a ``RefreshPlan``: additions → price changes → deprecations → discontinuations.

        Each operation stands alone; failures are collected in ``errors``. Re-applying the same plan
        is a no-op (everything reports ``unchanged``).
        """
        if plan.vendor_id != self.config.vendor_id:
            raise AshreError(ErrorCode.INVALID_REQUEST, f"plan is for {plan.vendor_id}, not {self.config.vendor_id}",
                             {"vendor_id": plan.vendor_id})
        out: dict[str, Any] = {"name": plan.name, "vendor_id": plan.vendor_id, "catalog_version_before": self.version(),
                               "added": [], "updated": [], "price_changed": [], "deprecated": [], "discontinued": [],
                               "unchanged": [], "errors": []}

        def fail(step: str, sku: str, exc: AshreError) -> None:
            out["errors"].append({"step": step, "sku": sku, "code": str(exc.code), "message": exc.message})

        for inp in plan.additions:
            try:
                outcome, _ = self.upsert(inp, set_stock=False)
            except AshreError as exc:
                fail("additions", inp.sku, exc)
                continue
            out[{"created": "added", "updated": "updated", "unchanged": "unchanged"}[outcome]].append(inp.sku)
        for change in plan.price_changes:
            try:
                before = self._require_stored(change.sku)
                if before["price"] == change.price:
                    out["unchanged"].append(change.sku)
                    continue
                self.update_product(change.sku, {"price": change.price})
                out["price_changed"].append(change.sku)
            except AshreError as exc:
                fail("price_changes", change.sku, exc)
        for op in plan.deprecations:
            try:
                before = self._require_stored(op.sku)
                same_sunset = op.sunset_at is None or before["sunset_at"] == utc_iso(parse_iso(op.sunset_at))
                if before["status"] == DEPRECATED and before["replaced_by"] == op.replaced_by and same_sunset:
                    out["unchanged"].append(op.sku)
                    continue
                self.deprecate(op.sku, replaced_by=op.replaced_by, sunset_at=op.sunset_at, reason=op.reason or None)
                out["deprecated"].append(op.sku)
            except AshreError as exc:
                fail("deprecations", op.sku, exc)
        for op in plan.discontinuations:
            try:
                before = self._require_stored(op.sku)
                if before["status"] == DISCONTINUED:
                    out["unchanged"].append(op.sku)
                    continue
                self.discontinue(op.sku, replaced_by=op.replaced_by, reason=op.reason or None)
                out["discontinued"].append(op.sku)
            except AshreError as exc:
                fail("discontinuations", op.sku, exc)
        out["catalog_version"] = self.version()
        out["counts"] = {k: len(out[k]) for k in ("added", "updated", "price_changed", "deprecated", "discontinued",
                                                  "unchanged", "errors")}
        return out

    def run_sunset(self) -> dict[str, Any]:
        """Convert deprecated products past ``sunset_at`` into discontinued tombstones (one event each)."""
        converted: list[str] = []
        with self.lock:
            now = self.clock.now()
            due = [s for s in self._skus if lifecycle.is_past_sunset(self._rows[s], now)]
            for sku in due:
                with self.store.tx():
                    before = self._require_stored(sku)
                    if not lifecycle.is_past_sunset(before, now):
                        continue
                    after = {**before, "status": DISCONTINUED, "discontinued_at": before["sunset_at"],
                             "lifecycle_note": before["lifecycle_note"] or "Sunset date passed"}
                    self._record(before, after, EventType.DISCONTINUED, _diff(before, after, LIFECYCLE_FIELDS))
                converted.append(sku)
            self.refresh(converted)
        return {"discontinued": converted, "catalog_version": self.version()}
