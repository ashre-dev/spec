"""Registry v2 (M4): verification = well-known match + signed key challenge (PLAN §2.3)."""

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from ashre.protocol.crypto import verify as verify_sig
from ashre.registry import create_registry_app
from ashre.testing import test_keypair

from .conftest import assert_error


async def test_verify_success_marks_verified_with_catalog_snapshot(env, kestrel, clock):
    await env.register(kestrel)
    clock.advance(30)
    r = await env.verify("kestrel-outdoor")
    assert r.status_code == 200, r.text
    rec = r.json()
    assert rec["status"] == "verified" and rec["verified"] is True and rec["manifest"]["verified"] is True
    assert rec["verified_at"] == "2027-01-15T10:00:30.000Z" and rec["verification_error"] is None
    assert rec["catalog"]["product_count"] == 120 and rec["catalog"]["version"] == 1
    keys = (await env.get("/v2/vendors/kestrel-outdoor/keys")).json()
    assert keys == {"vendor_id": "kestrel-outdoor", "keys": [kestrel.key.public_jwk()]}


async def test_challenge_uses_fresh_registry_nonce_each_time(env, kestrel):
    await env.onboard(kestrel)
    assert (await env.verify("kestrel-outdoor")).status_code == 200
    assert len(kestrel.nonces) == 2 and kestrel.nonces[0] != kestrel.nonces[1]
    assert all(len(n) >= 16 for n in kestrel.nonces)


async def test_verification_adopts_manifest_served_by_vendor_origin(env, kestrel):
    await env.register(kestrel, description="Registered by someone else", categories=["luxury-watches"])
    rec = (await env.verify("kestrel-outdoor")).json()
    assert rec["manifest"]["description"] == kestrel.fields["description"]
    assert rec["manifest"]["categories"] == ["jackets", "footwear", "camping"]


async def verify_fails(env, vendor, reason):
    r = await env.verify(vendor.vendor_id)
    err = assert_error(r, 422, "verification_failed")
    assert err["details"]["reason"] == reason, err
    assert err["details"]["verification_error"].startswith(f"{reason}: ")
    assert err["details"]["record"]["status"] == "failed"
    rec = (await env.get(f"/v2/vendors/{vendor.vendor_id}")).json()
    assert rec["status"] == "failed" and rec["verified"] is False and rec["verified_at"] is None
    assert rec["verification_error"].startswith(f"{reason}: ")
    assert_error(await env.get(f"/v2/vendors/{vendor.vendor_id}/keys"), 404, "not_found")
    return rec


async def test_well_known_with_different_key_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.well_known_patch = {"public_key": test_keypair("kestrel-outdoor", "other").public_jwk()}
    await verify_fails(env, kestrel, "well_known_key_mismatch")


async def test_well_known_with_different_endpoint_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.well_known_patch = {"mcp_endpoint": "http://kestrel-outdoor.test/elsewhere"}
    await verify_fails(env, kestrel, "well_known_endpoint_mismatch")


async def test_well_known_with_different_vendor_id_fails(env, kestrel):
    await env.register(kestrel)
    impostor = test_keypair("kestrel-outdoor-eu")
    kestrel.well_known_patch = {"vendor_id": "kestrel-outdoor-eu", "public_key": impostor.public_jwk()}
    await verify_fails(env, kestrel, "well_known_vendor_id_mismatch")


async def test_endpoint_not_serving_registered_vendor_fails(env, kestrel):
    """Someone registers a manifest pointing at another vendor's origin with their own key."""
    attacker = test_keypair("kestrel-outdoor", "attacker")
    await env.register(kestrel, public_key=attacker.public_jwk())
    await verify_fails(env, kestrel, "well_known_key_mismatch")


async def test_challenge_signed_with_wrong_key_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.signing_key = test_keypair("kestrel-outdoor", "rogue")
    rec = await verify_fails(env, kestrel, "challenge_signature_invalid")
    assert "no trusted key" in rec["verification_error"]


async def test_challenge_with_forged_kid_fails(env, kestrel):
    """Signed by another key but claiming the registered kid."""
    await env.register(kestrel)
    rogue = test_keypair("kestrel-outdoor", "rogue")

    class Forger:
        @staticmethod
        def sign(body):
            signed = rogue.sign(body)
            signed["signature"]["kid"] = kestrel.key.kid
            return signed

    kestrel.signing_key = Forger()
    rec = await verify_fails(env, kestrel, "challenge_signature_invalid")
    assert "does not verify" in rec["verification_error"]


