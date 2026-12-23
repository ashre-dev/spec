"""Test doubles for the buyer agent: a contract-following vendor MCP server and a registry.

``FakeVendor`` implements the ten ASHRE commerce tools on ``ashre.mcp.McpServer`` over an
in-memory catalog: HTTP 402 via the authorizer, ``redeem_access`` verifying payments through an
``InMemoryPaymentLedger`` gateway, search, lifecycle (deprecate / discontinue / reactivate with
``replaced_by``), ``list_products`` cursor paging, ``catalog_changes`` with ``has_more`` and
``resync_required`` (bounded retention), signed quotes and receipts (``test_keypair``), reserve,
checkout and order_status.

``FakeRegistry`` implements the read side of registry v2 (PLAN §4.10): discover, vendor record,
keys (404 unless verified) and healthz.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request

from ashre.mcp import McpServer
from ashre.payments.base import verify_intent
from ashre.payments.fake import InMemoryPaymentLedger
from ashre.protocol import models as m
from ashre.protocol import money
from ashre.protocol.canonical import catalog_digest
from ashre.protocol.clock import Clock, is_past, plus_seconds_iso, utc_iso
from ashre.protocol.errors import AshreError, ErrorCode, PaymentRequiredError
from ashre.protocol.ids import new_id, new_token
from ashre.protocol.tools import TOOLS
from ashre.testing import test_keypair

_WORD = re.compile(r"[a-z0-9]+")


class FakeVendor:
    """An in-memory vendor agent that follows the ASHRE v0.2 MCP contract."""

    def __init__(
        self,
        vendor_id: str,
        *,
        clock: Clock,
        ledger: InMemoryPaymentLedger,
        name: str | None = None,
        account_id: str | None = None,
        access_price: str = "0.05",
        token_ttl: int = 3600,
        retention: int = 5000,
        ships_to: tuple[str, ...] = ("FI", "SE", "NO", "DK", "EE", "DE"),
        shipping: str = "4.90",
    ) -> None:
        self.vendor_id = vendor_id
        self.name = name or vendor_id.replace("-", " ").title()
        self.clock = clock
        self.ledger = ledger
        self.account_id = account_id or f"acct_{vendor_id.replace('-', '_')}"
        self.gateway = ledger.gateway(self.account_id)
        self.access_price = access_price
        self.token_ttl = token_ttl
        self.retention = retention
        self.ships_to = list(ships_to)
        self.shipping = shipping
        self.origin = f"http://{vendor_id}.test"
        self.key = test_keypair(vendor_id)

        self.products: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.version = 0
        self.tokens: dict[str, dict[str, Any]] = {}
        self.redeemed: set[str] = set()
        self.quotes: dict[str, dict[str, Any]] = {}
        self.reservations: dict[str, dict[str, Any]] = {}
        self.orders: dict[str, dict[str, Any]] = {}
        self.idempotency: dict[str, str] = {}
        self.calls: Counter[str] = Counter()
        self.callback_sequences: dict[str, int] = {}
        self.quote_ttl = 900
        self.reject_tokens = False
        """Simulate a broken vendor: every token is refused with 402 even right after redeem."""
        self.app = self._build_app()

    # ----------------------------------------------------------------- identity

    @property
    def mcp_endpoint(self) -> str:
        return f"{self.origin}/mcp"

    def challenge(self) -> dict[str, Any]:
        return m.PaymentChallenge(
            vendor_id=self.vendor_id, price=self.access_price, currency="EUR",
            pay_to=m.PayTo(provider="ashre-pay-sim", account_id=self.account_id),
            methods=["card", "upi", "bank_transfer"], token_ttl_seconds=self.token_ttl,
            description=f"Catalog access to {self.name}",
        ).model_dump(mode="json")

    def stats(self) -> m.CatalogStats:
        statuses = Counter(p["status"] for p in self.products.values())
        return m.CatalogStats(
            version=self.version, product_count=len(self.products), active_count=statuses["active"],
            deprecated_count=statuses["deprecated"], discontinued_count=statuses["discontinued"],
            digest=self.digest(), updated_at=utc_iso(self.clock.now()),
        )

    def manifest(self, **overrides: Any) -> m.VendorManifest:
        data = dict(
            vendor_id=self.vendor_id, name=self.name, description=f"{self.name} test vendor",
            categories=sorted({p["category"] for p in self.products.values()}) or ["general"],
            ships_to=self.ships_to, currency="EUR", mcp_endpoint=self.mcp_endpoint,
            access=m.AccessTerms(price=self.access_price, currency="EUR", token_ttl_seconds=max(60, self.token_ttl)),
            payment=m.PaymentTerms(account_id=self.account_id, methods=["card", "upi", "bank_transfer"]),
            public_key=m.Jwk(**self.key.public_jwk()), policies=m.Policies(feed_retention_events=max(10, self.retention)),
            catalog=self.stats(),
        )
        data.update(overrides)
        return m.VendorManifest(**data)

    def record(self, *, verified: bool = True, **manifest_overrides: Any) -> m.VendorRecord:
        now = utc_iso(self.clock.now())
        return m.VendorRecord(
            vendor_id=self.vendor_id, status=m.VendorStatus.VERIFIED if verified else m.VendorStatus.PENDING,
            verified=verified, manifest=self.manifest(verified=verified, **manifest_overrides), registered_at=now,
            updated_at=now, verified_at=now if verified else None,
            health=m.HealthReport(status="healthy", latency_ms=1.0, checked_at=now), catalog=self.stats(),
        )

    # ----------------------------------------------------------------- catalog management

    def digest(self) -> str:
        return catalog_digest({sku: p["version"] for sku, p in self.products.items()})

    def _emit(self, type_: m.EventType, sku: str, changes: dict[str, list[Any]], replaced_by: str | None = None) -> None:
        self.version += 1
        p = self.products[sku]
        self.events.append(m.CatalogEvent(
            version=self.version, type=type_, sku=sku, product_version=p["version"], at=utc_iso(self.clock.now()),
            changes=changes, replaced_by=replaced_by,
        ).model_dump(mode="json"))
        if len(self.events) > self.retention:
            del self.events[: len(self.events) - self.retention]

    def _refresh(self, p: dict[str, Any]) -> None:
        p["available"] = p["stock"]
        p["in_stock"] = p["stock"] > 0
        p["purchasable"] = p["status"] != "discontinued" and p["stock"] > 0

    def add(self, sku: str, name: str, price: str, *, category: str, tags: tuple[str, ...] | list[str] = (),
            attributes: dict[str, Any] | None = None, stock: int = 10, description: str = "", brand: str | None = None,
            family: str | None = None, ships_to: list[str] | None = None) -> dict[str, Any]:
        now = utc_iso(self.clock.now())
        p = m.Product(
            sku=sku, name=name, description=description or name, category=category, tags=list(tags), brand=brand,
            price=price, currency="EUR", stock=stock, attributes=attributes or {}, ships_to=ships_to or self.ships_to,
            family=family, status=m.ProductStatus.ACTIVE, version=1, created_at=now, updated_at=now,
        ).model_dump(mode="json")
        self._refresh(p)
        self.products[sku] = p
        self._emit(m.EventType.ADDED, sku, {})
        return p

    def _change(self, sku: str, type_: m.EventType, **fields: Any) -> None:
        p = self.products[sku]
        changes = {k: [p.get(k), v] for k, v in fields.items() if p.get(k) != v}
        p.update(fields)
        p["version"] += 1
        p["updated_at"] = utc_iso(self.clock.now())
        self._refresh(p)
        self._emit(type_, sku, changes, p.get("replaced_by"))

    def update_price(self, sku: str, price: str) -> None:
        self._change(sku, m.EventType.PRICE_CHANGED, price=money.normalize(price))

    def update(self, sku: str, **fields: Any) -> None:
        self._change(sku, m.EventType.UPDATED, **fields)

    def deprecate(self, sku: str, replaced_by: str | None = None, sunset_at: str | None = None) -> None:
        now = utc_iso(self.clock.now())
        self._change(sku, m.EventType.DEPRECATED, replaced_by=replaced_by, status="deprecated", deprecated_at=now,
                     sunset_at=sunset_at or plus_seconds_iso(self.clock, 30 * 86400))

    def discontinue(self, sku: str, replaced_by: str | None = None) -> None:
        self._change(sku, m.EventType.DISCONTINUED, replaced_by=replaced_by, status="discontinued",
                     discontinued_at=utc_iso(self.clock.now()))

    def reactivate(self, sku: str) -> None:
        self._change(sku, m.EventType.REACTIVATED, status="active", deprecated_at=None, sunset_at=None, replaced_by=None)

    def set_stock(self, sku: str, stock: int) -> None:
        """Inventory change: no version bump, no feed event (PLAN §4.7)."""
        self.products[sku]["stock"] = stock
        self._refresh(self.products[sku])

    # ----------------------------------------------------------------- MCP app

    def _build_app(self) -> FastAPI:
        vendor = self

        async def authorizer(request: Request, spec) -> dict[str, Any]:
            auth = request.headers.get("authorization", "")
            token = auth[7:] if auth.startswith("Bearer ") else ""
            rec = vendor.tokens.get(token)
            if rec is None or vendor.reject_tokens or is_past(rec["expires_at"], vendor.clock):
                raise PaymentRequiredError(vendor.challenge())
            return rec

        server = McpServer(name=self.vendor_id, version="0.2.0", authorizer=authorizer,
                           experimental={"ashre": {"version": "0.2.0", "vendor_id": self.vendor_id}})

        def counted(name: str):
            def deco(fn):
                async def wrapper(params, ctx):
                    vendor.calls[name] += 1
                    return await fn(params, ctx)
                server.add_tool(TOOLS[name], wrapper)
                return fn
            return deco

        @counted("catalog_info")
        async def catalog_info(params, ctx):
            cats = Counter(p["category"] for p in vendor.products.values() if p["status"] != "discontinued")
            return m.CatalogInfo(
                vendor_id=vendor.vendor_id, name=vendor.name, currency="EUR", ships_to=vendor.ships_to,
                catalog=vendor.stats(), categories=[m.CategoryCount(name=k, count=v) for k, v in sorted(cats.items())],
                access=m.AccessTerms(price=vendor.access_price, currency="EUR", token_ttl_seconds=max(60, vendor.token_ttl)),
                payment=m.PaymentTerms(account_id=vendor.account_id, methods=["card", "upi", "bank_transfer"]),
                policies=m.Policies(feed_retention_events=max(10, vendor.retention)),
            )

        @counted("redeem_access")
        async def redeem_access(params, ctx):
            ref = params.payment_reference
            if ref in vendor.redeemed:
                raise AshreError(ErrorCode.PAYMENT_REUSED, f"payment {ref} was already redeemed")
            intent = await vendor.gateway.retrieve(ref)
            verify_intent(intent, amount=vendor.access_price, currency="EUR", destination=vendor.account_id,
                          purpose="access", vendor_id=vendor.vendor_id)
            vendor.redeemed.add(ref)
            token = new_token()
            expires = plus_seconds_iso(vendor.clock, vendor.token_ttl)
            vendor.tokens[token] = {"payer_id": intent.payer_id, "expires_at": expires, "payment_reference": ref}
            return m.AccessGrant(access_token=token, expires_at=expires, payer_id=intent.payer_id)

        @counted("search_products")
        async def search_products(params: m.SearchParams, ctx):
            words = _WORD.findall((params.query or "").lower())
            hits = []
            for p in vendor.products.values():
                if p["status"] == "discontinued" or (p["status"] == "deprecated" and not params.include_deprecated):
                    continue
                if params.in_stock and p["available"] <= 0:
                    continue
                if params.category and p["category"] != params.category:
                    continue
                price = money.parse_amount(p["price"])
                if params.max_price is not None and price > money.parse_amount(params.max_price):
                    continue
                if params.min_price is not None and price < money.parse_amount(params.min_price):
                    continue
                if params.ships_to and params.ships_to not in p["ships_to"]:
                    continue
                text = set(_WORD.findall(" ".join([p["name"], p["description"], p["category"], *p["tags"]]).lower()))
                score = 1.0
                if words:
                    matched = sum(1 for w in words if w in text or w.rstrip("s") in text)
                    if matched == 0:
                        continue
                    score = round(matched / len(words) * 10, 3)
                hits.append((score, p))
            if params.sort == "price_asc":
                hits.sort(key=lambda t: (money.parse_amount(t[1]["price"]), t[1]["sku"]))
            else:
                hits.sort(key=lambda t: (-t[0], t[1]["sku"]))
            start = (params.page - 1) * params.page_size
            page = hits[start:start + params.page_size]
            return m.SearchResult(
                total=len(hits), page=params.page, page_size=params.page_size, catalog_version=vendor.version,
                results=[m.ProductSummary(
                    sku=p["sku"], name=p["name"], category=p["category"], brand=p["brand"], price=p["price"],
                    currency=p["currency"], status=p["status"], in_stock=p["in_stock"], available=p["available"],
                    replaced_by=p["replaced_by"], summary=p["description"][:120], tags=p["tags"],
                    attributes=p["attributes"], score=score) for score, p in page],
            )

        @counted("get_product")
        async def get_product(params, ctx):
            p = vendor.products.get(params.sku)
            if p is None:
                raise AshreError(ErrorCode.NOT_FOUND, f"no product {params.sku}", {"sku": params.sku})
            return dict(p)

        @counted("list_products")
        async def list_products(params, ctx):
            skus = sorted(s for s, p in vendor.products.items() if params.include_inactive or p["status"] == "active")
            if params.cursor:
                after = params.cursor.removeprefix("after:")
                skus = [s for s in skus if s > after]
            page = skus[: params.limit]
            more = len(skus) > params.limit
            return m.ProductPage(items=[m.Product.model_validate(vendor.products[s]) for s in page],
                                 next_cursor=f"after:{page[-1]}" if more and page else None,
                                 catalog_version=vendor.version)

        @counted("catalog_changes")
        async def catalog_changes(params, ctx):
            """Exact feed rules of PLAN §4.8 (M1.1)."""
            since, current = params.since_version, vendor.version
            if since > current:
                raise AshreError(ErrorCode.INVALID_REQUEST, f"since_version {since} > current_version {current}")
            oldest = vendor.events[0]["version"] if vendor.events else current + 1
            if since < current and since + 1 < oldest:
                return m.ChangeFeed(from_version=since, to_version=since, current_version=current,
                                    oldest_retained_version=oldest, events=[], has_more=False, resync_required=True)
            pending = [e for e in vendor.events if e["version"] > since]
            page = pending[: params.limit]
            return m.ChangeFeed(from_version=since, to_version=page[-1]["version"] if page else since,
                                current_version=current, oldest_retained_version=oldest,
                                events=[m.CatalogEvent.model_validate(e) for e in page],
                                has_more=len(pending) > len(page))

        def alternatives_for(p: dict[str, Any]) -> list[str]:
            return sorted(s for s, o in vendor.products.items()
                          if o["category"] == p["category"] and o["status"] == "active" and s != p["sku"])[:3]

        @counted("create_quote")
        async def create_quote(params: m.CreateQuoteParams, ctx):
            issues: list[m.QuoteLineIssue] = []
            lines: list[m.QuoteLine] = []
            for item in params.items:
                p = vendor.products.get(item.sku)
                if p is None:
                    issues.append(m.QuoteLineIssue(sku=item.sku, reason="not_found", message="unknown SKU"))
                elif p["status"] == "discontinued":
                    issues.append(m.QuoteLineIssue(sku=item.sku, reason="not_purchasable", message="discontinued",
                                                   replaced_by=p["replaced_by"], alternatives=alternatives_for(p)))
                elif params.ships_to not in p["ships_to"]:
                    issues.append(m.QuoteLineIssue(sku=item.sku, reason="ships_to_unsupported", message=params.ships_to))
                elif p["available"] < item.quantity:
                    issues.append(m.QuoteLineIssue(sku=item.sku, reason="insufficient_stock",
                                                   message=f"{p['available']} left", available=p["available"],
                                                   alternatives=alternatives_for(p)))
                else:
                    unit = money.parse_amount(p["price"])
                    lines.append(m.QuoteLine(sku=p["sku"], name=p["name"], quantity=item.quantity, unit_price=p["price"],
                                             line_total=money.format_amount(unit * item.quantity),
                                             product_version=p["version"], status=p["status"],
                                             replaced_by=p["replaced_by"], sunset_at=p["sunset_at"],
                                             notice=f"deprecated; successor {p['replaced_by']}"
                                             if p["status"] == "deprecated" else None))
            if issues:
                raise AshreError(ErrorCode.QUOTE_REJECTED, "some lines cannot be quoted",
                                 m.QuoteRejection(lines=issues).model_dump(mode="json"))
            subtotal = sum((money.parse_amount(line.line_total) for line in lines), money.ZERO)
            total = subtotal + money.parse_amount(vendor.shipping)
            quote = m.Quote(
                quote_id=new_id("qt"), vendor_id=vendor.vendor_id, catalog_version=vendor.version, currency="EUR",
                ships_to=params.ships_to, lines=lines, subtotal=money.format_amount(subtotal), discount="0.00",
                shipping=vendor.shipping, total=money.format_amount(total), created_at=utc_iso(vendor.clock.now()),
                expires_at=plus_seconds_iso(vendor.clock, vendor.quote_ttl),
                pay_to=m.PayTo(provider="ashre-pay-sim", account_id=vendor.account_id), buyer_ref=params.buyer_ref,
            )
            signed = vendor.key.sign(quote.model_dump(mode="json"))
            vendor.quotes[quote.quote_id] = signed
            return signed

        @counted("reserve")
        async def reserve(params, ctx):
            q = vendor.quotes.get(params.quote_id)
            if q is None:
                raise AshreError(ErrorCode.QUOTE_NOT_FOUND, "unknown quote")
            for r in vendor.reservations.values():  # one held reservation per quote (§4.13.7)
                if r["quote_id"] == q["quote_id"] and r["status"] == "held" and not is_past(r["expires_at"], vendor.clock):
                    return r
            if is_past(q["expires_at"], vendor.clock):
                raise AshreError(ErrorCode.QUOTE_EXPIRED, "quote expired")
            for line in q["lines"]:
                if vendor.products[line["sku"]]["status"] == "discontinued":
                    raise AshreError(ErrorCode.NOT_PURCHASABLE, f"{line['sku']} is discontinued")
            rsv = m.Reservation(reservation_id=new_id("rsv"), quote_id=q["quote_id"], status=m.ReservationStatus.HELD,
                                expires_at=plus_seconds_iso(vendor.clock, 600),
                                lines=[m.ReservationLine(sku=line["sku"], quantity=line["quantity"]) for line in q["lines"]])
            vendor.reservations[rsv.reservation_id] = rsv.model_dump(mode="json")
            return rsv

        @counted("checkout")
        async def checkout(params: m.CheckoutParams, ctx):
            if params.idempotency_key in vendor.idempotency:
                return vendor.orders[vendor.idempotency[params.idempotency_key]]
            q = vendor.quotes.get(params.quote_id)
            if q is None:
                raise AshreError(ErrorCode.QUOTE_NOT_FOUND, "unknown quote")
            if params.shipping.country != q["ships_to"]:
                raise AshreError(ErrorCode.SHIPS_TO_UNSUPPORTED, "shipping country must equal the quote's ships_to")
            if params.payment_reference in vendor.redeemed:
                raise AshreError(ErrorCode.PAYMENT_REUSED, "payment already used")
            intent = await vendor.gateway.retrieve(params.payment_reference)
            verify_intent(intent, amount=q["total"], currency=q["currency"], destination=vendor.account_id,
                          purpose="order", vendor_id=vendor.vendor_id, quote_id=q["quote_id"],
                          payer_id=ctx.access["payer_id"], allowed_methods=["card", "upi", "bank_transfer"])
            vendor.redeemed.add(params.payment_reference)
            rsv = vendor.reservations.get(params.reservation_id or "")
            honoured = (rsv is not None and rsv["quote_id"] == q["quote_id"] and rsv["status"] == "held"
                        and not is_past(rsv["expires_at"], vendor.clock))
            if not honoured:  # reservation honour rule (§4.13.3), otherwise refund backstop (§4.13.4)
                problem = None
                if is_past(q["expires_at"], vendor.clock):
                    problem = (ErrorCode.QUOTE_EXPIRED, "quote expired")
                elif any(vendor.products[line["sku"]]["status"] == "discontinued" for line in q["lines"]):
                    problem = (ErrorCode.NOT_PURCHASABLE, "a quoted product was discontinued")
                if problem is not None:
                    await vendor.gateway.refund(params.payment_reference)
                    raise AshreError(problem[0], problem[1], {"refunded": True,
                                                             "payment_reference": params.payment_reference})
            if rsv is not None and honoured:
                rsv["status"] = "consumed"
            now = utc_iso(vendor.clock.now())
            order_id = new_id("ord")
            common = dict(vendor_id=vendor.vendor_id, quote_id=q["quote_id"], payer_id=ctx.access["payer_id"],
                          lines=q["lines"], subtotal=q["subtotal"], discount=q["discount"], shipping=q["shipping"],
                          total=q["total"], currency=q["currency"], payment_reference=params.payment_reference,
                          shipping_address=params.shipping.model_dump(mode="json"))
            receipt = m.Receipt(receipt_id=new_id("rcpt"), order_id=order_id, issued_at=now, **common)
            signed_receipt = vendor.key.sign(receipt.model_dump(mode="json"))
            order = m.Order(order_id=order_id, status=m.OrderStatus.CONFIRMED, created_at=now, updated_at=now,
                            status_history=[m.StatusChange(status=m.OrderStatus.CONFIRMED, at=now)],
                            order_token=new_token("ot"), **common).model_dump(mode="json")
            order["receipt"] = signed_receipt
            vendor.orders[order_id] = order
            vendor.idempotency[params.idempotency_key] = order_id
            return order

        @counted("order_status")
        async def order_status(params, ctx):
            """Free; authorized by the order_token from checkout (§4.13.6)."""
            order = vendor.orders.get(params.order_id)
            if order is None or order.get("order_token") != params.order_token:
                raise AshreError(ErrorCode.NOT_FOUND, "unknown order")
            return order

        app = FastAPI()
        app.include_router(server.router("/mcp"))
        return app

    def signed_callback(self, order_id: str, status: str, *, at: str | None = None,
                        tracking_number: str | None = None, sequence: int | None = None) -> dict[str, Any]:
        """A signed ``order.status_changed`` callback; ``sequence`` auto-increments per order.

        The status set at checkout has sequence 1, so the first callback carries 2 (PLAN §4.13.10)."""
        if sequence is None:
            sequence = self.callback_sequences.get(order_id, 1) + 1
        self.callback_sequences[order_id] = max(sequence, self.callback_sequences.get(order_id, 0))
        cb = m.OrderCallback(event_id=new_id("evt"), sequence=sequence, order_id=order_id, vendor_id=self.vendor_id,
                             status=status, at=at or utc_iso(self.clock.now()), tracking_number=tracking_number)
        return self.key.sign(cb.model_dump(mode="json"))


class FakeRegistry:
    """Registry v2 read API (PLAN §4.10) over a dict of vendor records."""

    def __init__(self) -> None:
        self.records: dict[str, m.VendorRecord] = {}
        self.keys: dict[str, list[dict[str, Any]]] = {}
        self.hits: Counter[str] = Counter()
        self.app = self._build_app()

    def add(self, vendor: FakeVendor, *, verified: bool = True) -> m.VendorRecord:
        record = vendor.record(verified=verified)
        self.records[vendor.vendor_id] = record
        self.keys[vendor.vendor_id] = [vendor.key.public_jwk()]
        return record

    def _build_app(self) -> FastAPI:
        reg = self
        app = FastAPI()

        @app.get("/healthz")
        async def healthz():
            return {"status": "ok"}

        @app.get("/v2/vendors")
        async def discover(q: str | None = None, category: list[str] | None = Query(None), ships_to: str | None = None,
                           currency: str | None = None, verified: bool | None = None, limit: int = 20):
            reg.hits["discover"] += 1
            out = []
            for rec in reg.records.values():
                man = rec.manifest
                if verified is not None and rec.verified != verified:
                    continue
                if category and not set(category) & set(man.categories):
                    continue
                if ships_to and ships_to.upper() not in man.ships_to:
                    continue
                if currency and currency.upper() != man.currency:
                    continue
                text = f"{man.name} {man.description or ''} {' '.join(man.categories)}".lower()
                score = sum(1 for w in (q or "").lower().split() if w in text)
                out.append((rec, score))
            out.sort(key=lambda t: (not t[0].verified, -t[1], t[0].vendor_id))
            vendors = [r.model_copy(update={"score": float(s)}) for r, s in out[:limit]]
            return m.DiscoverResult(count=len(vendors), total=len(out), vendors=vendors).model_dump(mode="json")

        @app.get("/v2/vendors/{vendor_id}")
        async def get_vendor(vendor_id: str):
            reg.hits["vendor"] += 1
            rec = reg.records.get(vendor_id)
            if rec is None:
                raise HTTPException(404, {"code": "not_found", "message": vendor_id})
            return rec.model_dump(mode="json")

        @app.get("/v2/vendors/{vendor_id}/keys")
        async def keys(vendor_id: str):
            reg.hits["keys"] += 1
            rec = reg.records.get(vendor_id)
            if rec is None or not rec.verified:
                raise HTTPException(404, {"code": "not_found", "message": "no verified vendor " + vendor_id})
            return m.KeySet(vendor_id=vendor_id, keys=reg.keys[vendor_id]).model_dump(mode="json")

        return app


def seed_outdoor(vendor: FakeVendor) -> FakeVendor:
    """A small outdoor catalog (Kestrel-like)."""
    vendor.add("KST-JKT-001", "Storm Shell Waterproof Jacket", "189.00", category="jackets",
               tags=["waterproof", "rain", "shell"], attributes={"waterproof": True}, stock=5, family="storm-shell")
    vendor.add("KST-JKT-002", "Fjell Insulated Jacket", "149.00", category="jackets",
               tags=["insulated", "winter"], attributes={"waterproof": False}, stock=3, family="fjell")
    vendor.add("KST-JKT-003", "Summit Pro Waterproof Jacket", "249.00", category="jackets",
               tags=["waterproof", "alpine"], attributes={"waterproof": True}, stock=2, family="summit")
    vendor.add("KST-BT-001", "Trail Hiking Boots", "129.00", category="boots", tags=["hiking", "boots"], stock=8)
    vendor.add("KST-TNT-001", "Lumo 2-Person Tent", "219.00", category="tents", tags=["tent", "camping"],
               attributes={"capacity_persons": 2}, stock=4)
    vendor.add("KST-HL-001", "Beam 300 Headlamp", "34.90", category="headlamps", tags=["headlamp"],
               attributes={"lumens": 300}, stock=20)
    return vendor


def seed_electronics(vendor: FakeVendor) -> FakeVendor:
    """A small electronics catalog (Voltline-like)."""
    vendor.add("VLT-PB-20K", "USB-C Power Bank 20000mAh", "39.90", category="power-banks",
               tags=["usb-c", "power", "bank"], attributes={"capacity_mah": 20000}, stock=50)
    vendor.add("VLT-PB-10K", "USB-C Power Bank 10000mAh", "24.90", category="power-banks",
               tags=["usb-c", "power", "bank"], attributes={"capacity_mah": 10000}, stock=50)
    vendor.add("VLT-RES-10K", "Resistor 10k Ohm 0.25W", "0.05", category="resistors", tags=["resistor"],
               attributes={"resistance_ohm": 10000}, stock=5000)
    return vendor
