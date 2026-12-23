"""Configuration, seeding, persistence across restarts, and booting reference vendors from seeds."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from ashre.payments.fake import InMemoryPaymentLedger
from ashre.protocol.crypto import KeyPair
from ashre.protocol.errors import AshreError, ErrorCode
from ashre.protocol.models import CreateQuoteParams, ProductInput
from ashre.seed.models import PolicyOverrides, SeedCatalog, ShippingPolicy, VendorProfile, VolumeTier
from ashre.testing import test_keypair
from ashre.vendor import VendorConfig, create_vendor_app

from .conftest import ACCOUNT, fixture_products, make_config, product


def build(config, clock, ledger=None, **kw):
    ledger = ledger or InMemoryPaymentLedger(clock)
    return create_vendor_app(config, clock=clock, gateway=ledger.gateway(config.payment.account_id), **kw)


def test_config_requires_an_origin_and_a_strong_admin_key():
    with pytest.raises(ValidationError):
        make_config(base_url="http://vendor.test/shop")
    with pytest.raises(ValidationError):
        make_config(admin_key="short")
    with pytest.raises(ValidationError):
        make_config(mcp_path="mcp")
    cfg = make_config(base_url="http://vendor.test/", mcp_path="/mcp/")
    assert cfg.base_url == "http://vendor.test" and cfg.mcp_endpoint == "http://vendor.test/mcp"


def test_signing_key_comes_from_the_seed_or_a_deterministic_dev_key():
    seed = KeyPair.generate("test-outdoor").seed_b64
    assert make_config(signing_seed_b64=seed).keypair().seed_b64 == seed
    dev = make_config().keypair()
    assert dev.kid == KeyPair.deterministic("test-outdoor").kid and dev.owner == "test-outdoor"


def test_app_refuses_a_key_owned_by_another_vendor(clock):
    with pytest.raises(ValueError):
        build(make_config(), clock, keypair=test_keypair("someone-else"))


def test_app_refuses_a_gateway_for_another_account(clock):
    with pytest.raises(ValueError):
        create_vendor_app(make_config(), clock=clock, gateway=InMemoryPaymentLedger(clock).gateway("acct_other"))


async def test_default_gateway_without_a_psp_reports_unavailable(clock):
    app = create_vendor_app(make_config(), clock=clock)
    with pytest.raises(AshreError) as exc:
        await app.state.service.redeem_access("pi_anything")
    assert exc.value.code == ErrorCode.UNAVAILABLE
    app.state.service.close()


async def test_psp_gateway_is_imported_lazily_when_a_psp_url_is_configured(clock):
    from ashre.protocol.models import PaymentTerms
    from ashre.vendor.service import LazyPspGateway

    cfg = make_config(payment=PaymentTerms(account_id=ACCOUNT, psp_url="http://psp.test"))
    app = create_vendor_app(cfg, clock=clock)
    gateway = app.state.service.gateway
    assert isinstance(gateway, LazyPspGateway) and gateway._inner is None  # nothing imported yet
    app.state.service.close()


def test_seed_rejects_duplicate_skus_and_foreign_currencies(clock):
    dup = fixture_products() + [product("STOVE-01", "Dup", "camping", "1.00")]
    with pytest.raises(ValueError):
        build(make_config(seed_products=dup), clock)
    usd = [ProductInput(sku="USD-0001", name="x", category="camping", price="1.00", currency="USD")]
    with pytest.raises(AshreError):
        build(make_config(seed_products=usd), clock)


async def test_store_persists_across_restarts_and_seeds_only_once(clock, tmp_path):
    db = str(tmp_path / "vendor.db")
    ledger = InMemoryPaymentLedger(clock)
    first = build(make_config(db_path=db), clock, ledger).state.service
    first.catalog.update_product("STOVE-01", {"price": "45.00"})
    first.catalog.discontinue("JKT-DOWN-01")
    first.catalog.set_stock("LAMP-01", set_to=2)
    quote = first.create_quote(CreateQuoteParams(items=[{"sku": "STOVE-01", "quantity": 1}], ships_to="FI"), "buyer-1")
    version, digest = first.catalog.version(), first.catalog.digest()
    first.close()

    second = build(make_config(db_path=db), clock, ledger).state.service
    assert second.catalog.version() == version and second.catalog.digest() == digest
    assert second.catalog.product_count() == 14  # seed not re-applied
    assert second.catalog.get_product("STOVE-01").price == "45.00"
    assert second.catalog.get_product("JKT-DOWN-01").status == "discontinued"
    assert second.catalog.get_product("LAMP-01").stock == 2
    assert second.reserve(quote["quote_id"], "buyer-1").status == "held"  # quotes survive restarts
    assert [e.version for e in second.catalog.changes(version - 2).events] == [version - 1, version]
    second.close()


def test_from_seed_maps_the_profile_policies_and_payment_methods(monkeypatch):
    profile = VendorProfile(
        vendor_id="demo-shop", name="Demo Shop", description="Seeded", categories=["camping"], ships_to=["FI"],
        account_id="acct_demo", access_price="0.07", contact_email="ops@demo.example", homepage="https://demo.example",
        payment_methods=["card", "upi"], shipping=ShippingPolicy(flat="3.00"),
        volume_discounts=[VolumeTier(min_quantity=10, percent=5)],
        policies=PolicyOverrides(quote_ttl_seconds=600, feed_retention_events=100),
    )
    catalog = SeedCatalog(profile=profile, products=[product("DEMO-0001", "Demo", "camping", "1.00", 3)])
    monkeypatch.setattr("ashre.seed.load_catalog", lambda vendor_id: catalog)
    cfg = VendorConfig.from_seed("demo-shop", "http://demo.test", admin_key="demo-admin-key",
                                 psp_url="http://psp.test")
    assert cfg.vendor_id == "demo-shop" and cfg.access_price == "0.07"
    assert cfg.payment.account_id == "acct_demo" and cfg.payment.methods == ["card", "upi"]
    assert cfg.payment.psp_url == "http://psp.test"
    assert cfg.policies.quote_ttl_seconds == 600 and cfg.policies.feed_retention_events == 100
    assert cfg.policies.reservation_ttl_seconds == 600  # default kept
    assert cfg.shipping.flat == "3.00" and cfg.volume_discounts[0].percent == 5
    assert [p.sku for p in cfg.seed_products] == ["DEMO-0001"] and cfg.mcp_endpoint == "http://demo.test/mcp"


def test_create_app_from_env_builds_a_seeded_vendor(monkeypatch, tmp_path):
    from ashre.vendor.app import create_app_from_env

    profile = VendorProfile(vendor_id="demo-shop", name="Demo Shop", description="Seeded", categories=["camping"],
                            ships_to=["FI"], account_id="acct_demo")
    catalog = SeedCatalog(profile=profile, products=[product("DEMO-0001", "Demo", "camping", "1.00", 3)])
    monkeypatch.setattr("ashre.seed.load_catalog", lambda vendor_id: catalog)
    for name, value in {"VENDOR": "demo-shop", "ASHRE_ADMIN_KEY": "env-admin-key", "PORT": "8299",
                        "DB_PATH": str(tmp_path / "var" / "demo.db"), "PSP_URL": "http://localhost:8101",
                        "ALLOW_PRIVATE_CALLBACKS": "1", "ASHRE_DEV_MODE": "1"}.items():
        monkeypatch.setenv(name, value)
    app = create_app_from_env()
    cfg = app.state.config
    assert cfg.mcp_endpoint == "http://localhost:8299/mcp" and cfg.allow_private_callbacks is True
    assert cfg.dev_mode is True
    assert cfg.payment.psp_url == "http://localhost:8101" and app.state.service.catalog.product_count() == 1
    assert (tmp_path / "var" / "demo.db").exists()
    app.state.service.close()


def _seed_or_skip(vendor_id: str):
    from ashre.seed import load_catalog

    try:
        return load_catalog(vendor_id)
    except KeyError:
        pytest.skip(f"seed dataset {vendor_id!r} is authored by the design agent and not in this worktree yet")


async def test_kestrel_boots_from_seed_with_at_least_100_skus(clock):
    _seed_or_skip("kestrel-outdoor")
    cfg = VendorConfig.from_seed("kestrel-outdoor", "http://kestrel.test", admin_key="kestrel-admin-key",
                                 dev_mode=True)
    app = build(cfg, clock)
    service = app.state.service
    stats = service.catalog.stats()
    assert stats.product_count >= 100 and stats.version == stats.product_count
    assert service.manifest().vendor_id == "kestrel-outdoor"
    service.close()


async def test_voltline_boots_from_seed(clock):
    _seed_or_skip("voltline-components")
    cfg = VendorConfig.from_seed("voltline-components", "http://voltline.test", admin_key="voltline-admin-key",
                                 dev_mode=True)
    app = build(cfg, clock)
    assert app.state.service.catalog.product_count() >= 550
    app.state.service.close()
