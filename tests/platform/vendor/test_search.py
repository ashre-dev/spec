"""Search: relevance, filters, deprecated visibility, pagination bounds, stable ordering, speed."""

from __future__ import annotations

import statistics
import time

import pytest
from pydantic import ValidationError

from ashre.mcp import McpProtocolError
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import ProductInput, SearchParams
from ashre.vendor.search import SearchIndex, index_terms, query_terms

from .conftest import product


def skus(result) -> list[str]:
    return [r.sku for r in result.results]


def search(h, **kw):
    return h.catalog.search(SearchParams(**kw))


# ----------------------------------------------------------------- tokenization & scoring units


def test_tokenizer_folds_accents_plurals_and_compounds():
    assert query_terms("Fjällgård JACKETS for the batteries") == ["fjallgard", "jacket", "battery"]
    terms = index_terms("USB-C 20000mAh power-bank")
    assert {"usb", "c", "usbc", "20000mah", "20000", "mah", "power", "bank", "powerbank"} <= set(terms)


def test_exact_term_scores_above_prefix_match():
    index = SearchIndex()
    index.upsert("A", {"name": "Jack Pine Stove"})
    index.upsert("B", {"name": "Insulated Jacket"})
    scores = index.score("jack")
    assert scores["A"] > scores["B"] > 0


def test_field_weights_rank_name_over_tags_over_description():
    index = SearchIndex()
    index.upsert("NAME", {"name": "Lantern"})
    index.upsert("TAG", {"name": "Thing", "tags": ["lantern"]})
    index.upsert("DESC", {"name": "Other", "description": "a lantern inside"})
    scores = index.score("lantern")
    assert scores["NAME"] > scores["TAG"] > scores["DESC"] > 0


def test_every_query_term_contributes_to_the_score():
    index = SearchIndex()
    index.upsert("BOTH", {"name": "Red Tent"})
    index.upsert("ONE", {"name": "Red Kettle"})
    scores = index.score("red tent")
    assert scores["BOTH"] > 2 * scores["ONE"]


def test_index_upsert_replaces_old_terms():
    index = SearchIndex()
    index.upsert("A", {"name": "Kettle"})
    index.upsert("A", {"name": "Lantern"})
    assert index.score("kettle") == {}
    assert "A" in index.score("lantern")


# ----------------------------------------------------------------- relevance over the fixture catalog


async def test_search_ranks_products_matching_all_terms_in_the_name_first(h):
    result = search(h, query="waterproof jacket")
    order = skus(result)
    assert set(order[:2]) == {"JKT-SHELL-01", "JKT-SHELL-02"}
    # full matches (both terms) precede partial matches (one term)
    assert order.index("JKT-RAIN-01") < order.index("BOOT-HIKE-01")
    assert order.index("JKT-RAIN-01") < order.index("JKT-DOWN-01")
    assert all(r.score is not None and r.score > 0 for r in result.results)
    scores = [r.score for r in result.results]
    assert scores == sorted(scores, reverse=True)


async def test_search_matches_accent_folded_brand_attributes_and_plural_forms(h):
    assert skus(search(h, query="fjallgard")) == ["BOTTLE-01"]
    assert skus(search(h, query="gore-tex")) == ["JKT-SHELL-01"]
    assert skus(search(h, query="400 lumen")) == ["LAMP-01"]
    assert skus(search(h, query="jackets")) == skus(search(h, query="jacket"))


async def test_search_prefix_query_finds_longer_terms(h):
    found = skus(search(h, query="merin"))
    assert found == ["SOCK-WOOL-01"]


async def test_search_without_a_query_lists_everything_in_sku_order(h):
    everything = skus(search(h, page_size=50))
    assert everything == sorted(everything) and len(everything) == 14
    assert skus(search(h, query="   ", page_size=50)) == everything  # blank is "no query"


async def test_stop_word_only_query_returns_no_results(h):  # R1-27
    result = search(h, query="the and for", page_size=50)
    assert result.total == 0 and result.results == []


async def test_search_unknown_term_returns_nothing(h):
    result = search(h, query="snowmobile")
    assert result.total == 0 and result.results == []


# ----------------------------------------------------------------- filters


async def test_search_filters_by_category(h):
    result = search(h, category="camping", page_size=50)
    assert set(skus(result)) == {"TENT-2P-01", "TENT-3P-01", "STOVE-01"}


async def test_search_filters_by_price_range_inclusive(h):
    result = search(h, min_price="49.00", max_price="119.00", page_size=50)
    assert set(skus(result)) == {"JKT-FLEECE-01", "JKT-RAIN-01", "BOOT-TRAIL-01", "STOVE-01"}


async def test_search_rejects_min_price_above_max_price(h):
    with pytest.raises(AshreError) as exc:
        search(h, min_price="100", max_price="50")
    assert exc.value.code == ErrorCode.INVALID_REQUEST


async def test_search_in_stock_filter_excludes_zero_availability(h):
    assert "JKT-RAIN-01" in skus(search(h, query="rain jacket"))
    assert "JKT-RAIN-01" not in skus(search(h, query="rain jacket", in_stock=True))


