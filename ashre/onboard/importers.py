"""Read a webshop's public catalog and map it to ASHRE products (onboarding, listing level 1).

Three sources, tried in this order by ``import_shop``:

* **Shopify** — the storefront's public ``/products.json`` (paged with ``limit`` and ``page``); the currency
  from ``/cart.js``, else from the caller.
* **WooCommerce** — the public Store API ``/wp-json/wc/store/v1/products`` (``per_page``, ``page``); prices
  in minor units with ``currency_code``.
* **Google Merchant Center feed** — RSS 2.0 XML with the ``g:`` namespace, or a comma/tab-separated file
  with the same column names; given explicitly as ``feed_url``.

Product codes are minted from the platform's own ids (``SHP-<variant id>``, ``WOO-<id>``, ``GMC-<id>``),
so a code is never reused (ASHRE-CONV-006) even if the shop reuses its own SKUs. Availability without a
count maps to stock 1 (in stock) or 0. Items that cannot be mapped are reported in ``skipped``, never fatal.

These mappings follow the platforms' documented public payloads; they are tested against fixtures in
those formats (and the demo shop), not against live third-party stores.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import re
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse

import httpx
from pydantic import ValidationError

from ..protocol import money
from ..protocol.models import ProductInput

UrlCheck = Callable[[str], Awaitable[None]]
MAX_PRODUCTS = 5000
MAX_PAGES = 100
GOOGLE_NS = "http://base.google.com/ns/1.0"


class ImportFailed(Exception):
    """The shop's catalog could not be read at all (no supported source, or no usable products)."""


@dataclass
class ImportedShop:
    """A shop's catalog, mapped to ASHRE."""

    platform: str
    """``shopify``, ``woocommerce`` or ``feed``."""
    homepage: str
    name: str
    currency: str
    products: list[ProductInput]
    skipped: list[dict[str, str]] = field(default_factory=list)
    """``{"id", "reason"}`` for each item that could not be mapped."""

    @property
    def categories(self) -> list[str]:
        return sorted({p.category for p in self.products})

    def preview(self, sample: int = 5) -> dict[str, Any]:
        """What the merchant checks before going live."""
        counts = Counter(p.category for p in self.products)
        return {
            "platform": self.platform, "name": self.name, "homepage": self.homepage, "currency": self.currency,
            "product_count": len(self.products), "in_stock": sum(1 for p in self.products if p.stock > 0),
            "categories": [{"name": c, "count": n} for c, n in sorted(counts.items())],
            "sample": [{"sku": p.sku, "name": p.name, "price": p.price, "category": p.category, "url": p.url}
                       for p in self.products[:sample]],
            "skipped": self.skipped[:50], "skipped_count": len(self.skipped),
        }


# --------------------------------------------------------------------------- helpers

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_NON_SLUG = re.compile(r"[^a-z0-9]+")
_NON_SKU = re.compile(r"[^A-Z0-9-]+")


def strip_html(text: str | None, limit: int = 4000) -> str:
    plain = html.unescape(_TAG_RE.sub(" ", text or ""))
    plain = _WS_RE.sub(" ", plain).strip()
    return plain if len(plain) <= limit else plain[: limit - 1].rstrip() + "…"


def slugify(text: str | None, default: str = "general") -> str:
    slug = _NON_SLUG.sub("-", (text or "").lower()).strip("-")[:64].strip("-")
    return slug or default


def mint_sku(prefix: str, raw_id: Any) -> str:
    """A stable ASHRE product code from a platform id: ``PREFIX-<ID>``, hashed when it would not fit."""
    body = _NON_SKU.sub("-", str(raw_id).upper()).strip("-")
    sku = f"{prefix}-{body}"
    if not body or len(sku) > 48 or body != str(raw_id).upper():
        digest = hashlib.sha256(str(raw_id).encode()).hexdigest()[:10].upper()
        keep = body[: 48 - len(prefix) - 12].strip("-")
        sku = f"{prefix}-{keep}-{digest}" if keep else f"{prefix}-{digest}"
    return sku


def to_money(value: Any) -> str:
    try:
        return money.format_amount(Decimal(str(value).strip().replace(",", ".")))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"price {value!r} is not a number") from exc


