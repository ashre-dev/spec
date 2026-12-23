"""The in-process network on the real seed catalogs (Kestrel Outdoor ~120 SKUs, Voltline ~600 SKUs)."""

import pytest

from ashre.buyer.trust import TrustStore
from ashre.buyer.vendor_session import VendorSession
from ashre.buyer.wallet import BuyerWallet, QueryBudget
from ashre.stack import InProcessStack




@pytest.fixture
async def stack(clock):
    s = await InProcessStack.start(clock=clock)
    yield s
    await s.aclose()


async def test_both_reference_vendors_boot_from_seed_and_verify(stack):
    trust = TrustStore(stack.registry_url, stack.http, clock=stack.clock)
    records = {r.vendor_id: r for r in await trust.discover()}
    assert set(records) == {"kestrel-outdoor", "voltline-components"}
    assert records["kestrel-outdoor"].catalog.product_count >= 100
    assert records["voltline-components"].catalog.product_count >= 550
    assert all(r.verified for r in records.values())


async def test_shopper_queries_find_the_right_products_over_the_protocol(stack):
    trust = TrustStore(stack.registry_url, stack.http, clock=stack.clock)
    wallet = BuyerWallet(stack.wallet(), QueryBudget(limit="1.00"), payer_id="buyer-probe", clock=stack.clock)
    records = {r.vendor_id: r for r in await trust.discover()}

    kestrel = VendorSession(records["kestrel-outdoor"], stack.http, clock=stack.clock)
    await kestrel.connect()
    await kestrel.ensure_access(wallet)
    jackets = await kestrel.search({"query": "waterproof rain jacket", "max_price": "200", "ships_to": "FI", "in_stock": True})
    assert jackets.total >= 3
    assert all(float(p.price) <= 200 for p in jackets.results)
    assert jackets.results[0].category == "rain-jackets"

    volt = VendorSession(records["voltline-components"], stack.http, clock=stack.clock)
    await volt.connect()
    await volt.ensure_access(wallet)
    res = await volt.search({"query": "10k ohm resistor"})
    assert res.total >= 1 and res.results[0].attributes.get("resistance_ohm") == 10000
    quote = await volt.quote([{"sku": res.results[0].sku, "quantity": 100}], "DE")
    assert quote.quote.discount != "0.00"  # 100+ units → 12 % volume tier

    for session in (kestrel, volt):
        banks = await session.search({"query": "20000mah power bank"})
        assert banks.total >= 1
