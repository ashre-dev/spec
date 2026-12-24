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

Outbound safety (PLAN §4.13.16, R1-11): every vendor-supplied URL passes ``url_check`` (built by
``url_policy`` on ``ashre.netpolicy.check_outbound_url``) before it is requested; redirects are never
followed and requests use short timeouts. Key policy (§4.13.15, R1-13): the derivable development key
``KeyPair.deterministic(vendor_id)`` is refused unless explicitly allowed.

Every failure raises ``VerificationFailed`` with a stable machine-readable ``reason`` (listed in
``REASONS``) and a human message; ``str(exc)`` is ``"<reason>: <message>"``. Only ``DEMOTING_REASONS``
(identity mismatch, bad or missing signature, a derivable key) may demote an already-verified vendor
(§4.13.17, R1-12); every other reason is treated as transient.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse

import httpx
from pydantic import ValidationError

from ..netpolicy import UnsafeUrl, check_outbound_url
from ..protocol.clock import Clock, parse_iso
from ..protocol.crypto import KeyPair, verify_or_raise
from ..protocol.errors import SignatureInvalid
from ..protocol.ids import new_nonce
from ..protocol.models import ChallengeRequest, ChallengeResponse, Jwk, VendorManifest

CLOCK_SKEW_SECONDS = 300
CHALLENGE_PURPOSE = "ashre-registry-verification"
OUTBOUND_TIMEOUT_SECONDS = 5.0
UNSAFE_URL = "unsafe_url"
DEV_KEY = "dev_key"

REASONS = (
    "well_known_unreachable", "well_known_http_error", "well_known_invalid",
    "well_known_vendor_id_mismatch", "well_known_endpoint_mismatch", "well_known_key_mismatch",
    "challenge_unreachable", "challenge_http_error", "challenge_invalid",
    "challenge_vendor_id_mismatch", "challenge_purpose_mismatch", "challenge_nonce_mismatch",
    "challenge_endpoint_mismatch", "challenge_audience_mismatch", "challenge_stale", "challenge_signature_invalid",
    UNSAFE_URL, DEV_KEY,
    "shop_unreachable", "shop_http_error", "shop_proof_missing",
)
DEFAULT_REGISTRY_ID = "ashre-registry"
IDENTITY_MISMATCH = frozenset({"well_known_vendor_id_mismatch", "well_known_endpoint_mismatch", "well_known_key_mismatch"})
"""Reasons proving the vendor's origin no longer serves the registered identity."""
DEMOTING_REASONS = IDENTITY_MISMATCH | frozenset({
    "challenge_vendor_id_mismatch", "challenge_endpoint_mismatch",   # the vendor's own answer names another identity
    "challenge_signature_invalid",                                    # bad or missing signature
    DEV_KEY,                                                          # anyone can derive the private key
    "shop_proof_missing",                                             # the shop no longer declares this listing
})
"""The only reasons that demote an already-verified vendor (PLAN §4.13.17)."""
UNREACHABLE_REASONS = frozenset({"well_known_unreachable", "challenge_unreachable", UNSAFE_URL, "shop_unreachable"})
"""Transient reasons that mean "could not talk to the vendor" (recorded as health ``unreachable``)."""

UrlCheck = Callable[[str], Awaitable[None]]
Resolver = Callable[[str, int], list[str]]
TxtResolver = Callable[[str], Awaitable[list[str]]]
"""``name -> TXT strings`` (e.g. ``_ashre.shop.example``); injected so tests never touch real DNS."""

SHOP_META = "ashre-vendor"
SHOP_TXT_PREFIX = "_ashre."
SHOP_HTML_LIMIT = 512 * 1024
_META_RE = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR_RE = re.compile(r"""([a-zA-Z_:-]+)\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""")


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
    shop_proof: str | None = None
    """Catalog profile: how the shop declared the listing (``"meta"`` or ``"dns"``)."""


def same_key(a: Jwk, b: Jwk) -> bool:
    """Two JWKs are the same Ed25519 key with the same id."""
    return a.x == b.x and a.kid == b.kid


def url_policy(*, allow_private: bool, resolver: Resolver | None = None) -> UrlCheck:
    """An async URL check raising ``VerificationFailed("unsafe_url")`` for URLs the registry must not
    request. Name resolution runs in a worker thread so it never blocks the event loop."""

    async def check(url: str) -> None:
        try:
            if allow_private:
                check_outbound_url(url, allow_private=True)  # scheme and credential checks only, no DNS
            else:
                await asyncio.to_thread(check_outbound_url, url, allow_private=False, resolver=resolver)
        except UnsafeUrl as exc:
            raise VerificationFailed(UNSAFE_URL, f"refusing to request {url}: {exc}") from exc

    return check


async def _no_check(url: str) -> None:
    return None


def is_dev_key(manifest: VendorManifest) -> bool:
    """True when the manifest's key is the derivable development key for its vendor id."""
    return manifest.public_key.x == KeyPair.deterministic(manifest.vendor_id).public_jwk()["x"]


def check_key_policy(manifest: VendorManifest, *, allow_dev_keys: bool) -> None:
    """Refuse the derivable development key unless development keys are allowed (R1-13)."""
    if not allow_dev_keys and is_dev_key(manifest):
        raise VerificationFailed(DEV_KEY, "public_key is the derivable development key "
                                          "KeyPair.deterministic(vendor_id); configure a real signing seed")


