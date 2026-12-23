"""Reservations: holds reduce availability, lazy expiry releases, one per quote, never oversell."""

from __future__ import annotations

import asyncio
import threading

import pytest

from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import SearchParams

from .conftest import product


async def test_reservation_holds_reduce_available_but_not_stock(h):
    quote = h.quote({"TENT-3P-01": 2})
    res = h.service.reserve(quote["quote_id"], "buyer-1")
    assert res.status == "held" and res.quote_id == quote["quote_id"]
    assert [ln.model_dump() for ln in res.lines] == [{"sku": "TENT-3P-01", "quantity": 2}]
    p = h.catalog.get_product("TENT-3P-01")
    assert p.stock == 2 and p.available == 0 and p.in_stock is False
    assert "TENT-3P-01" not in [r.sku for r in h.catalog.search(SearchParams(query="tent", in_stock=True)).results]
    with pytest.raises(AshreError) as exc:
        h.quote({"TENT-3P-01": 1}, payer="buyer-2")
    assert exc.value.details["lines"][0]["reason"] == "insufficient_stock"


async def test_reservation_expiry_releases_the_hold(h):
    quote = h.quote({"TENT-3P-01": 2})
    res = h.service.reserve(quote["quote_id"], "buyer-1")
    assert res.expires_at == "2027-01-15T10:10:00.000Z"  # reservation_ttl_seconds = 600
    h.clock.advance(seconds=599)
    assert h.available("TENT-3P-01") == 0
    h.clock.advance(seconds=1)
    assert h.available("TENT-3P-01") == 2
    assert h.service.get_reservation(res.reservation_id, "buyer-1").status == "expired"


async def test_reserving_the_same_quote_again_returns_the_same_held_reservation(h):
    quote = h.quote({"STOVE-01": 3})
    first = h.service.reserve(quote["quote_id"], "buyer-1")
    second = h.service.reserve(quote["quote_id"], "buyer-1")
    assert second.reservation_id == first.reservation_id and second.status == "held"
    assert h.available("STOVE-01") == 17  # held once, not twice


async def test_reserve_after_hold_expiry_creates_a_fresh_hold_while_the_quote_lives(h):
    quote = h.quote({"STOVE-01": 3})
    first = h.service.reserve(quote["quote_id"], "buyer-1")
    h.clock.advance(seconds=601)
    second = h.service.reserve(quote["quote_id"], "buyer-1")
    assert second.reservation_id != first.reservation_id and second.status == "held"
    assert second.expires_at == "2027-01-15T10:20:01.000Z"  # may outlive the quote (honour rule)
    assert h.available("STOVE-01") == 17


async def test_reserve_rejects_another_payers_quote(h):
    quote = h.quote({"STOVE-01": 1}, payer="buyer-1")
    with pytest.raises(AshreError) as exc:
        h.service.reserve(quote["quote_id"], "buyer-2")
    assert exc.value.code == ErrorCode.QUOTE_NOT_FOUND
    with pytest.raises(AshreError) as exc:
        h.service.reserve("qt_000000000000000000000000", "buyer-1")
    assert exc.value.code == ErrorCode.QUOTE_NOT_FOUND


async def test_reserve_rejects_an_expired_quote(h):
    quote = h.quote({"STOVE-01": 1})
    h.clock.advance(seconds=900)
    with pytest.raises(AshreError) as exc:
        h.service.reserve(quote["quote_id"], "buyer-1")
    assert exc.value.code == ErrorCode.QUOTE_EXPIRED


async def test_reserve_rejects_a_product_discontinued_after_quoting(h):
    quote = h.quote({"STOVE-01": 1, "LAMP-01": 1})
    h.catalog.discontinue("STOVE-01")
    with pytest.raises(AshreError) as exc:
        h.service.reserve(quote["quote_id"], "buyer-1")
    assert exc.value.code == ErrorCode.NOT_PURCHASABLE
    assert [ln["sku"] for ln in exc.value.details["lines"]] == ["STOVE-01"]
    assert h.available("LAMP-01") == 15  # nothing held


async def test_reserve_rejects_when_others_hold_the_stock(h):
    q1 = h.quote({"TENT-3P-01": 2}, payer="buyer-1")
    q2 = h.quote({"TENT-3P-01": 1}, payer="buyer-2")
    h.service.reserve(q1["quote_id"], "buyer-1")
    with pytest.raises(AshreError) as exc:
        h.service.reserve(q2["quote_id"], "buyer-2")
    assert exc.value.code == ErrorCode.INSUFFICIENT_STOCK
    assert exc.value.details["lines"] == [{"sku": "TENT-3P-01", "requested": 1, "available": 0}]


async def test_concurrent_reservations_never_oversell(h):
    h.catalog.create_product(product("HOT-ITEM-01", "Limited Edition Mug", "accessories", "12.00", 10))
    quotes = [h.quote({"HOT-ITEM-01": 1}, payer=f"buyer-{i}") for i in range(40)]
    barrier = threading.Barrier(len(quotes))
    won: list[str] = []
    lost: list[str] = []
    errors: list[BaseException] = []
    guard = threading.Lock()

    def attempt(i: int) -> None:
        barrier.wait()
        try:
            res = h.service.reserve(quotes[i]["quote_id"], f"buyer-{i}")
            with guard:
                won.append(res.reservation_id)
        except AshreError as exc:
            with guard:
                (lost if exc.code == ErrorCode.INSUFFICIENT_STOCK else errors).append(exc)
        except BaseException as exc:  # pragma: no cover - surfaced below
            with guard:
                errors.append(exc)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(len(quotes))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert len(won) == 10 and len(lost) == 30 and len(set(won)) == 10
    p = h.catalog.get_product("HOT-ITEM-01")
    assert p.stock == 10 and p.available == 0


async def test_concurrent_checkouts_without_reservation_never_oversell(h):
    h.catalog.create_product(product("HOT-ITEM-02", "Limited Edition Pin", "accessories", "5.00", 7))
    jobs = []
    for i in range(25):
        quote = h.quote({"HOT-ITEM-02": 1}, payer=f"buyer-{i}")
        params = h.checkout_params(quote, h.pay_order(quote, f"buyer-{i}").id)
        jobs.append((params, f"buyer-{i}"))
    barrier = threading.Barrier(len(jobs))
    outcomes: list[str] = []
    guard = threading.Lock()

    def attempt(params, payer) -> None:
        barrier.wait()
        try:
            order = asyncio.run(h.service.checkout(params, payer))
            result = order["status"]
        except AshreError as exc:
            result = exc.code.value
        with guard:
            outcomes.append(result)

    threads = [threading.Thread(target=attempt, args=job) for job in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert outcomes.count("confirmed") == 7
    assert outcomes.count("insufficient_stock") == 18
    assert h.catalog.get_product("HOT-ITEM-02").stock == 0


async def test_checkout_without_reservation_respects_other_buyers_holds(h):
    held = h.quote({"TENT-3P-01": 2}, payer="buyer-1")
    other = h.quote({"TENT-3P-01": 1}, payer="buyer-2")  # quoted before the hold existed
    h.service.reserve(held["quote_id"], "buyer-1")
    with pytest.raises(AshreError) as exc:
        await h.service.checkout(h.checkout_params(other, h.pay_order(other, "buyer-2").id), "buyer-2")
    assert exc.value.code == ErrorCode.INSUFFICIENT_STOCK
