"""Fixtures for buyer-agent unit tests: fake vendors, fake registry, in-process network, wallet."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from ashre.buyer.wallet import BuyerWallet, QueryBudget
from ashre.payments.fake import InMemoryPaymentLedger
from ashre.testing import routed_client

from .fakes import FakeRegistry, FakeVendor, seed_electronics, seed_outdoor

REGISTRY_URL = "http://registry.test"


@pytest.fixture
def ledger(clock) -> InMemoryPaymentLedger:
    return InMemoryPaymentLedger(clock)


@pytest.fixture
def kestrel(clock, ledger) -> FakeVendor:
    return seed_outdoor(FakeVendor("kestrel-outdoor", clock=clock, ledger=ledger, name="Kestrel Outdoor Co."))


@pytest.fixture
def voltline(clock, ledger) -> FakeVendor:
    return seed_electronics(FakeVendor("voltline-components", clock=clock, ledger=ledger, name="Voltline Components"))


@pytest.fixture
def registry(kestrel, voltline) -> FakeRegistry:
    reg = FakeRegistry()
    reg.add(kestrel)
    reg.add(voltline)
    return reg


@pytest.fixture
async def net(kestrel, voltline, registry):
    http, transport = routed_client({kestrel.origin: kestrel.app, voltline.origin: voltline.app,
                                     REGISTRY_URL: registry.app})
    yield SimpleNamespace(http=http, transport=transport)
    await http.aclose()


@pytest.fixture
def wallet(ledger, clock) -> BuyerWallet:
    return BuyerWallet(ledger.wallet(), QueryBudget(limit="0.50", currency="EUR"), payer_id="shopper-1", clock=clock)
