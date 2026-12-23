"""In-process network for the conformance kit: the real PSP simulator, registry and seed vendors.

Vendors run in production callback mode (``allow_private_callbacks=False``) so the kit's callback URL
policy checks (CHK-012) apply exactly as in the spec.
"""

from __future__ import annotations

from typing import Any

import pytest

from ashre.conformance import run_conformance
from ashre.protocol.crypto import KeyPair
from ashre.stack import PSP_URL, VENDOR_ADMIN_KEY, InProcessStack, vendor_origin
from ashre.vendor.config import VendorConfig

KESTREL = "kestrel-outdoor"
VOLTLINE = "voltline-components"


def production_config(vendor_id: str) -> VendorConfig:
    """Production-like: private callbacks refused, and a real (random) signing key, not the dev key."""
    return VendorConfig.from_seed(vendor_id, vendor_origin(vendor_id), admin_key=VENDOR_ADMIN_KEY, psp_url=PSP_URL,
                                  allow_private_callbacks=False, signing_seed_b64=KeyPair.generate(vendor_id).seed_b64)


@pytest.fixture
async def network(clock):
    """Both reference vendors plus PSP and registry; ``await network.conformance(vendor_id)`` runs the kit."""
    stack = await InProcessStack.start(clock=clock, vendors=[production_config(KESTREL), production_config(VOLTLINE)])

    async def conformance(vendor_id: str, **kw: Any):
        other = VOLTLINE if vendor_id == KESTREL else KESTREL
        options = {"wallet": stack.wallet(), "clock": clock,
                   "foreign_account": stack.vendors[other].config.payment.account_id, **kw}
        return await run_conformance(stack.vendors[vendor_id].mcp_endpoint, stack.http, **options)

    stack.conformance = conformance  # type: ignore[attr-defined]
    yield stack
    await stack.aclose()
