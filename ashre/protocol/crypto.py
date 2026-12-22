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
import re
from typing import Any, Iterable, Mapping, TypeVar

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel

from .canonical import canonical_json
from .errors import SignatureInvalid

ALG = "Ed25519"
_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]*$")
M = TypeVar("M", bound=BaseModel)


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    """Strict unpadded base64url decode: rejects padding, foreign characters and non-canonical encodings."""
    if not isinstance(text, str) or not _B64URL_RE.fullmatch(text) or len(text) % 4 == 1:
        raise ValueError("not canonical unpadded base64url")
    raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    if b64url_encode(raw) != text:
        raise ValueError("not canonical unpadded base64url")
    return raw


def kid_for(owner: str, public_raw: bytes) -> str:
    """Key id binding ``owner`` to a public key fingerprint."""
    return f"{owner}#{hashlib.sha256(public_raw).hexdigest()[:16]}"


def signing_payload(obj: Mapping[str, Any]) -> bytes:
    """Canonical bytes covered by a signature: the object minus its ``signature`` field.

    Uses strict canonical JSON, so objects containing floats cannot be signed.
    """
    return canonical_json({k: v for k, v in obj.items() if k != "signature"}, strict=True)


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


def _jwk_dict(key: Any) -> dict[str, Any]:
    if isinstance(key, BaseModel):
        return key.model_dump(mode="json")
    if isinstance(key, Mapping):
        return dict(key)
    raise SignatureInvalid(f"unsupported key type {type(key).__name__}")


def _key_list(keys: Any) -> list[dict[str, Any]]:
    """Normalize a JWK, a ``Jwk`` model, a ``KeySet`` (``.keys``), or an iterable of those."""
    if isinstance(keys, BaseModel) and isinstance(getattr(keys, "keys", None), list):
        return [_jwk_dict(k) for k in keys.keys]  # KeySet
    if isinstance(keys, (BaseModel, Mapping)):
        return [_jwk_dict(keys)]
    try:
        return [_jwk_dict(k) for k in keys]
    except TypeError as exc:
        raise SignatureInvalid("keys must be a JWK, a KeySet, or an iterable of JWKs") from exc


def public_key_from_jwk(jwk: Mapping[str, Any] | BaseModel) -> Ed25519PublicKey:
    """Load an Ed25519 public key from a JWK, checking ``kty``/``crv``, refusing private keys, and
    checking that ``kid`` matches ``x``."""
    jwk = _jwk_dict(jwk)
    if jwk.get("kty") != "OKP" or jwk.get("crv") != ALG:
        raise SignatureInvalid("JWK is not an Ed25519 OKP key")
    if "d" in jwk:
        raise SignatureInvalid("JWK contains private key material ('d'); publish public keys only")
    try:
        raw = b64url_decode(str(jwk.get("x", "")))
    except ValueError as exc:
        raise SignatureInvalid("JWK x is not canonical base64url") from exc
    if len(raw) != 32:
        raise SignatureInvalid("JWK x is not a 32-byte Ed25519 public key")
    kid = str(jwk.get("kid", ""))
    owner, _, _ = kid.partition("#")
    if not owner or kid != kid_for(owner, raw):
        raise SignatureInvalid("JWK kid does not match its key material")
    return Ed25519PublicKey.from_public_bytes(raw)


def verify_or_raise(
    obj: Mapping[str, Any],
    keys: Any,
    *,
    expected_owner: str | None = None,
    bind_vendor_id: bool = True,
) -> str:
    """Verify ``obj``'s signature against a JWK, ``Jwk``, ``KeySet`` or iterable of keys. Returns the kid.

    The signing key's owner (the part of ``kid`` before ``#``) must equal ``expected_owner`` when
    given; otherwise, when ``bind_vendor_id`` is true and the object has a string ``vendor_id``, it
    must equal that. This stops one vendor's key from vouching for another vendor's objects.

    Raises ``SignatureInvalid`` for any problem, including malformed input.
    """
    try:
        if not isinstance(obj, Mapping):
            raise SignatureInvalid("signed object must be a JSON object")
        sig = obj.get("signature")
        if not isinstance(sig, Mapping):
            raise SignatureInvalid("object has no signature")
        if sig.get("alg") != ALG:
            raise SignatureInvalid(f"unsupported signature alg {sig.get('alg')!r}")
        kid = str(sig.get("kid", ""))
        owner = expected_owner
        if owner is None and bind_vendor_id and isinstance(obj.get("vendor_id"), str):
            owner = obj["vendor_id"]
        if owner is not None and not kid.startswith(f"{owner}#"):
            raise SignatureInvalid(f"signature kid {kid!r} is not owned by {owner!r}")
        jwk = next((k for k in _key_list(keys) if k.get("kid") == kid), None)
        if jwk is None:
            raise SignatureInvalid(f"no trusted key with kid {kid!r}")
        public_key = public_key_from_jwk(jwk)
        try:
            signature = b64url_decode(str(sig.get("value", "")))
        except ValueError as exc:
            raise SignatureInvalid("signature value is not canonical base64url") from exc
        public_key.verify(signature, signing_payload(obj))
        return kid
    except SignatureInvalid:
        raise
    except InvalidSignature as exc:
        raise SignatureInvalid("signature does not verify") from exc
    except Exception as exc:  # malformed input of any kind
        raise SignatureInvalid(f"cannot verify: {type(exc).__name__}: {exc}") from exc


def verify(obj: Mapping[str, Any], keys: Any, *, expected_owner: str | None = None, bind_vendor_id: bool = True) -> bool:
    """``True`` if ``obj`` carries a valid signature from one of ``keys``; never raises."""
    try:
        verify_or_raise(obj, keys, expected_owner=expected_owner, bind_vendor_id=bind_vendor_id)
        return True
    except SignatureInvalid:
        return False


def verify_signed(raw: Mapping[str, Any], model: type[M], keys: Any, *, expected_owner: str | None = None,
                  require_object_tag: bool = False) -> M:
    """Verify the **raw wire object** first, then parse it into ``model``.

    Always verify what was received, never a re-serialized model: models may add defaulted fields,
    which would change the canonical bytes. A present ``object`` tag must match the model (type
    confusion is always refused); ``require_object_tag=True`` also refuses objects without one (spec:
    signers MUST include it, verifiers SHOULD require it). Raises ``SignatureInvalid``.
    """
    verify_or_raise(raw, keys, expected_owner=expected_owner)
    tag_field = model.model_fields.get("object")
    tag = tag_field.default if tag_field is not None and isinstance(tag_field.default, str) else None
    if tag is not None and "object" in raw and raw.get("object") != tag:
        raise SignatureInvalid(f"signed object is not a valid {model.__name__}: object tag {raw.get('object')!r} "
                               f"!= {tag!r} (type confusion)")
    if tag is not None and require_object_tag and raw.get("object") != tag:
        raise SignatureInvalid(f"signed object must carry object={tag_field.default!r} (got {raw.get('object')!r})")
    try:
        return model.model_validate(raw)
    except Exception as exc:
        raise SignatureInvalid(f"signed object is not a valid {model.__name__}: {exc}") from exc
