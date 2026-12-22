"""Registry v2: vendor registration, cryptographic verification, discovery and health (PLAN §4.10, M4).

    app = create_registry_app("var/registry.db", clock=clock, http_client=http)

The registry is a discovery and trust layer only; it is never in the payment path.
"""

from .app import create_registry_app

__all__ = ["create_registry_app"]
