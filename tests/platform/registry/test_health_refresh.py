"""Registry v2 (M4): live MCP health probes and refresh of the catalog snapshot."""

from .conftest import assert_error


async def test_health_probe_healthy_is_stored(env, kestrel, clock):
    await env.register(kestrel)
    clock.advance(10)
    r = await env.get("/v2/vendors/kestrel-outdoor/health")
    assert r.status_code == 200
    report = r.json()
    assert report["status"] == "healthy" and report["detail"] is None
    assert isinstance(report["latency_ms"], float) and report["latency_ms"] >= 0
    assert report["checked_at"] == "2027-01-15T10:00:10.000Z"
    assert (await env.get("/v2/vendors/kestrel-outdoor")).json()["health"] == report


async def test_health_probe_unreachable_when_vendor_down(env, kestrel):
    await env.register(kestrel)
    env.transport.unmount(kestrel.origin)
    report = (await env.get("/v2/vendors/kestrel-outdoor/health")).json()
    assert report["status"] == "unreachable" and report["latency_ms"] is None
    assert "kestrel-outdoor.test" in report["detail"]
    assert (await env.get("/v2/vendors/kestrel-outdoor")).json()["health"]["status"] == "unreachable"


async def test_health_probe_degraded_on_non_2xx(env, kestrel):
    await env.register(kestrel)
    kestrel.mcp_status = 503
    report = (await env.get("/v2/vendors/kestrel-outdoor/health")).json()
    assert report["status"] == "degraded" and "503" in report["detail"]


async def test_health_probe_degraded_on_protocol_error(env, kestrel):
    """An endpoint that answers but is not an MCP server (a JSON 404 from the vendor app) is degraded."""
    await env.register(kestrel, mcp_endpoint="http://kestrel-outdoor.test/not-mcp")
    report = (await env.get("/v2/vendors/kestrel-outdoor/health")).json()
    assert report["status"] == "degraded"


async def test_health_moves_healthy_vendor_up_in_ranking(env, kestrel):
    other = env.vendor("alpha-outdoor", name="Alpha Outdoor", categories=["jackets"])
    await env.onboard(kestrel)
    await env.onboard(other)
    first = (await env.get("/v2/vendors")).json()["vendors"][0]["vendor_id"]
    assert first == "alpha-outdoor"  # tie on trust and health → name
    await env.get("/v2/vendors/kestrel-outdoor/health")
    first = (await env.get("/v2/vendors")).json()["vendors"][0]["vendor_id"]
    assert first == "kestrel-outdoor"


async def test_refresh_updates_catalog_snapshot_and_health(env, kestrel, clock):
    await env.onboard(kestrel)
    kestrel.catalog_version = 412
    kestrel.product_count = 130
    clock.advance(120)
    r = await env.post("/v2/vendors/kestrel-outdoor/refresh")
    assert r.status_code == 200
    rec = r.json()
    assert rec["catalog"]["version"] == 412 and rec["catalog"]["product_count"] == 130
    assert rec["manifest"]["catalog"]["version"] == 412
    assert rec["health"]["status"] == "healthy" and rec["health"]["checked_at"] == "2027-01-15T10:02:00.000Z"
    assert rec["status"] == "verified" and rec["refresh"] == {"well_known": {"status": "ok", "error": None}}
    stored = (await env.get("/v2/vendors/kestrel-outdoor")).json()
    assert stored["catalog"]["version"] == 412


async def test_refresh_of_pending_vendor_records_observed_catalog(env, kestrel):
    await env.register(kestrel)
    rec = (await env.post("/v2/vendors/kestrel-outdoor/refresh")).json()
    assert rec["status"] == "pending" and rec["catalog"]["product_count"] == 120


async def test_refresh_when_vendor_down_keeps_status_and_snapshot(env, kestrel):
    verified = await env.onboard(kestrel)
    env.transport.unmount(kestrel.origin)
    rec = (await env.post("/v2/vendors/kestrel-outdoor/refresh")).json()
    assert rec["status"] == "verified" and rec["catalog"] == verified["catalog"]
    assert rec["health"]["status"] == "unreachable"
    assert rec["refresh"]["well_known"]["status"] == "error"
    assert rec["refresh"]["well_known"]["error"].startswith("well_known_unreachable")


async def test_refresh_revokes_verification_when_origin_no_longer_serves_registered_key(env, kestrel):
    await env.onboard(kestrel)
    kestrel.rotate_key()
    rec = (await env.post("/v2/vendors/kestrel-outdoor/refresh")).json()
    assert rec["status"] == "failed" and rec["verification_error"].startswith("well_known_key_mismatch")
    assert_error(await env.get("/v2/vendors/kestrel-outdoor/keys"), 404, "not_found")
