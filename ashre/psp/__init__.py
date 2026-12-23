"""``ashre-pay-sim``: a local, Stripe-like payment processor simulator (PLAN §4.9, M3).

    app = create_psp_app("var/psp.db", admin_key=secret)  # or ":memory:" in tests; no default key

See ``ashre.psp.app`` for the HTTP API and ``ashre.payments.psp`` for the matching clients.
"""

from .app import create_psp_app

__all__ = ["create_psp_app"]
