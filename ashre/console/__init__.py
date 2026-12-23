"""ASHRE console (M6): the web GUI a person uses to shop, approve, track and reorder, plus the
merchant back-office and the registry view.

Behind every Shop click the buyer agent talks to the registry, the vendor agents and the PSP over
the ASHRE protocol; the console streams that agent-to-agent conversation to the browser (SSE) and
never lets a secret (admin key, access token, order token) reach it.

=====================  ==========================================================================
module                 role
=====================  ==========================================================================
``app``                ``create_console_app(config, ...)`` — the FastAPI app (``/`` + ``/api/*``)
``config``             ``ConsoleConfig`` / ``MerchantConfig`` (env loader for the dev stack)
``agent_host``         the only module that talks to ``ashre.buyer.agent.BuyerAgent``
``views``              JSON views: ``Session``, ``Offer``, ``ConsoleOrder`` (console-ux §12)
``redaction``          the secrets rule (§12.1): masks tokens and payment references
``merchants``          merchant admin proxy (allow-listed, ``X-Admin-Key`` added server-side)
``registry_view``      registry proxy with live catalog freshness
``static/``            the no-build single-page app (HTML + CSS + ES modules)
=====================  ==========================================================================
"""

from .app import create_console_app
from .config import ConsoleConfig, MerchantConfig

__all__ = ["create_console_app", "ConsoleConfig", "MerchantConfig"]
