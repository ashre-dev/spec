"""Product lifecycle: deprecate / discontinue / reactivate rules, successors, tombstones, SKU reuse."""

from __future__ import annotations

import pytest

from ashre.protocol.errors import AshreError, ErrorCode
from ashre.vendor import lifecycle

from .conftest import product


def code_of(fn, *args, **kwargs) -> ErrorCode:
    with pytest.raises(AshreError) as exc:
        fn(*args, **kwargs)
    return exc.value.code


async def test_deprecate_defaults_sunset_to_notice_days_and_stays_purchasable(h):
    p = h.catalog.deprecate("JKT-SHELL-01", reason="replaced by v2")
    assert p.status == "deprecated" and p.purchasable is True
    assert p.deprecated_at == "2027-01-15T10:00:00.000Z"
    assert p.sunset_at == "2027-02-14T10:00:00.000Z"  # 30 deprecation_notice_days
    assert p.lifecycle_note == "replaced by v2" and p.replaced_by is None


async def test_deprecate_with_explicit_sunset_and_successor(h):
    p = h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02", sunset_at="2027-03-01T12:00:00+02:00")
    assert p.replaced_by == "JKT-SHELL-02"
    assert p.sunset_at == "2027-03-01T10:00:00.000Z"


async def test_deprecating_again_updates_successor_but_keeps_sunset(h):
    first = h.catalog.deprecate("JKT-SHELL-01")
    h.clock.advance(days=2)
    second = h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02")
    assert second.sunset_at == first.sunset_at and second.deprecated_at == first.deprecated_at
    assert second.replaced_by == "JKT-SHELL-02" and second.version == first.version + 1


async def test_deprecated_product_past_sunset_is_not_purchasable_lazily(h):
    h.catalog.deprecate("JKT-SHELL-01", sunset_at="2027-01-16T10:00:00Z")
    assert h.catalog.get_product("JKT-SHELL-01").purchasable is True
    h.clock.advance(days=1)
    p = h.catalog.get_product("JKT-SHELL-01")
    assert p.status == "deprecated" and p.purchasable is False  # status flips only via maintenance


async def test_reactivate_only_from_deprecated_and_clears_successor_and_sunset(h):
    assert code_of(h.catalog.reactivate, "JKT-SHELL-01") == ErrorCode.CONFLICT
    h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02")
    p = h.catalog.reactivate("JKT-SHELL-01", reason="back in range")
    assert p.status == "active" and p.replaced_by is None and p.sunset_at is None and p.deprecated_at is None
    assert p.purchasable is True


async def test_discontinued_is_terminal(h):
    p = h.catalog.discontinue("JKT-DOWN-01", reason="supplier gone")
    assert p.status == "discontinued" and p.purchasable is False and p.discontinued_at
    assert code_of(h.catalog.reactivate, "JKT-DOWN-01") == ErrorCode.CONFLICT
    assert code_of(h.catalog.deprecate, "JKT-DOWN-01") == ErrorCode.CONFLICT
    assert code_of(h.catalog.discontinue, "JKT-DOWN-01") == ErrorCode.CONFLICT
    assert code_of(h.catalog.update_product, "JKT-DOWN-01", {"price": "1.00"}) == ErrorCode.CONFLICT


async def test_deprecated_can_be_discontinued_and_keeps_its_successor(h):
    h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02")
    p = h.catalog.discontinue("JKT-SHELL-01")
    assert p.status == "discontinued" and p.replaced_by == "JKT-SHELL-02"


@pytest.mark.parametrize("target, code", [("JKT-SHELL-01", ErrorCode.INVALID_REQUEST),
                                          ("NO-SUCH-SKU", ErrorCode.INVALID_REQUEST),
                                          ("JKT-DOWN-01", ErrorCode.CONFLICT)])
async def test_replaced_by_must_exist_differ_from_itself_and_not_be_discontinued(h, target, code):
    h.catalog.discontinue("JKT-DOWN-01")
    assert code_of(h.catalog.deprecate, "JKT-SHELL-01", replaced_by=target) == code
    assert code_of(h.catalog.discontinue, "JKT-SHELL-01", replaced_by=target) == code
    assert h.catalog.get_product("JKT-SHELL-01").status == "active"


async def test_replaced_by_cycle_is_rejected(h):
    h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02")
    assert code_of(h.catalog.deprecate, "JKT-SHELL-02", replaced_by="JKT-SHELL-01") == ErrorCode.CONFLICT
    h.catalog.deprecate("JKT-SHELL-02", replaced_by="JKT-FLEECE-01")
    with pytest.raises(AshreError) as exc:
        h.catalog.deprecate("JKT-FLEECE-01", replaced_by="JKT-SHELL-01")
    assert exc.value.code == ErrorCode.CONFLICT and "cycle" in exc.value.message
    assert h.catalog.get_product("JKT-FLEECE-01").status == "active"


