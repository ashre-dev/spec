"""Catalog mirror: full sync, delta sync, digest equality, resync on retention overflow, successors."""

import pytest

from ashre.buyer.mirror import CatalogMirror, MirrorError
from ashre.buyer.vendor_session import VendorSession, VendorToolError
from ashre.protocol import models as m

from .fakes import FakeVendor, seed_outdoor


class FeedLimit:
    """Wraps a session so catalog_changes pages are small (forces has_more paging)."""

    def __init__(self, session, limit):
        self.session, self.limit = session, limit

    async def list_products(self, **kw):
        return await self.session.list_products(**kw)

    async def catalog_changes(self, since_version, *, limit=500):
        return await self.session.catalog_changes(since_version, limit=self.limit)

    async def get_product(self, sku):
        return await self.session.get_product(sku)


class MutateWhilePaging:
    """Changes the vendor catalog right after the first list_products page (a concurrent edit)."""

    def __init__(self, session, mutate):
        self.session, self.mutate, self.done = session, mutate, False

    async def list_products(self, **kw):
        page = await self.session.list_products(**kw)
        if not self.done:
            self.done = True
            self.mutate()
        return page

    async def catalog_changes(self, since_version, *, limit=500):
        return await self.session.catalog_changes(since_version, limit=limit)

    async def get_product(self, sku):
        return await self.session.get_product(sku)


async def open_session(vendor, net, clock, wallet):
    net.transport.mount(vendor.origin, vendor.app)
    session = VendorSession(vendor.record(), net.http, clock=clock)
    await session.connect()
    await session.ensure_access(wallet)
    return session


@pytest.fixture
async def ks(kestrel, net, clock, wallet):
    return await open_session(kestrel, net, clock, wallet)


@pytest.fixture
def mirror(clock):
    mirror = CatalogMirror(clock=clock)
    yield mirror
    mirror.close()


async def test_full_sync_mirrors_every_product_and_matches_the_vendor_digest(mirror, ks, kestrel):
    result = await mirror.full_sync(ks, "kestrel-outdoor", page_limit=2)
    assert result.mode == "full" and result.products == len(kestrel.products) == 6
    assert result.pages == 3 and result.to_version == kestrel.version
    assert mirror.digest("kestrel-outdoor") == kestrel.digest() == result.digest
    assert mirror.version("kestrel-outdoor") == kestrel.version
    product = mirror.get("kestrel-outdoor", "KST-JKT-001")
    assert product.name == "Storm Shell Waterproof Jacket" and product.version == 1
    stats = mirror.stats("kestrel-outdoor")
    assert stats["product_count"] == 6 and stats["active_count"] == 6 and stats["full_syncs"] == 1


async def test_mirror_never_stores_availability(mirror, ks, kestrel):
    await mirror.full_sync(ks, "kestrel-outdoor")
    row = mirror._db.execute("SELECT body_json FROM mirror_products WHERE sku = 'KST-JKT-001'").fetchone()
    for live in ("stock", "available", "in_stock", "purchasable"):
        assert f'"{live}"' not in row["body_json"]


async def test_delta_sync_applies_updates_deprecations_and_additions(mirror, ks, kestrel):
    await mirror.full_sync(ks, "kestrel-outdoor")
    start = kestrel.version
    kestrel.update_price("KST-JKT-001", "179.00")
    kestrel.update_price("KST-JKT-001", "169.00")  # same SKU twice: fetched once
    kestrel.add("KST-JKT-004", "Storm Shell 2 Waterproof Jacket", "199.00", category="jackets", family="storm-shell")
    kestrel.deprecate("KST-JKT-002", replaced_by="KST-JKT-004")
    kestrel.discontinue("KST-BT-001")
    kestrel.update("KST-HL-001", description="Now with red light")
    kestrel.calls["get_product"] = 0

    result = await mirror.delta_sync(ks, "kestrel-outdoor")
    assert result.mode == "delta" and result.from_version == start and result.to_version == kestrel.version
    assert result.events == 6
    assert sorted(result.refetched) == ["KST-BT-001", "KST-HL-001", "KST-JKT-001", "KST-JKT-002", "KST-JKT-004"]
    assert kestrel.calls["get_product"] == 5
    assert mirror.digest("kestrel-outdoor") == kestrel.digest()
    assert mirror.get("kestrel-outdoor", "KST-JKT-001").price == "169.00"
    dep = mirror.get("kestrel-outdoor", "KST-JKT-002")
    assert dep.status == m.ProductStatus.DEPRECATED and dep.replaced_by == "KST-JKT-004"
    assert mirror.get("kestrel-outdoor", "KST-BT-001").status == m.ProductStatus.DISCONTINUED
    stats = mirror.stats("kestrel-outdoor")
    assert (stats["deprecated_count"], stats["discontinued_count"], stats["delta_syncs"]) == (1, 1, 1)


