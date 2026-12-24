"""Dev stack (``ashre up``): the plan (ports, environments, commands), persisted secrets, reset, and the
``uvicorn --factory`` app factories — without starting processes. A ``live`` test starts it for real."""

from __future__ import annotations

import json
import os
import stat

import httpx
import pytest

from ashre import devstack
from ashre.protocol.crypto import KeyPair


@pytest.fixture
def plan(tmp_path):
    secrets = devstack.load_secrets(tmp_path)
    secrets.psp_secrets = {"kestrel-outdoor": "sk_kestrel_test", "voltline-components": "sk_voltline_test"}
    return devstack.build_plan(tmp_path, stack_secrets=secrets), secrets


def test_plan_has_every_service_on_its_port_in_start_order(plan):
    p, _ = plan
    assert [s.name for s in p.services] == ["psp", "registry", "kestrel-outdoor", "voltline-components", "operator",
                                            "demo-shop", "console"]
    assert {s.name: s.port for s in p.services} == {"psp": 8101, "registry": 8100, "kestrel-outdoor": 8201,
                                                   "voltline-components": 8202, "operator": 8300, "demo-shop": 8400,
                                                   "console": 8000}
    assert p.urls["console"] == "http://127.0.0.1:8000"
    assert p.service("console").health_url == "http://127.0.0.1:8000/api/healthz"
    assert p.service("registry").health_url == "http://127.0.0.1:8100/healthz"


def test_commands_are_uvicorn_factories_on_real_sockets(plan):
    p, _ = plan
    factories = {s.name: s.factory for s in p.services}
    assert factories == {
        "psp": "ashre.devstack:psp_app_from_env", "registry": "ashre.devstack:registry_app_from_env",
        "kestrel-outdoor": "ashre.devstack:vendor_app_from_env", "voltline-components": "ashre.devstack:vendor_app_from_env",
        "operator": "ashre.devstack:operator_app_from_env", "demo-shop": "ashre.onboard.demo_shop:create_app_from_env",
        "console": "ashre.console.app:create_app_from_env",
    }
    cmd = p.service("kestrel-outdoor").command("python3")
    assert cmd[:5] == ["python3", "-m", "uvicorn", "--factory", "ashre.devstack:vendor_app_from_env"]
    assert cmd[cmd.index("--port") + 1] == "8201" and cmd[cmd.index("--host") + 1] == "127.0.0.1"


def test_vendor_env_carries_psp_secret_signing_seed_dev_mode_and_private_callbacks(plan, tmp_path):
    p, secrets = plan
    env = p.service("voltline-components").env
    assert env["VENDOR"] == "voltline-components" and env["BASE_URL"] == "http://127.0.0.1:8202"
    assert env["PSP_URL"] == "http://127.0.0.1:8101" and env["PSP_SECRET_KEY"] == "sk_voltline_test"
    assert env["SIGNING_SEED"] == secrets.signing_seeds["voltline-components"]
    assert env["ASHRE_DEV_MODE"] == "1" and env["ALLOW_PRIVATE_CALLBACKS"] == "1"
    assert env["ASHRE_ADMIN_KEY"] == secrets.vendor_admin_key
    assert env["DB_PATH"] == str((tmp_path / "voltline-components.db").resolve())
    assert p.service("kestrel-outdoor").env["SIGNING_SEED"] != env["SIGNING_SEED"]


def test_registry_and_psp_env(plan, tmp_path):
    p, secrets = plan
    reg = p.service("registry").env
    assert reg["ASHRE_ALLOW_PRIVATE_URLS"] == "1" and reg["ASHRE_ALLOW_DEV_KEYS"] == "1"
    assert reg["ASHRE_REGISTRY_DB"].endswith("registry.db")
    psp = p.service("psp").env
    assert psp["ASHRE_PSP_ADMIN_KEY"] == secrets.psp_admin_key and psp["ASHRE_PSP_DB"].endswith("psp.db")
    # the PSP admin key goes to the PSP only; account secrets only to their own vendor
    for s in p.services:
        if s.name != "psp":
            assert secrets.psp_admin_key not in json.dumps(s.env)
    assert "sk_kestrel_test" not in json.dumps(p.service("voltline-components").env)
    assert "sk_kestrel_test" not in json.dumps(p.service("console").env)


def test_console_env_points_at_the_stack_and_holds_admin_keys_server_side(plan):
    p, secrets = plan
    env = p.service("console").env
    assert env["ASHRE_REGISTRY_URL"] == "http://127.0.0.1:8100" and env["ASHRE_PSP_URL"] == "http://127.0.0.1:8101"
    assert env["ASHRE_CONSOLE_URL"] == "http://127.0.0.1:8000" and env["ASHRE_ALLOW_PRIVATE_URLS"] == "1"
    merchants = json.loads(env["ASHRE_MERCHANTS"])
    assert merchants == {
        "kestrel-outdoor": {"origin": "http://127.0.0.1:8201", "admin_key": secrets.vendor_admin_key},
        "voltline-components": {"origin": "http://127.0.0.1:8202", "admin_key": secrets.vendor_admin_key},
    }
    from ashre.console import ConsoleConfig

    config = ConsoleConfig.from_env(env)
    assert config.callback_url == "http://127.0.0.1:8000/api/callbacks/orders"
    assert set(config.merchants) == {"kestrel-outdoor", "voltline-components"} and config.allow_private_urls