async def test_search_filters_by_ships_to_country(h):
    assert "TENT-2P-01" in skus(search(h, query="tent", ships_to="SE"))
    assert skus(search(h, query="tent", ships_to="NO")) == ["TENT-3P-01"]
    assert search(h, query="tent", ships_to="DE").total == 0  # vendor does not ship to DE at all


async def test_search_hides_deprecated_by_default_and_never_shows_discontinued(h):
    h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02")
    h.catalog.discontinue("JKT-DOWN-01")
    default = skus(search(h, query="jacket", page_size=50))
    assert "JKT-SHELL-01" not in default and "JKT-DOWN-01" not in default
    with_deprecated = search(h, query="jacket", include_deprecated=True, page_size=50)
    assert "JKT-SHELL-01" in skus(with_deprecated)
    assert "JKT-DOWN-01" not in skus(with_deprecated)
    hit = next(r for r in with_deprecated.results if r.sku == "JKT-SHELL-01")
    assert hit.status == "deprecated" and hit.replaced_by == "JKT-SHELL-02"


async def test_search_hides_deprecated_past_sunset_even_when_requested(h):
    h.catalog.deprecate("JKT-SHELL-01", sunset_at="2027-01-20T00:00:00Z")
    assert "JKT-SHELL-01" in skus(search(h, query="shell", include_deprecated=True))
    h.clock.advance(days=6)
    assert "JKT-SHELL-01" not in skus(search(h, query="shell", include_deprecated=True))


# ----------------------------------------------------------------- pagination & ordering


async def test_search_page_size_is_capped_at_50():
    SearchParams(page_size=50)
    with pytest.raises(ValidationError):
        SearchParams(page_size=51)
    with pytest.raises(ValidationError):
        SearchParams(page=0)


async def test_search_page_size_above_50_is_invalid_params_over_mcp(h):
    client = h.mcp(await h.token())
    with pytest.raises(McpProtocolError) as exc:
        await client.call("search_products", {"page_size": 51})
    assert exc.value.code == -32602


@pytest.mark.parametrize("sort", ["relevance", "price_asc", "price_desc", "newest", "name"])
async def test_search_pagination_is_stable_and_complete_for_every_sort(h, sort):
    full = search(h, sort=sort, page_size=50, include_deprecated=True)
    paged: list[str] = []
    for page in range(1, 6):
        result = search(h, sort=sort, page=page, page_size=3, include_deprecated=True)
        assert result.total == full.total and result.page == page and result.page_size == 3
        paged.extend(skus(result))
    assert paged == skus(full)
    assert len(set(paged)) == full.total == h.catalog.product_count()
    assert search(h, sort=sort, page=100, page_size=3).results == []


async def test_search_sort_orders_with_sku_tie_break(h):
    h.catalog.create_product(product("BOTTLE-00", "Steel Water Bottle 1L", "accessories", "24.00", 5))
    by_price = search(h, sort="price_asc", page_size=50).results
    prices = [float(r.price) for r in by_price]
    assert prices == sorted(prices)
    tied = [r.sku for r in by_price if r.price == "24.00"]
    assert tied == ["BOTTLE-00", "BOTTLE-01"]
    desc = search(h, sort="price_desc", page_size=50).results
    assert [r.sku for r in desc if r.price == "24.00"] == ["BOTTLE-00", "BOTTLE-01"]
    assert desc[0].sku == "TENT-3P-01"
    names = [r.name.lower() for r in search(h, sort="name", page_size=50).results]
    assert names == sorted(names)
    h.clock.advance(60)
    h.catalog.create_product(product("ZZZ-NEW-01", "Newest Thing", "accessories", "5.00", 1))
    assert search(h, sort="newest").results[0].sku == "ZZZ-NEW-01"


async def test_search_result_carries_total_and_catalog_version(h):
    result = search(h, query="tent")
    assert result.total == 2
    assert result.catalog_version == h.catalog.version() == len(h.config.seed_products)


async def test_search_over_600_products_is_fast(make_harness):
    words = ["alpine", "trail", "storm", "ember", "glacier", "fjord", "aurora", "taiga", "summit", "harbor"]
    kinds = ["jacket", "boot", "tent", "stove", "lamp", "glove", "sock", "pack", "bottle", "rope"]
    products = [
        ProductInput(sku=f"SKU-{i:04d}", name=f"{words[i % 10].title()} {kinds[(i // 10) % 10].title()} {i}",
                     category=kinds[(i // 10) % 10], price=f"{5 + i % 200}.00", currency="EUR", stock=i % 7,
                     tags=[words[(i * 3) % 10], kinds[i % 10]], description=f"{words[(i * 7) % 10]} grade gear")
        for i in range(600)
    ]
    big = make_harness(seed_products=products)
    queries = ["alpine jacket", "storm", "glacier tent", "ember stove lamp", "fjo", "summit pack bottle",
               "aurora", "taiga glove", "harbor rope", "trail boot"] * 5
    timings = []
    for q in queries:
        started = time.perf_counter()
        result = big.catalog.search(SearchParams(query=q, in_stock=True, page_size=20))
        timings.append(time.perf_counter() - started)
        assert result.total > 0
    # PLAN M7 (R0-36): median over 50 queries; target < 50 ms, asserted < 250 ms for slow CI machines
    median = statistics.median(timings)
    assert median < 0.25, f"search median {median * 1000:.1f} ms"
