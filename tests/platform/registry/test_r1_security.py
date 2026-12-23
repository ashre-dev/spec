"""Registry hardening from review R1: outbound URL policy (R1-11), demotion rules (R1-12), dev keys (R1-13)."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from ashre.protocol.crypto import KeyPair
from ashre.registry import create_registry_app
from ashre.testing import routed_client

from .conftest import REGISTRY, Env, assert_error
from .fake_vendor import FakeVendor

PUBLIC_IP = "93.184.216.34"


class FakeDns:
    """Deterministic resolver for the URL policy: no real DNS in tests."""

    def __init__(self) -> None:
        self.table: dict[str, list[str]] = {}
        self.failing: set[str] = set()
        self.lookups: list[str] = []

    def __call__(self, host: str, port: int) -> list[str]:
        self.lookups.append(host)
        if host in self.failing or host not in self.table:
            raise OSError(f"cannot resolve {host}")
        return self.table[host]


class Recorder:
    """An ASGI app that records every request (to prove the registry never contacted it)."""

    def __init__(self) -> None:
        self.paths: list[str] = []

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return
        self.paths.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b"{}"})


@pytest.fixture
async def strict(clock):
    """A production-like registry: private URLs and dev keys refused; DNS faked."""
    http, transport = routed_client()
    dns = FakeDns()
    app = create_registry_app(clock=clock, http_client=http, url_resolver=dns)
    transport.mount(REGISTRY, app)
    env = Env(http=http, transport=transport, app=app, clock=clock)
    env.dns = dns  # type: ignore[attr-defined]
    yield env
    await http.aclose()
    app.state.store.close()


def public_vendor(env, vendor_id: str = "kestrel-outdoor") -> FakeVendor:
    vendor = env.vendor(vendor_id, name="Kestrel Outdoor Co.", categories=["jackets"])
    env.dns.table[f"{vendor_id}.test"] = [PUBLIC_IP]
    return vendor


# ---------------------------------------------------------------- R1-11: outbound URL policy


async def test_public_vendor_verifies_under_strict_policy(strict):
    vendor = public_vendor(strict)
    rec = await strict.onboard(vendor)
    assert rec["status"] == "verified"
    assert "kestrel-outdoor.test" in strict.dns.lookups
    assert (await strict.get("/v2/vendors/kestrel-outdoor/health")).json()["status"] == "healthy"


@pytest.mark.parametrize("origin", [
    "http://127.0.0.1:8201",          # loopback literal
    "http://localhost:8201",          # localhost name
    "http://2130706433",              # 127.0.0.1 as an integer (resolver shorthand)
    "http://10.0.0.7",                # private literal
    "http://169.254.169.254",         # link-local / cloud metadata
])
async def test_private_vendor_urls_are_never_requested(strict, origin):
    target = Recorder()
    strict.transport.mount(origin, target)
    vendor = FakeVendor("probe-ssrf", origin, strict.clock)
    assert (await strict.register(vendor)).status_code == 201
    err = assert_error(await strict.verify("probe-ssrf"), 422, "verification_failed")
    assert err["details"]["reason"] == "unsafe_url"
    health = (await strict.get("/v2/vendors/probe-ssrf/health")).json()
    assert health["status"] == "unreachable" and health["detail"].startswith("unsafe_url")
    refreshed = (await strict.post("/v2/vendors/probe-ssrf/refresh")).json()
    assert refreshed["refresh"]["well_known"]["error"].startswith("unsafe_url")
    assert target.paths == []  # the registry never sent a single request there


async def test_host_resolving_to_a_private_address_is_refused(strict):
    target = Recorder()
    strict.transport.mount("http://internal.test", target)
    strict.dns.table["internal.test"] = [PUBLIC_IP, "10.1.2.3"]  # any private address taints the host
    vendor = FakeVendor("sneaky", "http://internal.test", strict.clock)
    await strict.register(vendor)
    err = assert_error(await strict.verify("sneaky"), 422, "verification_failed")
    assert err["details"]["reason"] == "unsafe_url" and "10.1.2.3" in err["details"]["verification_error"]
    assert target.paths == []


async def test_unresolvable_host_fails_verification_of_a_new_vendor(strict):
    vendor = strict.vendor("ghost-vendor")  # not in the fake DNS
    await strict.register(vendor)
    err = assert_error(await strict.verify("ghost-vendor"), 422, "verification_failed")
    assert err["details"]["reason"] == "unsafe_url"
    assert (await strict.get("/v2/vendors/ghost-vendor")).json()["status"] == "failed"


async def test_redirects_are_never_followed(env, kestrel):
    attacker = FastAPI()

    @attacker.get("/.well-known/ashre.json")
    async def redirect():
        return RedirectResponse(f"{kestrel.origin}/.well-known/ashre.json", status_code=302)

    env.transport.mount("http://redirector.test", attacker)
    await env.register(kestrel, mcp_endpoint="http://redirector.test/mcp")
    err = assert_error(await env.verify("kestrel-outdoor"), 422, "verification_failed")
    assert err["details"]["reason"] == "well_known_http_error" and "302" in err["details"]["verification_error"]


def test_http_client_that_follows_redirects_is_refused(clock):
    with pytest.raises(ValueError):
        create_registry_app(clock=clock, http_client=httpx.AsyncClient(follow_redirects=True))


# ---------------------------------------------------------------- R1-12: only identity or signature demotes


async def assert_still_verified(env, vendor_id, reason):
    rec = (await env.get(f"/v2/vendors/{vendor_id}")).json()
    assert rec["status"] == "verified" and rec["verified"] is True and rec["verified_at"] is not None
    assert rec["verification_error"].startswith(f"{reason}: ")
    assert (await env.get(f"/v2/vendors/{vendor_id}/keys")).status_code == 200
    verified = (await env.get("/v2/vendors", params={"verified": "true"})).json()
    assert vendor_id in [v["vendor_id"] for v in verified["vendors"]]
    return rec


async def transient_failure(env, vendor_id, reason):
    err = assert_error(await env.verify(vendor_id), 422, "verification_failed")
    assert err["details"]["reason"] == reason and err["details"]["demoted"] is False
    return await assert_still_verified(env, vendor_id, reason)


async def test_vendor_restart_during_verify_does_not_demote(env, kestrel):
    """R1-12 probe P8: the vendor goes away between the well-known fetch and the challenge."""
    verified = await env.onboard(kestrel)
    kestrel.after_well_known = lambda: env.transport.unmount(kestrel.origin)
    rec = await transient_failure(env, "kestrel-outdoor", "challenge_unreachable")
    assert rec["verified_at"] == verified["verified_at"]
    assert rec["health"]["status"] == "unreachable"
    # the vendor comes back: the next verify succeeds and clears the error
    kestrel.after_well_known = None
    env.transport.mount(kestrel.origin, kestrel.app)
    rec = (await env.verify("kestrel-outdoor")).json()
    assert rec["status"] == "verified" and rec["verification_error"] is None


async def test_unreachable_verified_vendor_is_not_demoted(env, kestrel):
    await env.onboard(kestrel)
    env.transport.unmount(kestrel.origin)
    await transient_failure(env, "kestrel-outdoor", "well_known_unreachable")


async def test_timeout_during_verify_does_not_demote(env, kestrel):
    await env.onboard(kestrel)

    async def hangs(scope, receive, send):
        raise httpx.ReadTimeout("timed out")

    env.transport.mount(kestrel.origin, hangs)
    await transient_failure(env, "kestrel-outdoor", "well_known_unreachable")


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_5xx_during_verify_does_not_demote(env, kestrel, status):
    await env.onboard(kestrel)
    kestrel.well_known_status = status
    rec = await transient_failure(env, "kestrel-outdoor", "well_known_http_error")
    assert rec["health"]["status"] == "degraded"


async def test_challenge_5xx_or_garbage_does_not_demote(env, kestrel):
    await env.onboard(kestrel)
    kestrel.well_known_raw = b"<html>maintenance</html>"
    await transient_failure(env, "kestrel-outdoor", "well_known_invalid")
    kestrel.well_known_raw = None
    kestrel.signed_at_offset = 3600  # vendor clock drift: not an identity problem
    await transient_failure(env, "kestrel-outdoor", "challenge_stale")


async def test_dns_failure_of_verified_vendor_does_not_demote(strict):
    vendor = public_vendor(strict)
    await strict.onboard(vendor)
    strict.dns.failing.add("kestrel-outdoor.test")
    await transient_failure(strict, "kestrel-outdoor", "unsafe_url")
    strict.dns.failing.clear()
    assert (await strict.verify("kestrel-outdoor")).json()["verification_error"] is None


@pytest.mark.parametrize("break_it,reason", [
    # rogue signer while the well-known still publishes the registered key
    (lambda v: setattr(v, "signing_key", KeyPair.deterministic(v.vendor_id, "rogue")), "challenge_signature_invalid"),
    (lambda v: setattr(v, "sign_challenge", False), "challenge_signature_invalid"),
    (lambda v: setattr(v, "challenge_patch", {"mcp_endpoint": "http://elsewhere.test/mcp"}),
     "challenge_endpoint_mismatch"),
    (lambda v: v.rotate_key(), "well_known_key_mismatch"),
])
async def test_identity_mismatch_or_bad_signature_demotes(env, kestrel, break_it, reason):
    await env.onboard(kestrel)
    break_it(kestrel)
    err = assert_error(await env.verify("kestrel-outdoor"), 422, "verification_failed")
    assert err["details"]["reason"] == reason and err["details"]["demoted"] is True
    rec = (await env.get("/v2/vendors/kestrel-outdoor")).json()
    assert rec["status"] == "failed" and rec["verified"] is False
    assert_error(await env.get("/v2/vendors/kestrel-outdoor/keys"), 404, "not_found")


async def test_refresh_transient_failure_keeps_verified_and_clears_on_recovery(env, kestrel):
    await env.onboard(kestrel)
    kestrel.well_known_status = 503
    rec = (await env.post("/v2/vendors/kestrel-outdoor/refresh")).json()
    assert rec["status"] == "verified" and rec["verification_error"].startswith("well_known_http_error")
    kestrel.well_known_status = 200
    rec = (await env.post("/v2/vendors/kestrel-outdoor/refresh")).json()
    assert rec["status"] == "verified" and rec["verification_error"] is None


async def test_unverified_vendor_still_fails_on_transient_errors(env, kestrel):
    await env.register(kestrel)
    env.transport.unmount(kestrel.origin)
    assert_error(await env.verify("kestrel-outdoor"), 422, "verification_failed")
    assert (await env.get("/v2/vendors/kestrel-outdoor")).json()["status"] == "failed"


# ---------------------------------------------------------------- R1-13: derivable development keys


async def test_registration_refuses_the_derivable_dev_key(env):
    """R1-13 probe P10: anyone can compute KeyPair.deterministic(vendor_id), so it proves nothing."""
    vendor = env.vendor("north-gear")
    vendor.use_key(KeyPair.deterministic("north-gear"))
    err = assert_error(await env.register(vendor), 400, "invalid_request")
    assert err["details"]["reason"] == "dev_key"
    assert_error(await env.get("/v2/vendors/north-gear"), 404, "not_found")


async def test_dev_keys_are_accepted_when_explicitly_allowed(clock):
    http, transport = routed_client()
    app = create_registry_app(clock=clock, http_client=http, allow_private_urls=True, allow_dev_keys=True)
    transport.mount(REGISTRY, app)
    env = Env(http=http, transport=transport, app=app, clock=clock)
    vendor = env.vendor("north-gear")
    vendor.use_key(KeyPair.deterministic("north-gear"))
    assert (await env.onboard(vendor))["status"] == "verified"
    await http.aclose()
    app.state.store.close()


async def test_dev_key_vendor_is_demoted_once_dev_keys_are_turned_off(tmp_path, clock):
    db = str(tmp_path / "registry.db")
    http, transport = routed_client()
    dev = create_registry_app(db, clock=clock, http_client=http, allow_private_urls=True, allow_dev_keys=True)
    transport.mount(REGISTRY, dev)
    env = Env(http=http, transport=transport, app=dev, clock=clock)
    vendor = env.vendor("north-gear")
    vendor.use_key(KeyPair.deterministic("north-gear"))
    await env.onboard(vendor)
    dev.state.store.close()

    prod = create_registry_app(db, clock=clock, http_client=http, allow_private_urls=True)
    transport.mount(REGISTRY, prod)
    err = assert_error(await env.verify("north-gear"), 422, "verification_failed")
    assert err["details"]["reason"] == "dev_key" and err["details"]["demoted"] is True
    assert_error(await env.get("/v2/vendors/north-gear/keys"), 404, "not_found")
    await http.aclose()
    prod.state.store.close()


async def test_refresh_demotes_a_verified_dev_key_vendor_when_dev_keys_are_off(tmp_path, clock):
    db = str(tmp_path / "registry.db")
    http, transport = routed_client()
    dev = create_registry_app(db, clock=clock, http_client=http, allow_private_urls=True, allow_dev_keys=True)
    transport.mount(REGISTRY, dev)
    env = Env(http=http, transport=transport, app=dev, clock=clock)
    vendor = env.vendor("north-gear")
    vendor.use_key(KeyPair.deterministic("north-gear"))
    await env.onboard(vendor)
    dev.state.store.close()

    prod = create_registry_app(db, clock=clock, http_client=http, allow_private_urls=True)
    transport.mount(REGISTRY, prod)
    rec = (await env.post("/v2/vendors/north-gear/refresh")).json()
    assert rec["status"] == "failed" and rec["verification_error"].startswith("dev_key")
    await http.aclose()
    prod.state.store.close()