def clean_tags(tags: Any) -> list[str]:
    if isinstance(tags, str):
        tags = tags.split(",")
    out: list[str] = []
    for t in tags or []:
        name = t.get("name") if isinstance(t, dict) else t
        name = str(name or "").strip().lower()[:40]
        if name and name not in out:
            out.append(name)
    return out[:30]


def _site_name(page: str, fallback: str) -> str:
    for pattern in (r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)',
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:site_name',
                    r"<title[^>]*>([^<]+)</title>"):
        m = re.search(pattern, page, re.I)
        if m:
            return html.unescape(m.group(1)).strip()[:120] or fallback
    return fallback


def _origin(url: str) -> str:
    u = urlparse(url)
    return f"{u.scheme}://{u.netloc}"


async def _get(http: httpx.AsyncClient, url: str, url_check: UrlCheck | None, **kw: Any) -> httpx.Response:
    if url_check is not None:
        await url_check(url)
    return await http.get(url, follow_redirects=False, timeout=20.0, **kw)


def _validated(fields: dict[str, Any], raw_id: str, skipped: list[dict[str, str]]) -> ProductInput | None:
    try:
        return ProductInput(**fields)
    except ValidationError as exc:
        first = exc.errors()[0]
        skipped.append({"id": raw_id, "reason": f"{'.'.join(str(p) for p in first['loc'])}: {first['msg']}"})
        return None


# --------------------------------------------------------------------------- Shopify


def map_shopify(products: list[dict[str, Any]], shop: str, currency: str) -> tuple[list[ProductInput], list[dict[str, str]]]:
    """Shopify ``/products.json`` items → one ``ProductInput`` per variant."""
    out: list[ProductInput] = []
    skipped: list[dict[str, str]] = []
    for p in products:
        handle = str(p.get("handle") or p.get("id"))
        variants = p.get("variants") or []
        options = [o.get("name") for o in (p.get("options") or []) if isinstance(o, dict)]
        for v in variants:
            raw_id = str(v.get("id", ""))
            title = str(p.get("title") or "").strip()
            vt = str(v.get("title") or "").strip()
            name = title if not vt or vt.lower() == "default title" else f"{title} — {vt}"
            attributes: dict[str, Any] = {}
            for i, opt in enumerate(options[:3], start=1):
                val = v.get(f"option{i}")
                if opt and val and str(opt).lower() != "title":
                    attributes[slugify(opt, "option").replace("-", "_")] = str(val)[:100]
            try:
                price = to_money(v.get("price"))
            except ValueError as exc:
                skipped.append({"id": raw_id, "reason": str(exc)})
                continue
            fields = dict(
                sku=mint_sku("SHP", raw_id), name=name[:200], description=strip_html(p.get("body_html")),
                category=slugify(p.get("product_type")), tags=clean_tags(p.get("tags")),
                brand=(str(p.get("vendor"))[:80] or None) if p.get("vendor") else None, price=price,
                currency=currency, stock=1 if v.get("available", True) else 0, attributes=attributes,
                family=handle[:80] if len(variants) > 1 else None,
                url=f"{shop}/products/{handle}" + (f"?variant={raw_id}" if len(variants) > 1 else ""),
            )
            item = _validated(fields, raw_id, skipped)
            if item:
                out.append(item)
    return out, skipped


async def read_shopify(http: httpx.AsyncClient, shop: str, *, url_check: UrlCheck | None = None,
                       currency: str | None = None, max_products: int = MAX_PRODUCTS) -> ImportedShop | None:
    first = await _get(http, f"{shop}/products.json?limit=250&page=1", url_check)
    if first.status_code != 200:
        return None
    try:
        data = first.json()
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("products"), list):
        return None
    items: list[dict[str, Any]] = list(data["products"])
    page = 1
    while data.get("products") and len(items) < max_products and page < MAX_PAGES:
        page += 1
        resp = await _get(http, f"{shop}/products.json?limit=250&page={page}", url_check)
        data = resp.json() if resp.status_code == 200 else {}
        items.extend(data.get("products") or [])
    if currency is None:
        cart = await _get(http, f"{shop}/cart.js", url_check)
        if cart.status_code == 200:
            try:
                currency = cart.json().get("currency")
            except ValueError:
                currency = None
    if not currency:
        raise ImportFailed("Shopify does not publish the shop currency in /products.json; pass the currency")
    home = await _get(http, f"{shop}/", url_check)
    name = _site_name(home.text if home.status_code == 200 else "", urlparse(shop).hostname or shop)
    products, skipped = map_shopify(items[:max_products], shop, currency.upper())
    return ImportedShop("shopify", shop, name, currency.upper(), products, skipped)


