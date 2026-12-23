"""Performance guardrails at 600+ SKUs (M7), measured in-process over the MCP transport.

PLAN §6 M7: search median < 50 ms over 50 queries; tests assert < 250 ms to absorb slow CI
machines. The other bounds are generous ceilings that only catch accidental O(n²) regressions.
"""

from __future__ import annotations

import statistics
import time
from decimal import ROUND_HALF_UP, Decimal

import pytest

from ashre.mcp import ToolError
from ashre.protocol.canonical import catalog_digest
from ashre.protocol.models import ChangeFeed, ListProductsParams, ProductPage, Quote, SearchParams, SearchResult
from ashre.vendor.scenarios import seasonal_refresh

SEARCH_MEDIAN_BOUND_MS = 250.0
QUERIES = [
    "10k ohm resistor", "100uF capacitor 25V", "usb-c cable 2m", "esp32 dev board", "20000mah power bank",
    "soldering station", "4.7k resistor", "headlamp 400 lumen", "multimeter", "breadboard 830",
]


async def _session(h):
    client = h.mcp(await h.token())
    await client.initialize()
    return client


def ms(start: float) -> float:
    return (time.perf_counter() - start) * 1000


async def test_search_median_over_50_queries_is_within_bound(voltline):
    seasonal_refresh(voltline.catalog, dry_run=False)  # 646 SKUs incl. deprecated and tombstones
    client = await _session(voltline)
    timings = []
    for i in range(50):
        query = QUERIES[i % len(QUERIES)]
        start = time.perf_counter()
        result = SearchResult.model_validate(await client.call("search_products", {"query": query, "page_size": 20}))
        timings.append(ms(start))
        assert result.total > 0, query
    median = statistics.median(timings)
    assert median < SEARCH_MEDIAN_BOUND_MS, f"median {median:.1f} ms"
    # the engine itself (no transport) is far below the 50 ms target
    engine = []
    for query in QUERIES * 5:
        start = time.perf_counter()
        voltline.catalog.search(SearchParams(query=query))
        engine.append(ms(start))
    assert statistics.median(engine) < 50.0


async def test_list_products_full_pass_reproduces_the_digest(voltline):
    seasonal_refresh(voltline.catalog, dry_run=False)
    client = await _session(voltline)
    start = time.perf_counter()
    items, cursor, pages = [], None, 0
    while True:
        args = {"limit": 200, **({"cursor": cursor} if cursor else {})}
        page = ProductPage.model_validate(await client.call("list_products", args))
        pages += 1
        items.extend(page.items)
        cursor = page.next_cursor
        if not cursor:
            break
    elapsed = ms(start)
    skus = [p.sku for p in items]
    assert skus == sorted(skus) and len(skus) == len(set(skus)) == voltline.catalog.product_count() >= 600
    assert pages == -(-len(skus) // 200)
    assert catalog_digest({p.sku: p.version for p in items}) == voltline.catalog.digest()
    assert elapsed < 5000, f"full pass took {elapsed:.0f} ms"


async def test_catalog_changes_pages_through_a_refresh(voltline):
    since = voltline.catalog.version()
    out = seasonal_refresh(voltline.catalog, dry_run=False)
    expected = sum(out["counts"].values())
    client = await _session(voltline)
    start = time.perf_counter()
    versions, cursor, pages = [], since, 0
    while True:
        feed = ChangeFeed.model_validate(await client.call("catalog_changes", {"since_version": cursor, "limit": 50}))
        pages += 1
        versions.extend(e.version for e in feed.events)
        assert feed.from_version == cursor and feed.resync_required is False
        cursor = feed.to_version
        if not feed.has_more:
            break
    elapsed = ms(start)
    assert versions == list(range(since + 1, since + expected + 1)) and pages == -(-expected // 50)
    assert elapsed < 2000, f"feed paging took {elapsed:.0f} ms"


async def test_quote_with_fifty_lines_is_fast_and_arithmetically_exact(voltline):
    client = await _session(voltline)
    listing = voltline.catalog.list_products(ListProductsParams(limit=200)).items
    skus = [p.sku for p in listing if p.purchasable and p.available >= 120 and "DE" in p.ships_to][:50]
    assert len(skus) == 50
    items = [{"sku": s, "quantity": (i % 3) * 50 + 5} for i, s in enumerate(skus)]  # 5, 55, 105 → 0 %, 5 %, 12 %
    start = time.perf_counter()
    raw = await client.call("create_quote", {"items": items, "ships_to": "DE"})
    elapsed = ms(start)
    quote = Quote.model_validate(raw)
    assert len(quote.lines) == 50 and elapsed < 250, f"{elapsed:.0f} ms"
    tiers = {5: 0, 55: 5, 105: 12}
    subtotal = discount = Decimal(0)
    for line in quote.lines:
        total = Decimal(line.unit_price) * line.quantity
        assert Decimal(line.line_total) == total
        assert Decimal(line.line_discount) == (total * tiers[line.quantity] / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
        subtotal += total
        discount += Decimal(line.line_discount)
    assert (Decimal(quote.subtotal), Decimal(quote.discount)) == (subtotal, discount)
    assert Decimal(quote.total) == subtotal - discount + Decimal(quote.shipping)
    extra = next(p.sku for p in listing if p.sku not in skus and p.purchasable)
    with pytest.raises(ToolError) as exc:  # max_quote_lines is 50
        await client.call("create_quote", {"items": items + [{"sku": extra, "quantity": 1}], "ships_to": "DE"})
    assert exc.value.code == "invalid_request"
