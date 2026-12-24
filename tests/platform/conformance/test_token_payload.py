"""Order-token payload length (ASHRE-CONV-005, ASHRE-TOOL-019).

The spec asks for at least 43 URL-safe characters of payload but defines no prefix for order tokens.
An unprefixed random token that happens to start with lowercase letters and an underscore (about 1 %
of base64url tokens, e.g. ``ab_...``) must not be mistaken for a prefixed one: that made the reference
vendor fail these checks intermittently in CI.
"""

from __future__ import annotations

import base64
import hashlib
import hmac

import pytest

from ashre.conformance.kit import token_payload_length

BODY_43 = "A" * 43


@pytest.mark.parametrize("token, expected", [
    (BODY_43, 43),                         # the reference vendor's form: 32 random bytes, base64url
    ("ab_" + "x" * 40, 43),                # unprefixed, but looks like it starts with a prefix
    ("q_" + "Z" * 41, 43),
    ("ot_" + BODY_43, 43),                 # a real prefix in front of a full payload
    ("ot_" + "A" * 20, 23),                # a prefix and a short payload is still short
    ("A" * 42, 42),
    ("", 0),
])
def test_token_payload_length(token, expected):
    assert token_payload_length(token) == expected


def test_reference_vendor_tokens_always_meet_the_minimum():
    """Order tokens are HMAC-SHA256 digests in base64url; every one of them has a 43-character payload."""
    key = b"k" * 32
    for i in range(5000):
        token = base64.urlsafe_b64encode(hmac.new(key, f"ord_{i:024x}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
        assert token_payload_length(token) >= 43, token