# --------------------------------------------------------------------------- WooCommerce


def map_woocommerce(items: list[dict[str, Any]]) -> tuple[list[ProductInput], list[dict[str, str]], str | None]:
    """WooCommerce Store API products → ``ProductInput`` (prices are in minor units)."""
    out: list[ProductInput] = []
    skipped: list[dict[str, str]] = []
    currency = None
    for p in items:
        raw_id = str(p.get("id", ""))
        prices = p.get("prices") or {}
        cur = str(prices.get("currency_code") or "").upper()
        currency = currency or cur
        if cur != currency:
            skipped.append({"id": raw_id, "reason": f"priced in {cur}, the shop lists in {currency}"})
            continue
        try:
            unit = int(prices.get("currency_minor_unit", 2))
            price = money.format_amount(Decimal(str(prices.get("price"))) / (Decimal(10) ** unit))
        except (InvalidOperation, ValueError, TypeError):
            skipped.append({"id": raw_id, "reason": f"price {prices.get('price')!r} is not a number"})
            continue
        cats = p.get("categories") or []
        fields = dict(
            sku=mint_sku("WOO", raw_id), name=strip_html(p.get("name"), 200),
            description=strip_html(p.get("short_description") or p.get("description")),
            category=slugify(cats[0].get("slug") or cats[0].get("name")) if cats else "general",
            tags=clean_tags(p.get("tags")), price=price, currency=currency or "EUR",
            stock=1 if p.get("is_in_stock", True) else 0, url=p.get("permalink"),
        )
        item = _validated(fields, raw_id, skipped)
        if item:
            out.append(item)
    return out, skipped, currency


async def read_woocommerce(http: httpx.AsyncClient, shop: str, *, url_check: UrlCheck | None = None,
                           max_products: int = MAX_PRODUCTS) -> ImportedShop | None:
    base = f"{shop}/wp-json/wc/store/v1/products?per_page=100"
    first = await _get(http, f"{base}&page=1", url_check)
    if first.status_code != 200:
        return None
    try:
        page_items = first.json()
    except ValueError:
        return None
    if not isinstance(page_items, list):
        return None
    items: list[dict[str, Any]] = list(page_items)
    page = 1
    while len(page_items) == 100 and len(items) < max_products and page < MAX_PAGES:
        page += 1
        resp = await _get(http, f"{base}&page={page}", url_check)
        page_items = resp.json() if resp.status_code == 200 else []
        items.extend(page_items)
    products, skipped, currency = map_woocommerce(items[:max_products])
    if not currency:
        raise ImportFailed("the WooCommerce Store API returned no priced products")
    home = await _get(http, f"{shop}/", url_check)
    name = _site_name(home.text if home.status_code == 200 else "", urlparse(shop).hostname or shop)
    return ImportedShop("woocommerce", shop, name, currency, products, skipped)


# --------------------------------------------------------------------------- Google Merchant Center feed


def _feed_rows(text: str) -> list[dict[str, str]]:
    """Feed items as ``{column: value}``: RSS 2.0 XML (``g:`` namespace) or CSV/TSV with a header row."""
    stripped = text.lstrip()
    if stripped.startswith("<"):
        root = ET.fromstring(stripped)
        rows = []
        for item in root.iter("item"):
            row: dict[str, str] = {}
            for child in item:
                tag = child.tag.split("}", 1)[-1] if child.tag.startswith("{") else child.tag
                row.setdefault(tag, (child.text or "").strip())
            rows.append(row)
        return rows
    dialect = "excel-tab" if "\t" in stripped.splitlines()[0] else "excel"
    return [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
            for r in csv.DictReader(io.StringIO(stripped), dialect=dialect)]


