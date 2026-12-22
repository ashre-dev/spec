"""Vendor verification (PLAN §2.3, §4.3): endpoint control + key possession.

1. **Well-known match** — ``GET {origin}/.well-known/ashre.json`` from the vendor's own MCP origin
   (no redirects), parsed as a ``VendorManifest``; ``vendor_id``, ``mcp_endpoint`` and the public key
   (``x`` and ``kid``) must equal the registered manifest.
2. **Key challenge** — ``POST {origin}/.well-known/ashre/challenge`` with ``{nonce, audience}`` (a
   fresh registry nonce and the registry's id); the ``ChallengeResponse`` must echo ``vendor_id``,
   ``nonce``, ``purpose`` and ``audience``, carry the vendor's **own** ``mcp_endpoint`` equal to the
   endpoint being verified, a ``signed_at`` within ±``CLOCK_SKEW_SECONDS`` of the registry clock, and
   be signed by the **registered** key.

The endpoint binding defeats a relaying attacker (R0-01): someone who registers a genuine vendor's
public key with their own endpoint can forward the challenge to the genuine vendor, but the genuine
vendor signs its own endpoint, which then does not match.

Every failure raises ``VerificationFailed`` with a stable machine-readable ``reason`` (listed in
``REASONS``) and a human message; ``str(exc)`` is ``"<reason>: <message>"``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import ValidationError

from ..protocol.clock import Clock, parse_iso
from ..protocol.crypto import verify_or_raise
from ..protocol.errors import SignatureInvalid
from ..protocol.ids import new_nonce
from ..protocol.models import ChallengeRequest, ChallengeResponse, Jwk, VendorManifest

CLOCK_SKEW_SECONDS = 300
CHALLENGE_PURPOSE = "ashre-registry-verification"

REASONS = (
    "well_known_unreachable", "well_known_http_error", "well_known_invalid",
    "well_known_vendor_id_mismatch", "well_known_endpoint_mismatch", "well_known_key_mismatch",
    "challenge_unreachable", "challenge_http_error", "challenge_invalid",
    "challenge_vendor_id_mismatch", "challenge_purpose_mismatch", "challenge_nonce_mismatch",
    "challenge_endpoint_mismatch", "challenge_audience_mismatch", "challenge_stale", "challenge_signature_invalid",
)
DEFAULT_REGISTRY_ID = "ashre-registry"
IDENTITY_MISMATCH = frozenset({"well_known_vendor_id_mismatch", "well_known_endpoint_mismatch", "well_known_key_mismatch"})
"""Reasons proving the vendor's origin no longer serves the registered identity."""


