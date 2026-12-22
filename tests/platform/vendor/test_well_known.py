"""Discovery endpoints: manifest with live stats, registry key challenge, liveness."""

from __future__ import annotations

from ashre.protocol.crypto import verify_or_raise
from ashre.protocol.models import ChallengeResponse, VendorManifest


async def get_manifest(h) -> dict:
    resp = await h.http.get(f"{h.config.base_url}/.well-known/ashre.json")
    assert resp.status_code == 200
    return resp.json()


async def test_manifest_is_a_valid_vendor_manifest_with_live_catalog_stats(h):
    raw = await get_manifest(h)
    manifest = VendorManifest.model_validate(raw)
    assert manifest.schema_version == "0.2.0" and manifest.vendor_id == h.config.vendor_id
    assert manifest.mcp_endpoint == "http://vendor.test/mcp" and manifest.origin == h.config.base_url
    assert manifest.access.price == "0.05" and manifest.payment.account_id == h.config.payment.account_id
    assert manifest.public_key.kid == h.key.kid and manifest.verified is False
    assert manifest.catalog.product_count == 14 and manifest.catalog.active_count == 14
    assert manifest.catalog.digest == h.catalog.digest()
    h.catalog.discontinue("JKT-DOWN-01")
    live = VendorManifest.model_validate(await get_manifest(h))
    assert live.catalog.version == manifest.catalog.version + 1
    assert live.catalog.discontinued_count == 1 and live.catalog.digest != manifest.catalog.digest
    assert "d" not in raw["public_key"]  # never leak private key material


async def test_challenge_response_binds_nonce_audience_and_the_configured_endpoint(h):
    nonce = "n" * 32
    resp = await h.http.post(f"{h.config.base_url}/.well-known/ashre/challenge",
                             json={"nonce": nonce, "audience": "http://registry.test"})
    assert resp.status_code == 200
    body = resp.json()
    ChallengeResponse.model_validate(body)
    assert body["object"] == "challenge_response" and body["purpose"] == "ashre-registry-verification"
    assert body["nonce"] == nonce and body["audience"] == "http://registry.test"
    assert body["mcp_endpoint"] == h.config.mcp_endpoint and body["vendor_id"] == h.config.vendor_id
    assert body["signed_at"] == "2027-01-15T10:00:00.000Z"
    manifest = await get_manifest(h)
    assert verify_or_raise(body, manifest["public_key"], expected_owner=h.config.vendor_id)


async def test_challenge_never_takes_the_endpoint_from_the_request(h):
    resp = await h.http.post(f"{h.config.base_url}/.well-known/ashre/challenge",
                             json={"nonce": "n" * 32, "mcp_endpoint": "http://evil.test/mcp"})
    assert resp.status_code == 400 and resp.json()["error"]["code"] == "invalid_request"
    body = (await h.http.post(f"{h.config.base_url}/.well-known/ashre/challenge", json={"nonce": "n" * 32})).json()
    assert body["mcp_endpoint"] == "http://vendor.test/mcp" and body["audience"] is None


async def test_challenge_rejects_a_short_nonce(h):
    resp = await h.http.post(f"{h.config.base_url}/.well-known/ashre/challenge", json={"nonce": "short"})
    assert resp.status_code == 400


async def test_healthz(h):
    resp = await h.http.get(f"{h.config.base_url}/healthz")
    assert resp.json() == {"status": "ok", "vendor_id": h.config.vendor_id, "catalog_version": 14}