def map_feed(rows: list[dict[str, str]]) -> tuple[list[ProductInput], list[dict[str, str]], str | None]:
    out: list[ProductInput] = []
    skipped: list[dict[str, str]] = []
    currency = None
    seen: set[str] = set()
    for r in rows:
        raw_id = r.get("id") or r.get("g:id") or ""
        if not raw_id:
            skipped.append({"id": "?", "reason": "item has no id"})
            continue
        parts = (r.get("price") or "").split()
        if len(parts) != 2:
            skipped.append({"id": raw_id, "reason": f"price {r.get('price')!r} is not '<amount> <currency>'"})
            continue
        amount, cur = parts[0], parts[1].upper()
        currency = currency or cur
        if cur != currency:
            skipped.append({"id": raw_id, "reason": f"priced in {cur}, the feed lists in {currency}"})
            continue
        try:
            price = to_money(amount)
        except ValueError as exc:
            skipped.append({"id": raw_id, "reason": str(exc)})
            continue
        sku = mint_sku("GMC", raw_id)
        if sku in seen:
            skipped.append({"id": raw_id, "reason": "duplicate id"})
            continue
        seen.add(sku)
        ptype = r.get("product_type") or r.get("google_product_category") or ""
        availability = (r.get("availability") or "in stock").lower().replace("_", " ")
        fields = dict(
            sku=sku, name=strip_html(r.get("title"), 200), description=strip_html(r.get("description")),
            category=slugify(ptype.split(">")[-1]), brand=(r.get("brand") or None) and r["brand"][:80],
            price=price, currency=cur, stock=1 if availability in ("in stock", "preorder", "backorder") else 0,
            url=r.get("link"), family=(r.get("item_group_id") or None) and r["item_group_id"][:80],
        )
        item = _validated(fields, raw_id, skipped)
        if item:
            out.append(item)
    return out, skipped, currency


async def read_feed(http: httpx.AsyncClient, feed_url: str, *, homepage: str | None = None,
                    url_check: UrlCheck | None = None, max_products: int = MAX_PRODUCTS) -> ImportedShop:
    resp = await _get(http, feed_url, url_check)
    if resp.status_code != 200:
        raise ImportFailed(f"GET {feed_url} answered HTTP {resp.status_code}")
    try:
        rows = _feed_rows(resp.text)
    except (ET.ParseError, csv.Error) as exc:
        raise ImportFailed(f"{feed_url} is not a Google Merchant Center feed (XML, CSV or TSV): {exc}") from exc
    products, skipped, currency = map_feed(rows[:max_products])
    if not currency:
        raise ImportFailed(f"{feed_url} has no priced items")
    shop = homepage or _origin(feed_url)
    name = urlparse(shop).hostname or shop
    if homepage:
        home = await _get(http, f"{homepage.rstrip('/')}/", url_check)
        if home.status_code == 200:
            name = _site_name(home.text, name)
    return ImportedShop("feed", shop, name, currency, products, skipped)


# --------------------------------------------------------------------------- entry point


async def import_shop(http: httpx.AsyncClient, shop_url: str, *, feed_url: str | None = None,
                      currency: str | None = None, url_check: UrlCheck | None = None,
                      max_products: int = MAX_PRODUCTS) -> ImportedShop:
    """Detect the shop's platform and import its public catalog. Raises ``ImportFailed``."""
    shop = _origin(shop_url)
    if feed_url:
        imported = await read_feed(http, urljoin(shop + "/", feed_url), homepage=shop, url_check=url_check,
                                   max_products=max_products)
    else:
        imported = None
        for reader in (read_shopify, read_woocommerce):
            kwargs: dict[str, Any] = {"url_check": url_check, "max_products": max_products}
            if reader is read_shopify:
                kwargs["currency"] = currency
            try:
                imported = await reader(http, shop, **kwargs)
            except httpx.HTTPError:
                imported = None
            if imported is not None:
                break
        if imported is None:
            raise ImportFailed(f"{shop} exposes no public Shopify or WooCommerce catalog; give a product feed URL "
                               f"(Google Merchant Center format) instead")
    if imported.currency not in money.SUPPORTED_CURRENCIES:
        raise ImportFailed(f"{shop} prices in {imported.currency}, which ASHRE does not support yet "
                           f"(supported: {', '.join(sorted(money.SUPPORTED_CURRENCIES))})")
    if not imported.products:
        raise ImportFailed(f"no usable products at {shop} ({len(imported.skipped)} skipped)")
    return imported