async def test_delta_sync_follows_has_more_across_feed_pages(mirror, ks, kestrel):
    await mirror.full_sync(ks, "kestrel-outdoor")
    for i, sku in enumerate(["KST-JKT-001", "KST-JKT-002", "KST-JKT-003", "KST-BT-001", "KST-TNT-001"]):
        kestrel.update_price(sku, f"{100 + i}.00")
    kestrel.calls["catalog_changes"] = 0
    result = await mirror.delta_sync(FeedLimit(ks, 2), "kestrel-outdoor")
    assert kestrel.calls["catalog_changes"] == 3 and result.events == 5
    assert mirror.digest("kestrel-outdoor") == kestrel.digest()


async def test_stock_changes_do_not_touch_the_mirror(mirror, ks, kestrel):
    await mirror.full_sync(ks, "kestrel-outdoor")
    digest = mirror.digest("kestrel-outdoor")
    kestrel.set_stock("KST-JKT-001", 0)
    result = await mirror.delta_sync(ks, "kestrel-outdoor")
    assert result.events == 0 and result.refetched == [] and mirror.digest("kestrel-outdoor") == digest == kestrel.digest()


async def test_retention_overflow_forces_resync_which_ends_in_sync(net, clock, ledger, wallet, mirror):
    vendor = seed_outdoor(FakeVendor("kestrel-outdoor", clock=clock, ledger=ledger, retention=10))
    session = await open_session(vendor, net, clock, wallet)
    await mirror.full_sync(session, "kestrel-outdoor")
    synced_at = mirror.version("kestrel-outdoor")
    for i in range(15):  # more events than the vendor retains
        vendor.update_price("KST-HL-001", f"{30 + i}.00")
    vendor.deprecate("KST-JKT-002", replaced_by="KST-JKT-001")
    result = await mirror.delta_sync(session, "kestrel-outdoor")
    assert result.mode == "resync" and result.from_version == synced_at and result.to_version == vendor.version
    assert mirror.digest("kestrel-outdoor") == vendor.digest()
    assert mirror.get("kestrel-outdoor", "KST-HL-001").price == "44.00"
    assert mirror.stats("kestrel-outdoor")["full_syncs"] == 2


async def test_full_sync_catches_edits_made_while_paging(mirror, ks, kestrel):
    """M1.1 point 5 (PLAN §4.8 mirror resume point): resume the feed from the FIRST page's version."""
    first_page_version = kestrel.version

    def edit():
        kestrel.update_price("KST-BT-001", "99.00")  # BT-001 is on the first page, already fetched
    result = await mirror.full_sync(MutateWhilePaging(ks, edit), "kestrel-outdoor", page_limit=2)
    assert result.from_version == first_page_version and result.to_version == first_page_version + 1
    assert result.refetched == ["KST-BT-001"]
    assert mirror.digest("kestrel-outdoor") == kestrel.digest()
    assert mirror.get("kestrel-outdoor", "KST-BT-001").price == "99.00"


async def test_feed_follows_the_exact_m1_1_rules(ks, kestrel, net, clock, ledger, wallet):
    feed = await ks.catalog_changes(kestrel.version)
    assert (feed.from_version, feed.to_version, feed.events, feed.has_more) == (kestrel.version, kestrel.version, [], False)
    assert feed.oldest_retained_version == 1
    vendor = seed_outdoor(FakeVendor("kestrel-outdoor", clock=clock, ledger=ledger, retention=10))
    session = await open_session(vendor, net, clock, wallet)
    for i in range(12):
        vendor.update_price("KST-HL-001", f"{20 + i}.00")
    feed = await session.catalog_changes(2)
    assert feed.resync_required and feed.oldest_retained_version == vendor.version - 9 and feed.events == []

    with pytest.raises(VendorToolError) as exc:
        await session.catalog_changes(vendor.version + 1)
    assert exc.value.code == "invalid_request"


async def test_vendor_catalog_going_backwards_forces_a_resync(mirror, ks, kestrel):
    """since_version > current_version → invalid_request (PLAN §4.8) → the mirror rebuilds."""
    await mirror.full_sync(ks, "kestrel-outdoor")
    mirror._db.execute("UPDATE mirror_meta SET catalog_version = 999")  # e.g. vendor restored from a backup
    result = await mirror.delta_sync(ks, "kestrel-outdoor")
    assert result.mode == "resync" and result.from_version == 999 and result.to_version == kestrel.version
    assert mirror.digest("kestrel-outdoor") == kestrel.digest()


async def test_delta_sync_on_a_never_synced_vendor_does_a_full_sync(mirror, ks, kestrel):
    result = await mirror.delta_sync(ks, "kestrel-outdoor")
    assert result.mode == "full" and mirror.digest("kestrel-outdoor") == kestrel.digest()