class VerificationFailed(Exception):
    """Verification did not pass. ``reason`` is one of ``REASONS``."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(f"{reason}: {message}")
        self.reason = reason
        self.message = message


@dataclass
class VerificationOutcome:
    """What a successful verification observed."""

    well_known: VendorManifest
    challenge: dict[str, Any]
    nonce: str
    kid: str


def same_key(a: Jwk, b: Jwk) -> bool:
    """Two JWKs are the same Ed25519 key with the same id."""
    return a.x == b.x and a.kid == b.kid


async def fetch_well_known(manifest: VendorManifest, http: httpx.AsyncClient) -> VendorManifest:
    """Fetch and parse the vendor's self-published manifest from its MCP origin."""
    url = manifest.well_known_url
    try:
        resp = await http.get(url, headers={"Accept": "application/json"}, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise VerificationFailed("well_known_unreachable", f"GET {url} failed: {type(exc).__name__}: {exc}") from exc
    except Exception as exc:  # an in-process vendor crashing behaves like a dead host
        raise VerificationFailed("well_known_unreachable", f"GET {url} failed: {type(exc).__name__}") from exc
    if resp.status_code != 200:
        raise VerificationFailed("well_known_http_error", f"GET {url} answered HTTP {resp.status_code}")
    try:
        return VendorManifest.model_validate(resp.json())
    except (ValueError, ValidationError) as exc:
        raise VerificationFailed("well_known_invalid", f"{url} is not a valid v0.2 vendor manifest") from exc


def match_well_known(registered: VendorManifest, served: VendorManifest) -> None:
    """Require the served manifest to carry the registered identity."""
    if served.vendor_id != registered.vendor_id:
        raise VerificationFailed("well_known_vendor_id_mismatch",
                                 f"well-known vendor_id {served.vendor_id!r} != registered {registered.vendor_id!r}")
    if served.mcp_endpoint != registered.mcp_endpoint:
        raise VerificationFailed("well_known_endpoint_mismatch",
                                 f"well-known mcp_endpoint {served.mcp_endpoint!r} != registered {registered.mcp_endpoint!r}")
    if not same_key(served.public_key, registered.public_key):
        raise VerificationFailed("well_known_key_mismatch",
                                 f"well-known public key {served.public_key.kid!r} does not match the registered key "
                                 f"{registered.public_key.kid!r}")


async def run_key_challenge(manifest: VendorManifest, http: httpx.AsyncClient, clock: Clock, *,
                            registry_id: str = DEFAULT_REGISTRY_ID,
                            nonce: str | None = None) -> tuple[dict[str, Any], str, str]:
    """Ask the vendor to sign a fresh nonce for ``registry_id``; verify against the registered key.

    Returns ``(challenge_response, nonce, kid)``.
    """
    nonce = nonce or new_nonce()
    url = manifest.challenge_url
    request = ChallengeRequest(nonce=nonce, audience=registry_id)
    try:
        resp = await http.post(url, json=request.model_dump(mode="json"), follow_redirects=False)
    except httpx.HTTPError as exc:
        raise VerificationFailed("challenge_unreachable", f"POST {url} failed: {type(exc).__name__}: {exc}") from exc
    except Exception as exc:
        raise VerificationFailed("challenge_unreachable", f"POST {url} failed: {type(exc).__name__}") from exc
    if resp.status_code != 200:
        raise VerificationFailed("challenge_http_error", f"POST {url} answered HTTP {resp.status_code}")
    try:
        body = resp.json()
    except ValueError as exc:
        raise VerificationFailed("challenge_invalid", "challenge response is not JSON") from exc
    if not isinstance(body, dict):
        raise VerificationFailed("challenge_invalid", "challenge response is not a JSON object")

    if body.get("vendor_id") != manifest.vendor_id:
        raise VerificationFailed("challenge_vendor_id_mismatch",
                                 f"challenge signed for {body.get('vendor_id')!r}, expected {manifest.vendor_id!r}")
    if body.get("purpose") != CHALLENGE_PURPOSE:
        raise VerificationFailed("challenge_purpose_mismatch",
                                 f"challenge purpose {body.get('purpose')!r}, expected {CHALLENGE_PURPOSE!r}")
    if body.get("nonce") != nonce:
        raise VerificationFailed("challenge_nonce_mismatch", "challenge response does not echo the registry nonce")
    if body.get("mcp_endpoint") != manifest.mcp_endpoint:
        raise VerificationFailed("challenge_endpoint_mismatch",
                                 f"challenge signed for endpoint {body.get('mcp_endpoint')!r}, verifying "
                                 f"{manifest.mcp_endpoint!r} (relayed challenge?)")
    if body.get("audience") != registry_id:
        raise VerificationFailed("challenge_audience_mismatch",
                                 f"challenge signed for audience {body.get('audience')!r}, expected {registry_id!r}")
    try:
        parsed = ChallengeResponse.model_validate(body)
    except ValidationError as exc:
        raise VerificationFailed("challenge_invalid", "challenge response does not match the ChallengeResponse schema") from exc

    skew = abs((parse_iso(parsed.signed_at) - clock.now()).total_seconds())
    if skew > CLOCK_SKEW_SECONDS:
        raise VerificationFailed("challenge_stale",
                                 f"challenge signed_at {parsed.signed_at} is {skew:.0f}s from registry time "
                                 f"(limit {CLOCK_SKEW_SECONDS}s)")
    try:
        # Verify the object exactly as transmitted, against the registered key only.
        kid = verify_or_raise(body, manifest.public_key.model_dump(mode="json"), expected_owner=manifest.vendor_id)
    except SignatureInvalid as exc:
        raise VerificationFailed("challenge_signature_invalid", f"challenge signature rejected: {exc}") from exc
    return body, nonce, kid


async def verify_vendor(manifest: VendorManifest, http: httpx.AsyncClient, clock: Clock, *,
                        registry_id: str = DEFAULT_REGISTRY_ID, nonce: str | None = None) -> VerificationOutcome:
    """Run both checks against the candidate ``manifest``. Raises ``VerificationFailed``."""
    served = await fetch_well_known(manifest, http)
    match_well_known(manifest, served)
    body, used_nonce, kid = await run_key_challenge(manifest, http, clock, registry_id=registry_id, nonce=nonce)
    return VerificationOutcome(well_known=served, challenge=body, nonce=used_nonce, kid=kid)
