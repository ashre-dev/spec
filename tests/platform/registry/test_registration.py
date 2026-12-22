"""Registry v2 (M4): registration, key binding, updates, reads."""

from ashre.testing import test_keypair

from .conftest import assert_error


async def test_healthz_reports_vendor_count(env, kestrel):
    assert (await env.get("/healthz")).json()["vendors"] == 0
    await env.register(kestrel)
    body = (await env.get("/healthz")).json()
    assert body["status"] == "ok" and body["service"] == "ashre-registry" and body["vendors"] == 1


async def test_register_new_vendor_is_pending(env, kestrel):
    r = await env.register(kestrel)
    assert r.status_code == 201
    rec = r.json()
    assert rec["vendor_id"] == "kestrel-outdoor" and rec["status"] == "pending" and rec["verified"] is False
    assert rec["registered_at"] == rec["updated_at"] == "2027-01-15T10:00:00.000Z"
    assert rec["verified_at"] is None and rec["verification_error"] is None
    assert rec["health"] is None and rec["catalog"] is None  # nothing observed yet
    assert rec["manifest"]["public_key"] == kestrel.key.public_jwk()
    assert (await env.get("/v2/vendors/kestrel-outdoor")).json() == rec


async def test_registration_ignores_caller_supplied_verified_flag(env, kestrel):
    r = await env.register(kestrel, verified=True)
    assert r.json()["verified"] is False and r.json()["status"] == "pending"
    assert r.json()["manifest"]["verified"] is False
    assert_error(await env.get("/v2/vendors/kestrel-outdoor/keys"), 404, "not_found")


async def test_reregister_with_different_public_key_is_conflict(env, kestrel):
    await env.register(kestrel)
    other = test_keypair("kestrel-outdoor", "attacker")
    err = assert_error(await env.register(kestrel, public_key=other.public_jwk()), 409, "conflict")
    assert err["details"]["registered_kid"] == kestrel.key.kid
    assert (await env.get("/v2/vendors/kestrel-outdoor")).json()["manifest"]["public_key"] == kestrel.key.public_jwk()


async def test_reregister_different_key_is_conflict_even_when_verified(env, kestrel):
    await env.onboard(kestrel)
    other = test_keypair("kestrel-outdoor", "attacker")
    assert_error(await env.register(kestrel, public_key=other.public_jwk()), 409, "conflict")
    assert (await env.get("/v2/vendors/kestrel-outdoor")).json()["status"] == "verified"


async def test_same_key_update_replaces_manifest(env, kestrel, clock):
    await env.register(kestrel)
    clock.advance(60)
    r = await env.register(kestrel, description="Now with ski gear.")
    assert r.status_code == 200
    rec = r.json()
    assert rec["manifest"]["description"] == "Now with ski gear." and rec["status"] == "pending"
    assert rec["registered_at"] == "2027-01-15T10:00:00.000Z" and rec["updated_at"] == "2027-01-15T10:01:00.000Z"


async def test_same_key_endpoint_change_returns_verified_vendor_to_pending(env, kestrel):
    await env.onboard(kestrel)
    r = await env.register(kestrel, mcp_endpoint="http://kestrel-outdoor.test/mcp/v2")
    assert r.status_code == 200
    rec = r.json()
    assert rec["status"] == "pending" and rec["verified"] is False and rec["verified_at"] is None
    assert rec["manifest"]["mcp_endpoint"] == "http://kestrel-outdoor.test/mcp/v2"
    assert_error(await env.get("/v2/vendors/kestrel-outdoor/keys"), 404, "not_found")


async def test_same_key_content_change_returns_verified_vendor_to_pending(env, kestrel):
    await env.onboard(kestrel)
    rec = (await env.register(kestrel, name="Totally Legit Discounts")).json()
    assert rec["status"] == "pending" and rec["verified"] is False


async def test_identical_reregister_keeps_verified_status(env, kestrel, clock):
    verified = await env.onboard(kestrel)
    clock.advance(60)
    rec = (await env.register(kestrel)).json()
    assert rec["status"] == "verified" and rec["verified_at"] == verified["verified_at"]
    assert rec["updated_at"] == verified["updated_at"]


async def test_catalog_only_update_keeps_verified_status(env, kestrel, clock):
    await env.onboard(kestrel)
    kestrel.catalog_version = 9
    clock.advance(60)
    rec = (await env.register(kestrel)).json()
    assert rec["status"] == "verified" and rec["manifest"]["catalog"]["version"] == 9
    assert rec["updated_at"] == "2027-01-15T10:01:00.000Z"


async def test_failed_vendor_reregistering_changed_manifest_is_pending_again(env, kestrel):
    await env.register(kestrel)
    kestrel.well_known_status = 500
    assert (await env.verify("kestrel-outdoor")).status_code == 422
    rec = (await env.register(kestrel, description="fixed")).json()
    assert rec["status"] == "pending" and rec["verification_error"] is None


async def test_register_rejects_invalid_manifests(env, kestrel):
    for overrides in ({"vendor_id": "Kestrel_Outdoor"}, {"categories": []}, {"mcp_endpoint": "ftp://x/mcp"},
                      {"schema_version": "0.1.0"}, {"currency": "SEK"}):
        body = kestrel.manifest(**overrides)
        assert_error(await env.post("/v2/vendors", json=body), 400, "invalid_request")
    body = kestrel.manifest()
    del body["public_key"]
    assert_error(await env.post("/v2/vendors", json=body), 400, "invalid_request")


async def test_register_rejects_kid_that_does_not_bind_key_material(env, kestrel):
    jwk = dict(kestrel.key.public_jwk(), kid="kestrel-outdoor#0000000000000000")
    err = assert_error(await env.register(kestrel, public_key=jwk), 400, "invalid_request")
    assert "public_key" in err["message"]
    assert_error(await env.get("/v2/vendors/kestrel-outdoor"), 404, "not_found")


async def test_register_rejects_key_owned_by_another_vendor(env, kestrel):
    stolen = test_keypair("voltline-components").public_jwk()
    assert_error(await env.register(kestrel, public_key=stolen), 400, "invalid_request")


async def test_unknown_vendor_reads_are_404(env):
    for path in ("/v2/vendors/nobody", "/v2/vendors/nobody/keys", "/v2/vendors/nobody/health"):
        assert_error(await env.get(path), 404, "not_found")
    for path in ("/v2/vendors/nobody/verify", "/v2/vendors/nobody/refresh"):
        assert_error(await env.post(path), 404, "not_found")


async def test_registry_state_persists_in_sqlite_file(tmp_path, clock, kestrel):
    from ashre.registry import create_registry_app
    from ashre.testing import routed_client

    db = str(tmp_path / "var" / "registry.db")
    http, transport = routed_client({kestrel.origin: kestrel.app})
    app = create_registry_app(db, clock=clock, http_client=http)
    transport.mount("http://reg.test", app)
    await http.post("http://reg.test/v2/vendors", json=kestrel.manifest())
    assert (await http.post("http://reg.test/v2/vendors/kestrel-outdoor/verify")).status_code == 200
    app.state.store.close()

    reopened = create_registry_app(db, clock=clock, http_client=http)
    transport.mount("http://reg.test", reopened)
    rec = (await http.get("http://reg.test/v2/vendors/kestrel-outdoor")).json()
    assert rec["status"] == "verified" and rec["catalog"]["product_count"] == 120
    await http.aclose()
    reopened.state.store.close()
