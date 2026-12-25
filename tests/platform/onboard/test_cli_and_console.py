"""``ashre onboard`` against the operator API, operator restarts, and shop links in the console view."""

from __future__ import annotations

import pytest

from ashre.cli import build_parser, run_onboard
from ashre.console.views import clean_shop_links
from ashre.onboard.app import create_operator_app
from ashre.onboard.demo_shop import create_demo_shop
from ashre.onboard.operator import Operator
from ashre.protocol.clock import FrozenClock
from ashre.stack import InProcessStack

SHOP = "http://kuura.test"
API = "http://operator.test"


@pytest.fixture
async def world(tmp_path):
    stack = await InProcessStack.start(clock=FrozenClock(), vendors=[])
    shop_app = create_demo_shop(SHOP, "shopify")
    stack.mount(SHOP, shop_app)
    operator = Operator(http=stack.http, registry_url=stack.registry_url, mount=stack.mount, clock=stack.clock,
                        db_dir=str(tmp_path), state_path=str(tmp_path / "tenants.json"))
    stack.mount(API, create_operator_app(operator))
    yield stack, shop_app, operator, tmp_path
    await stack.aclose()


async def test_cli_onboard_reports_awaiting_proof_then_live(world):
    stack, shop_app, _, _ = world
    lines: list[str] = []
    first = await run_onboard(SHOP, operator=API, ships_to=["FI", "SE"], out=lines.append, http=stack.http)
    assert first["status"] == "awaiting_proof"
    text = "\n".join(lines)
    assert "17 products in 7 categories (1 skipped)" in text and "skipped 70111" in text
    assert '<meta name="ashre-vendor" content="kuura-knitwear">' in text and "DNS TXT _ashre.kuura.test" in text

    resp = await stack.http.post(f"{SHOP}/admin/declare/kuura-knitwear")  # the merchant pastes the tag
    assert resp.json() == {"declared": ["kuura-knitwear"]}
    lines.clear()
    again = await run_onboard(SHOP, operator=API, ships_to=["FI"], out=lines.append, http=stack.http)
    assert again["status"] == "live"
    assert "Already hosted as kuura-knitwear" in lines[1] and lines[-1].startswith("  ✓ Live")


def test_cli_parses_delivery_countries():
    args = build_parser().parse_args(["onboard", "http://127.0.0.1:8400", "--ships-to", "fi, se,EE", "--wait", "30"])
    assert args.ships_to == ["FI", "SE", "EE"] and args.wait == 30.0 and args.operator == "http://127.0.0.1:8300"


async def test_the_operator_restores_hosted_shops_after_a_restart(world):
    stack, shop_app, operator, tmp_path = world
    shop_app.state.shop.declare("kuura-knitwear")
    result = await operator.onboard(SHOP, ships_to=["FI"])
    assert result.status == "live"
    assert oct((tmp_path / "tenants.json").stat().st_mode & 0o777) == "0o600"  # holds signing seeds

    mounted: dict[str, object] = {}
    restarted = Operator(http=stack.http, registry_url=stack.registry_url, mount=lambda o, a: mounted.update({o: a}),
                         clock=stack.clock, db_dir=str(tmp_path), state_path=str(tmp_path / "tenants.json"))
    assert restarted.restore() == 1
    tenant = restarted.tenants["kuura-knitwear"]
    assert tenant.status == "live" and tenant.catalog.product_count() == 17  # from its database, not re-imported
    assert tenant.keypair.seed_b64 == operator.export_key("kuura-knitwear")
    assert list(mounted) == ["http://kuura-knitwear.shops.test"]


def test_console_keeps_only_known_fields_and_http_links():
    links = clean_shop_links([
        {"vendor_id": "k", "name": "Socks", "url": "https://shop.example/p/socks", "price": "24.00", "evil": "<script>"},
        {"vendor_id": "k", "name": "Bad", "url": "javascript:alert(1)"},
        "not a dict",
    ])
    assert [link["name"] for link in links] == ["Socks"] and "evil" not in links[0]
