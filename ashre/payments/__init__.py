"""Payment contracts and implementations.

``base`` defines what vendors (``PaymentGateway``) and buyers (``PaymentWallet``) depend on, plus
``verify_intent`` — the single place payment checks are defined. ``fake`` is an in-memory ledger
for unit tests. ``psp`` and ``stripe`` (built in M3) talk to real processors.
"""

from .base import PaymentGateway, PaymentLister, PaymentWallet, verify_intent

__all__ = ["PaymentGateway", "PaymentLister", "PaymentWallet", "verify_intent"]