async def test_successor_resolution_follows_chain_to_first_purchasable(h):
    h.catalog.deprecate("JKT-SHELL-02", replaced_by="JKT-FLEECE-01")
    h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02")
    assert h.catalog.successor("JKT-SHELL-01") == "JKT-SHELL-02"  # deprecated but still purchasable
    h.catalog.discontinue("JKT-SHELL-02")
    assert h.catalog.successor("JKT-SHELL-01") == "JKT-FLEECE-01"
    assert h.catalog.successor("JKT-FLEECE-01") is None


async def test_successor_resolution_skips_products_past_sunset(h):
    h.catalog.deprecate("JKT-SHELL-02", replaced_by="JKT-FLEECE-01", sunset_at="2027-01-16T00:00:00Z")
    h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02")
    assert h.catalog.successor("JKT-SHELL-01") == "JKT-SHELL-02"
    h.clock.advance(days=1)
    assert h.catalog.successor("JKT-SHELL-01") == "JKT-FLEECE-01"


async def test_successor_resolution_stops_after_five_hops(h):
    chain = [f"CHAIN-{i:02d}" for i in range(8)]
    for sku in chain:
        h.catalog.create_product(product(sku, f"Chain {sku}", "accessories", "1.00", 1))
    for i in range(len(chain) - 2, -1, -1):  # CHAIN-00 → 01 → ... → 07
        h.catalog.deprecate(chain[i], replaced_by=chain[i + 1])
    for sku in chain[1:6]:
        h.catalog.discontinue(sku)
    # 00 → 01 x → 02 x → 03 x → 04 x → 05 x → 06 (deprecated, purchasable) is hop 6: out of reach
    assert h.catalog.successor("CHAIN-00") is None
    assert h.catalog.successor("CHAIN-01") == "CHAIN-06"  # exactly five hops


async def test_tombstones_remain_resolvable(h):
    h.catalog.discontinue("JKT-DOWN-01", reason="gone")
    p = h.catalog.get_product("JKT-DOWN-01")
    assert p.sku == "JKT-DOWN-01" and p.status == "discontinued" and p.lifecycle_note == "gone"
    client = h.mcp(await h.token())
    over_mcp = await client.call("get_product", {"sku": "jkt-down-01"})
    assert over_mcp["status"] == "discontinued" and over_mcp["purchasable"] is False
    with pytest.raises(AshreError) as exc:
        h.catalog.get_product("NEVER-EXISTED")
    assert exc.value.code == ErrorCode.NOT_FOUND


async def test_sku_is_never_reusable(h):
    h.catalog.discontinue("JKT-DOWN-01")
    with pytest.raises(AshreError) as exc:
        h.catalog.create_product(product("JKT-DOWN-01", "New Down Jacket", "jackets", "199.00"))
    assert exc.value.code == ErrorCode.CONFLICT and "never reused" in exc.value.message
    with pytest.raises(AshreError) as exc:
        h.catalog.create_product(product("JKT-SHELL-01", "Dup", "jackets", "1.00"))
    assert exc.value.code == ErrorCode.CONFLICT
    assert h.catalog.get_product("JKT-DOWN-01").name == "Aurora Down Jacket"


async def test_sunset_maintenance_discontinues_past_sunset_products_with_events(h):
    h.catalog.deprecate("JKT-SHELL-01", replaced_by="JKT-SHELL-02", sunset_at="2027-01-16T00:00:00Z")
    h.catalog.deprecate("JKT-FLEECE-01")  # default sunset, 30 days out
    before = h.catalog.version()
    assert h.catalog.run_sunset()["discontinued"] == []
    h.clock.advance(days=2)
    result = h.catalog.run_sunset()
    assert result == {"discontinued": ["JKT-SHELL-01"], "catalog_version": before + 1}
    p = h.catalog.get_product("JKT-SHELL-01")
    assert p.status == "discontinued" and p.discontinued_at == "2027-01-16T00:00:00.000Z"
    assert p.replaced_by == "JKT-SHELL-02"
    event = h.catalog.changes(before).events[0]
    assert event.type == "product.discontinued" and event.changes["status"] == ["deprecated", "discontinued"]
    assert h.catalog.get_product("JKT-FLEECE-01").status == "deprecated"


async def test_deprecation_notice_wording():
    row = {"sku": "A-1", "status": "deprecated", "replaced_by": "B-2", "sunset_at": "2027-02-14T10:00:00.000Z"}
    assert lifecycle.deprecation_notice(row) == "Deprecated; replaced by B-2; available until 2027-02-14"
    assert lifecycle.deprecation_notice({**row, "replaced_by": None}) == "Deprecated; available until 2027-02-14"