async def test_feed_that_does_not_advance_is_an_error(mirror, ks):
    await mirror.full_sync(ks, "kestrel-outdoor")

    class Stuck:
        async def catalog_changes(self, since_version, *, limit=500):
            return m.ChangeFeed(from_version=since_version, to_version=since_version, current_version=since_version + 5,
                                events=[], has_more=True)

    with pytest.raises(MirrorError, match="did not advance"):
        await mirror.delta_sync(Stuck(), "kestrel-outdoor")


async def test_successor_resolution_across_two_hops(mirror, ks, kestrel):
    kestrel.add("KST-JKT-010", "Storm Shell Gen 2", "199.00", category="jackets", family="storm-shell")
    kestrel.add("KST-JKT-011", "Storm Shell Gen 3", "209.00", category="jackets", family="storm-shell")
    kestrel.deprecate("KST-JKT-001", replaced_by="KST-JKT-010")
    kestrel.discontinue("KST-JKT-010", replaced_by="KST-JKT-011")
    await mirror.full_sync(ks, "kestrel-outdoor")

    res = mirror.resolve_successor("kestrel-outdoor", "KST-JKT-001")
    assert res.found and res.replaced and res.product.sku == "KST-JKT-011"
    assert res.chain == ["KST-JKT-001", "KST-JKT-010", "KST-JKT-011"] and res.hops == 2
    assert res.reason == "replaced by KST-JKT-011"

    itself = mirror.resolve_successor("kestrel-outdoor", "KST-JKT-001", prefer_active=False)
    assert itself.product.sku == "KST-JKT-001" and not itself.replaced  # deprecated is still purchasable

    active = mirror.resolve_successor("kestrel-outdoor", "kst-bt-001")
    assert active.product.sku == "KST-BT-001" and active.hops == 0 and active.reason == "purchasable"


async def test_successor_resolution_dead_ends(mirror, ks, kestrel, clock):
    kestrel.discontinue("KST-BT-001")
    kestrel.deprecate("KST-JKT-002", sunset_at="2027-01-20T00:00:00Z")
    await mirror.full_sync(ks, "kestrel-outdoor")

    gone = mirror.resolve_successor("kestrel-outdoor", "KST-BT-001")
    assert not gone.found and gone.reason == "KST-BT-001 is discontinued without a successor"
    assert not mirror.resolve_successor("kestrel-outdoor", "NOPE-1").found

    dep = mirror.resolve_successor("kestrel-outdoor", "KST-JKT-002")
    assert dep.product.sku == "KST-JKT-002"  # deprecated, no successor, before sunset
    clock.advance(days=10)  # past the sunset
    assert not mirror.resolve_successor("kestrel-outdoor", "KST-JKT-002").found


async def test_successor_resolution_stops_after_max_hops(mirror, ks, kestrel):
    skus = [f"KST-CHAIN-{i}" for i in range(8)]
    for sku in skus:
        kestrel.add(sku, sku, "10.00", category="misc")
    for a, b in reversed(list(zip(skus, skus[1:]))):
        kestrel.discontinue(a, replaced_by=b)
    await mirror.full_sync(ks, "kestrel-outdoor")
    res = mirror.resolve_successor("kestrel-outdoor", "KST-CHAIN-0", max_hops=5)
    assert not res.found and "within 5 hops" in res.reason
    assert mirror.resolve_successor("kestrel-outdoor", "KST-CHAIN-0", max_hops=7).product.sku == "KST-CHAIN-7"


async def test_alternatives_prefer_same_family_then_closest_price(mirror, ks, kestrel):
    kestrel.add("KST-JKT-020", "Storm Shell Lite", "159.00", category="jackets", family="storm-shell")
    kestrel.discontinue("KST-JKT-001")
    await mirror.full_sync(ks, "kestrel-outdoor")
    alts = [p.sku for p in mirror.alternatives("kestrel-outdoor", "KST-JKT-001")]
    assert alts == ["KST-JKT-020", "KST-JKT-002", "KST-JKT-003"]
    assert mirror.alternatives("kestrel-outdoor", "NOPE-1") == []


async def test_mirrors_of_two_vendors_are_independent(mirror, ks, kestrel, voltline, net, clock, wallet):
    vs = await open_session(voltline, net, clock, wallet)
    await mirror.full_sync(ks, "kestrel-outdoor")
    await mirror.full_sync(vs, "voltline-components")
    assert mirror.count("kestrel-outdoor") == 6 and mirror.count("voltline-components") == 3
    assert mirror.digest("voltline-components") == voltline.digest()
    assert mirror.skus("voltline-components") == ["VLT-PB-10K", "VLT-PB-20K", "VLT-RES-10K"]


def test_mirror_persists_to_a_file(tmp_path, clock):
    path = str(tmp_path / "mirror.db")
    first = CatalogMirror(path, clock=clock)
    first._db.execute("INSERT INTO mirror_meta (vendor_id, catalog_version, digest, synced_at) VALUES ('v', 3, 'd', 't')")
    first.close()
    again = CatalogMirror(path, clock=clock)
    assert again.version("v") == 3
    again.close()