def test_alternate_ports_and_host(tmp_path):
    p = devstack.build_plan(tmp_path, host="0.0.0.0", ports={"console": 9000, "registry": 9100})
    assert p.service("console").url == "http://0.0.0.0:9000"
    assert json.loads(p.service("console").env["ASHRE_MERCHANTS"])["kestrel-outdoor"]["origin"] == "http://0.0.0.0:8201"
    assert p.service("console").env["ASHRE_REGISTRY_URL"] == "http://0.0.0.0:9100"


def test_secrets_are_persisted_private_and_stable(tmp_path):
    first = devstack.load_secrets(tmp_path)
    second = devstack.load_secrets(tmp_path)
    assert first.vendor_admin_key == second.vendor_admin_key and first.signing_seeds == second.signing_seeds
    for name in ("vendor-admin.key", "psp-admin.key", "kestrel-outdoor.seed", "voltline-components.seed"):
        mode = stat.S_IMODE(os.stat(tmp_path / "keys" / name).st_mode)
        assert mode == 0o600, (name, oct(mode))
    seed_key = KeyPair.from_seed_b64(first.signing_seeds["kestrel-outdoor"], "kestrel-outdoor")
    assert seed_key.kid != KeyPair.deterministic("kestrel-outdoor").kid  # never the derivable dev key
    assert "vendor_admin_key" not in repr(first) and first.vendor_admin_key not in repr(first)
    plan = devstack.build_plan(tmp_path, stack_secrets=first)
    assert first.vendor_admin_key not in repr(plan.services)


def test_reset_wipes_the_var_directory(tmp_path):
    var = tmp_path / "var"
    devstack.load_secrets(var)
    (var / "psp.db").write_text("x")
    assert devstack.reset(var) is True and not var.exists()
    assert devstack.reset(var) is False


def test_factories_build_the_apps_from_the_plan_environment(plan, tmp_path, monkeypatch):
    p, secrets = plan
    for name in ("psp", "registry", "kestrel-outdoor"):
        for key, value in p.service(name).env.items():
            monkeypatch.setenv(key, value)
    psp = devstack.psp_app_from_env()
    registry = devstack.registry_app_from_env()
    assert registry.state.allow_private_urls is True and registry.state.allow_dev_keys is True
    assert registry.state.registry_id == devstack.REGISTRY_ID
    vendor = devstack.vendor_app_from_env()
    service = vendor.state.service
    expected = KeyPair.from_seed_b64(secrets.signing_seeds["kestrel-outdoor"], "kestrel-outdoor")
    manifest = service.manifest()
    assert manifest.public_key.kid == expected.kid
    assert manifest.mcp_endpoint == "http://127.0.0.1:8201/mcp"
    assert service.config.allow_private_callbacks is True
    for app in (psp, registry):
        app.state.store.close()


def test_vendor_factory_refuses_to_start_without_a_key_outside_dev_mode(plan, monkeypatch):
    p, _ = plan
    for key, value in p.service("kestrel-outdoor").env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("SIGNING_SEED")
    monkeypatch.setenv("ASHRE_DEV_MODE", "0")
    with pytest.raises(RuntimeError, match="SIGNING_SEED"):
        devstack.vendor_app_from_env()


@pytest.mark.live
def test_live_dev_stack_starts_registers_verifies_and_stops(tmp_path):
    ports = {"console": 18000, "registry": 18100, "psp": 18101, "kestrel-outdoor": 18201, "voltline-components": 18202}
    lines: list[str] = []
    stack = devstack.up(tmp_path / "var", ports=ports, out=lines.append, block=False)
    try:
        assert stack.running()
        vendors = httpx.get("http://127.0.0.1:18000/api/registry/vendors", timeout=10).json()["vendors"]
        assert {v["record"]["vendor_id"]: v["record"]["status"] for v in vendors} == {
            "kestrel-outdoor": "verified", "voltline-components": "verified"}
        assert any("dev stack is up" in line for line in lines)
    finally:
        stack.stop()
    assert not stack.running()


def test_operator_hosts_each_shop_on_its_own_localhost_origin(plan, tmp_path):
    p, _ = plan
    env = p.service("operator").env
    assert env["ASHRE_OPERATOR_ORIGIN"] == "http://{vendor_id}.shops.localhost:8300"
    assert env["ASHRE_REGISTRY_URL"] == "http://127.0.0.1:8100" and env["ASHRE_ALLOW_PRIVATE_URLS"] == "1"
    assert env["ASHRE_OPERATOR_DIR"] == str((tmp_path / "operator").resolve())
    assert p.service("demo-shop").env == {"DEMO_SHOP_URL": "http://127.0.0.1:8400", "DEMO_SHOP_PLATFORM": "shopify"}
