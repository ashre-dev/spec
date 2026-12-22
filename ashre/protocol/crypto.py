"""Ed25519 keys and object signatures.

Signed objects (quotes, receipts, order callbacks, registry challenge responses) carry::

    "signature": {"alg": "Ed25519", "kid": "<owner>#<16 hex>", "value": "<base64url>"}

The signature covers the canonical JSON of the object **without** its ``signature`` field. A
``kid`` is ``<owner>#<first 16 hex of sha256(raw public key)>``, so it binds the key to its owner
(the vendor id) and lets verifiers pick the right key during rotation.

Sign and verify the JSON object *as transmitted*. Models in ``ashre.protocol.models`` keep
timestamps and money as strings so a parse/dump round trip reproduces the same object.
"""

from __future__ import annotations

import base64
import hashlib
from typing import Any, Iterable, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .canonical import canonical_json
from .errors import SignatureInvalid

ALG = "Ed25519"


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def kid_for(owner: str, public_raw: bytes) -> str:
    """Key id binding ``owner`` to a public key fingerprint."""
    return f"{owner}#{hashlib.sha256(public_raw).hexdigest()[:16]}"


def signing_payload(obj: Mapping[str, Any]) -> bytes:
    """Canonical bytes covered by a signature: the object minus its ``signature`` field."""
    return canonical_json({k: v for k, v in obj.items() if k != "signature"})


class KeyPair:
    """An Ed25519 signing key owned by ``owner`` (a vendor id, or ``"ashre-registry"``)."""

    def __init__(self, private_key: Ed25519PrivateKey, owner: str) -> None:
        self._sk = private_key
        self.owner = owner
        self.public_raw = private_key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
        self.kid = kid_for(owner, self.public_raw)

    @classmethod
    def generate(cls, owner: str) -> "KeyPair":
        return cls(Ed25519PrivateKey.generate(), owner)

    @classmethod
    def from_seed(cls, seed: bytes, owner: str) -> "KeyPair":
        if len(seed) != 32:
            raise ValueError("Ed25519 seed must be 32 bytes")
        return cls(Ed25519PrivateKey.from_private_bytes(seed), owner)

    @classmethod
    def from_seed_b64(cls, seed_b64: str, owner: str) -> "KeyPair":
        return cls.from_seed(b64url_decode(seed_b64), owner)

    @classmethod
    def deterministic(cls, owner: str, label: str = "dev") -> "KeyPair":
        """A reproducible key derived from ``owner`` and ``label``. **Dev and tests only.**"""
        seed = hashlib.sha256(f"ashre-insecure-dev-key:{owner}:{label}".encode()).digest()
        return cls.from_seed(seed, owner)

    @property
    def seed_b64(self) -> str:
        """The private seed, base64url. Treat as a secret."""
        raw = self._sk.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
        )
        return b64url_encode(raw)

    def public_jwk(self) -> dict[str, str]:
        """The public key as a JWK (RFC 8037 OKP) with ``kid``."""
        return {"kty": "OKP", "crv": ALG, "x": b64url_encode(self.public_raw), "kid": self.kid}

    def sign_bytes(self, data: bytes) -> str:
        return b64url_encode(self._sk.sign(data))

    def signature_for(self, obj: Mapping[str, Any]) -> dict[str, str]:
        """The ``signature`` field value for ``obj`` (its existing signature is ignored)."""
        return {"alg": ALG, "kid": self.kid, "value": self.sign_bytes(signing_payload(obj))}

    def sign(self, obj: Mapping[str, Any]) -> dict[str, Any]:
        """Return a copy of ``obj`` with a fresh ``signature`` field."""
        out = {k: v for k, v in obj.items() if k != "signature"}
        out["signature"] = self.signature_for(out)
        return out


def public_key_from_jwk(jwk: Mapping[str, Any]) -> Ed25519PublicKey:
    """Load an Ed25519 public key from a JWK, checking ``kty``/``crv`` and that ``kid`` matches ``x``."""
    if jwk.get("kty") != "OKP" or jwk.get("crv") != ALG:
        raise SignatureInvalid("JWK is not an Ed25519 OKP key")
    raw = b64url_decode(str(jwk.get("x", "")))
    if len(raw) != 32:
        raise SignatureInvalid("JWK x is not a 32-byte Ed25519 public key")
    kid = str(jwk.get("kid", ""))
    owner, _, _ = kid.partition("#")
    if not owner or kid != kid_for(owner, raw):
        raise SignatureInvalid("JWK kid does not match its key material")
    return Ed25519PublicKey.from_public_bytes(raw)


def verify_or_raise(
    obj: Mapping[str, Any],
    keys: Mapping[str, Any] | Iterable[Mapping[str, Any]],
    *,
    expected_owner: str | None = None,
) -> str:
    """Verify ``obj``'s signature against one JWK or a set of JWKs. Returns the ``kid`` used.

    Raises ``SignatureInvalid`` when the signature is missing or malformed, no key matches its
    ``kid``, the key's owner differs from ``expected_owner``, or the bytes do not verify.
    """
    sig = obj.get("signature")
    if not isinstance(sig, Mapping):
        raise SignatureInvalid("object has no signature")
    if sig.get("alg") != ALG:
        raise SignatureInvalid(f"unsupported signature alg {sig.get('alg')!r}")
    kid = str(sig.get("kid", ""))
    if expected_owner is not None and not kid.startswith(f"{expected_owner}#"):
        raise SignatureInvalid(f"signature kid {kid!r} is not owned by {expected_owner!r}")
    candidates = [keys] if isinstance(keys, Mapping) else list(keys)
    jwk = next((k for k in candidates if k.get("kid") == kid), None)
    if jwk is None:
        raise SignatureInvalid(f"no trusted key with kid {kid!r}")
    public_key = public_key_from_jwk(jwk)
    try:
        public_key.verify(b64url_decode(str(sig.get("value", ""))), signing_payload(obj))
    except (InvalidSignature, ValueError) as exc:
        raise SignatureInvalid("signature does not verify") from exc
    return kid


def verify(
    obj: Mapping[str, Any],
    keys: Mapping[str, Any] | Iterable[Mapping[str, Any]],
    *,
    expected_owner: str | None = None,
) -> bool:
    """``True`` if ``obj`` carries a valid signature from one of ``keys``; never raises."""
    try:
        verify_or_raise(obj, keys, expected_owner=expected_owner)
        return True
    except SignatureInvalid:
        return False
    except Exception:  # malformed input of any kind is simply "not verified"
        return False