async def fetch_well_known(manifest: VendorManifest, http: httpx.AsyncClient, *,
                           url_check: UrlCheck | None = None) -> VendorManifest:
    """Fetch and parse the vendor's self-published manifest from its MCP origin."""
    url = manifest.well_known_url
    await (url_check or _no_check)(url)
    try:
        resp = await http.get(url, headers={"Accept": "application/json"}, follow_redirects=False,
                              timeout=OUTBOUND_TIMEOUT_SECONDS)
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
                            registry_id: str = DEFAULT_REGISTRY_ID, nonce: str | None = None,
                            url_check: UrlCheck | None = None) -> tuple[dict[str, Any], str, str]:
    """Ask the vendor to sign a fresh nonce for ``registry_id``; verify against the registered key.

    Returns ``(challenge_response, nonce, kid)``.
    """
    nonce = nonce or new_nonce()
    url = manifest.challenge_url
    await (url_check or _no_check)(url)
    request = ChallengeRequest(nonce=nonce, audience=registry_id)
    try:
        resp = await http.post(url, json=request.model_dump(mode="json"), follow_redirects=False,
                               timeout=OUTBOUND_TIMEOUT_SECONDS)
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


def declared_vendor_ids(html: str) -> set[str]:
    """Vendor ids a page declares with ``<meta name="ashre-vendor" content="...">`` (any attribute order)."""
    found: set[str] = set()
    for tag in _META_RE.findall(html):
        attrs = {k.lower(): val.strip("\"'") for k, val in _ATTR_RE.findall(tag)}
        if attrs.get("name", "").strip().lower() == SHOP_META and attrs.get("content"):
            found.update(part.strip() for part in attrs["content"].split(",") if part.strip())
    return found


def _same_site(a: str, b: str) -> bool:
    ha, hb = (urlparse(a).hostname or "").lower(), (urlparse(b).hostname or "").lower()
    return ha.removeprefix("www.") == hb.removeprefix("www.")


async def check_shop_ownership(manifest: VendorManifest, http: httpx.AsyncClient, *, url_check: UrlCheck | None = None,
                               txt_resolver: TxtResolver | None = None) -> str:
    """Catalog profile: the merchant's shop (``homepage``) must declare this listing (ASHRE-CAT-004).

    Accepted proofs, either one: ``<meta name="ashre-vendor" content="<vendor_id>">`` on the homepage, or a DNS
    TXT record ``ashre-vendor=<vendor_id>`` at ``_ashre.<shop host>`` (when a TXT resolver is configured).
    Redirects are followed only within the same site (``www.`` ignored), each hop through ``url_check``.
    Returns the proof used (``"meta"`` or ``"dns"``). Raises ``VerificationFailed``.
    """
    homepage = manifest.homepage or ""
    host = (urlparse(homepage).hostname or "").lower()
    if txt_resolver is not None and host:
        try:
            records = await txt_resolver(SHOP_TXT_PREFIX + host.removeprefix("www."))
        except Exception:
            records = []
        if any(r.strip() == f"{SHOP_META}={manifest.vendor_id}" for r in records):
            return "dns"
    check = url_check or _no_check
    url = homepage
    for _ in range(4):
        await check(url)
        try:
            resp = await http.get(url, follow_redirects=False, timeout=OUTBOUND_TIMEOUT_SECONDS,
                                  headers={"Accept": "text/html"})
        except httpx.HTTPError as exc:
            raise VerificationFailed("shop_unreachable", f"GET {url} failed: {type(exc).__name__}") from exc
        if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
            nxt = urljoin(url, resp.headers["location"])
            if not _same_site(homepage, nxt):
                raise VerificationFailed("shop_proof_missing", f"{homepage} redirects to another site ({nxt})")
            url = nxt
            continue
        if resp.status_code != 200:
            raise VerificationFailed("shop_http_error", f"GET {url} answered HTTP {resp.status_code}")
        if manifest.vendor_id in declared_vendor_ids(resp.text[:SHOP_HTML_LIMIT]):
            return "meta"
        raise VerificationFailed("shop_proof_missing",
                                 f"{homepage} does not declare this listing: add "
                                 f'<meta name="{SHOP_META}" content="{manifest.vendor_id}"> to the homepage, or a '
                                 f"DNS TXT record {SHOP_META}={manifest.vendor_id} at {SHOP_TXT_PREFIX}{host}")
    raise VerificationFailed("shop_http_error", f"{homepage}: too many redirects")


async def verify_vendor(manifest: VendorManifest, http: httpx.AsyncClient, clock: Clock, *,
                        registry_id: str = DEFAULT_REGISTRY_ID, nonce: str | None = None,
                        url_check: UrlCheck | None = None, allow_dev_keys: bool = False,
                        txt_resolver: TxtResolver | None = None) -> VerificationOutcome:
    """Run the key policy, the well-known match and the key challenge against the candidate
    ``manifest``; for the catalog profile also the shop-ownership proof. Raises ``VerificationFailed``."""
    check_key_policy(manifest, allow_dev_keys=allow_dev_keys)
    served = await fetch_well_known(manifest, http, url_check=url_check)
    match_well_known(manifest, served)
    body, used_nonce, kid = await run_key_challenge(manifest, http, clock, registry_id=registry_id, nonce=nonce,
                                                    url_check=url_check)
    proof = None
    if manifest.profile == "catalog":
        proof = await check_shop_ownership(manifest, http, url_check=url_check, txt_resolver=txt_resolver)
    return VerificationOutcome(well_known=served, challenge=body, nonce=used_nonce, kid=kid, shop_proof=proof)