async def test_challenge_tampered_after_signing_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.post_sign_patch = {"signed_at": "2027-01-15T10:00:01.000Z"}
    await verify_fails(env, kestrel, "challenge_signature_invalid")


async def test_unsigned_challenge_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.sign_challenge = False
    await verify_fails(env, kestrel, "challenge_signature_invalid")


async def test_challenge_echoing_wrong_nonce_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.echo_nonce = "a-nonce-the-vendor-signed-earlier"
    await verify_fails(env, kestrel, "challenge_nonce_mismatch")


async def test_challenge_for_other_vendor_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.challenge_patch = {"vendor_id": "voltline-components"}
    await verify_fails(env, kestrel, "challenge_vendor_id_mismatch")


async def test_challenge_with_wrong_purpose_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.challenge_patch = {"purpose": "quote"}
    await verify_fails(env, kestrel, "challenge_purpose_mismatch")


@pytest.mark.parametrize("offset", [-301, 301, -3600, 86400])
async def test_stale_or_future_signed_at_fails(env, kestrel, offset):
    await env.register(kestrel)
    kestrel.signed_at_offset = offset
    await verify_fails(env, kestrel, "challenge_stale")


@pytest.mark.parametrize("offset", [-300, -299, 0, 299, 300])
async def test_signed_at_within_skew_window_passes(env, kestrel, offset):
    await env.register(kestrel)
    kestrel.signed_at_offset = offset
    assert (await env.verify("kestrel-outdoor")).status_code == 200


async def test_unreachable_vendor_fails_with_reason(env, kestrel):
    await env.register(kestrel)
    env.transport.unmount(kestrel.origin)
    rec = await verify_fails(env, kestrel, "well_known_unreachable")
    assert "ConnectError" in rec["verification_error"]


async def test_well_known_http_error_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.well_known_status = 404
    await verify_fails(env, kestrel, "well_known_http_error")


async def test_well_known_not_a_manifest_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.well_known_raw = b'{"hello": "world"}'
    await verify_fails(env, kestrel, "well_known_invalid")
    kestrel.well_known_raw = b"<html>"
    await verify_fails(env, kestrel, "well_known_invalid")


async def test_previously_verified_vendor_that_fails_reverification_loses_status(env, kestrel):
    await env.onboard(kestrel)
    kestrel.rotate_key()
    await verify_fails(env, kestrel, "well_known_key_mismatch")


async def test_reverify_after_fix_clears_error(env, kestrel):
    await env.register(kestrel)
    kestrel.echo_nonce = "stale-nonce-value-0000"
    await verify_fails(env, kestrel, "challenge_nonce_mismatch")
    kestrel.echo_nonce = None
    rec = (await env.verify("kestrel-outdoor")).json()
    assert rec["status"] == "verified" and rec["verification_error"] is None


async def test_vendor_signed_challenge_is_verifiable_offline(kestrel, clock):
    """Sanity check of the test double itself: its challenge verifies with its published key."""
    body = kestrel.signing_key.sign({"vendor_id": kestrel.vendor_id, "nonce": "n" * 32,
                                     "purpose": "ashre-registry-verification", "signed_at": "2027-01-15T10:00:00.000Z"})
    assert verify_sig(body, kestrel.key.public_jwk(), expected_owner=kestrel.vendor_id)


async def test_suspended_vendor_cannot_be_verified(env, kestrel):
    from ashre.protocol.models import VendorStatus

    await env.register(kestrel)
    env.app.state.store.update("kestrel-outdoor", status=VendorStatus.SUSPENDED)
    assert_error(await env.verify("kestrel-outdoor"), 409, "conflict")
    rec = (await env.register(kestrel, mcp_endpoint="http://kestrel-outdoor.test/new")).json()
    assert rec["status"] == "suspended"  # re-registering never lifts a suspension


# ---------------------------------------------------------------- relay defence (R0-01) and pending updates


def mount_relay_attacker(env, genuine, origin="http://evil.test"):
    """An attacker origin that serves the genuine vendor's manifest with its own endpoint and relays
    the registry's challenge to the genuine vendor's public challenge endpoint."""
    doctored = genuine.manifest(mcp_endpoint=f"{origin}/mcp")
    app = FastAPI()

    @app.get("/.well-known/ashre.json")
    async def well_known():
        return doctored

    @app.post("/.well-known/ashre/challenge")
    async def relay(request: Request):
        upstream = await env.http.post(f"{genuine.origin}/.well-known/ashre/challenge", json=await request.json())
        return JSONResponse(upstream.json(), status_code=upstream.status_code)

    env.transport.mount(origin, app)
    return doctored


