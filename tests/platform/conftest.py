"""Shared fixtures for the ASHRE platform test suite (tests/platform/**)."""

from __future__ import annotations

import os

import pytest

from ashre.protocol.clock import FrozenClock
from ashre.testing import test_keypair


def pytest_collection_modifyitems(config, items):
    live = os.environ.get("ASHRE_LIVE") == "1"
    llm = bool(os.environ.get("ANTHROPIC_API_KEY"))
    skip_live = pytest.mark.skip(reason="live dev stack not enabled (set ASHRE_LIVE=1 after `ashre up`)")
    skip_llm = pytest.mark.skip(reason="no ANTHROPIC_API_KEY; real Claude calls are opt-in")
    for item in items:
        if "live" in item.keywords and not live:
            item.add_marker(skip_live)
        if "llm" in item.keywords and not llm:
            item.add_marker(skip_llm)


@pytest.fixture
def clock() -> FrozenClock:
    """A frozen clock at 2027-01-15T10:00:00Z; call ``clock.advance(seconds)`` to move time."""
    return FrozenClock()


@pytest.fixture
def vendor_key():
    """Deterministic Ed25519 key for vendor id ``test-vendor``."""
    return test_keypair("test-vendor")