async def test_verify_rejects_relayed_challenge(env, kestrel):
    doctored = mount_relay_attacker(env, kestrel)
    assert (await env.post("/v2/vendors", json=doctored)).status_code == 201
    rec = await verify_fails(env, kestrel, "challenge_endpoint_mismatch")
    assert kestrel.nonces and kestrel.audiences == ["ashre-registry"]  # the relay really reached the vendor
    assert rec["manifest"]["mcp_endpoint"] == "http://evil.test/mcp"


async def test_relayed_update_of_verified_vendor_is_discarded_and_vendor_stays_verified(env, kestrel):
    verified = await env.onboard(kestrel)
    doctored = mount_relay_attacker(env, kestrel)
    parked = (await env.post("/v2/vendors", json=doctored)).json()
    assert parked["status"] == "verified" and parked["pending_manifest"]["mcp_endpoint"] == "http://evil.test/mcp"
    err = assert_error(await env.verify("kestrel-outdoor"), 422, "verification_failed")
    assert err["details"]["reason"] == "challenge_endpoint_mismatch"
    assert err["details"]["pending_update_discarded"] is True
    rec = (await env.get("/v2/vendors/kestrel-outdoor")).json()
    assert rec["status"] == "verified" and rec["verified_at"] == verified["verified_at"]
    assert rec["manifest"]["mcp_endpoint"] == kestrel.mcp_endpoint and rec["pending_manifest"] is None
    assert rec["verification_error"] is None
    assert (await env.get("/v2/vendors/kestrel-outdoor/keys")).status_code == 200


async def test_challenge_signed_for_other_endpoint_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.challenge_patch = {"mcp_endpoint": "http://elsewhere.test/mcp"}
    await verify_fails(env, kestrel, "challenge_endpoint_mismatch")


async def test_challenge_without_endpoint_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.challenge_patch = {"mcp_endpoint": None}
    await verify_fails(env, kestrel, "challenge_endpoint_mismatch")


async def test_challenge_for_other_audience_fails(env, kestrel):
    await env.register(kestrel)
    kestrel.challenge_patch = {"audience": "rogue-registry"}
    await verify_fails(env, kestrel, "challenge_audience_mismatch")


async def test_challenge_audience_is_the_configured_registry_id(env, kestrel, clock):
    other = create_registry_app(clock=clock, http_client=env.http, registry_id="https://registry.example",
                                allow_private_urls=True)
    env.transport.mount("http://registry2.test", other)
    await env.http.post("http://registry2.test/v2/vendors", json=kestrel.manifest())
    r = await env.http.post("http://registry2.test/v2/vendors/kestrel-outdoor/verify")
    assert r.status_code == 200 and kestrel.audiences == ["https://registry.example"]
    other.state.store.close()


async def test_pending_update_is_promoted_by_successful_verify(env, kestrel):
    await env.onboard(kestrel)
    kestrel.fields["description"] = "Now with ski gear."
    await env.register(kestrel)
    rec = (await env.verify("kestrel-outdoor")).json()
    assert rec["status"] == "verified" and rec["pending_manifest"] is None
    assert rec["manifest"]["description"] == "Now with ski gear."


async def test_vendor_moving_its_endpoint_is_verified_at_the_new_endpoint(env, kestrel):
    await env.onboard(kestrel)
    await env.get("/v2/vendors/kestrel-outdoor/health")
    kestrel.endpoint_override = "http://kestrel-outdoor.test/mcp-v2"
    parked = (await env.register(kestrel)).json()
    assert parked["manifest"]["mcp_endpoint"] == "http://kestrel-outdoor.test/mcp"
    rec = (await env.verify("kestrel-outdoor")).json()
    assert rec["manifest"]["mcp_endpoint"] == "http://kestrel-outdoor.test/mcp-v2" and rec["status"] == "verified"
    assert rec["health"] is None  # the previous probe was for the old endpoint


async def test_unreachable_pending_endpoint_is_discarded_without_unverifying(env, kestrel):
    await env.onboard(kestrel)
    await env.register(kestrel, mcp_endpoint="http://nowhere.test/mcp")
    err = assert_error(await env.verify("kestrel-outdoor"), 422, "verification_failed")
    assert err["details"]["reason"] == "well_known_unreachable"
    rec = (await env.get("/v2/vendors/kestrel-outdoor")).json()
    assert rec["status"] == "verified" and rec["pending_manifest"] is None
