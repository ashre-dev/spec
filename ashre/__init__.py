"""ASHRE — Agent Shopping Registry, platform v0.2.

Packages:
    ashre.protocol   the ASHRE v0.2 contract: models, signing, money, errors, tool specs
    ashre.mcp        minimal MCP (JSON-RPC 2.0 over HTTP) server and client with HTTP 402 support
    ashre.payments   payment contracts (gateway / wallet) and implementations
    ashre.vendor     vendor agent: catalog engine, lifecycle, MCP commerce tools, admin API
    ashre.registry   registry v2: registration, verification, discovery
    ashre.psp        ashre-pay-sim, a local Stripe-like payment processor
    ashre.buyer      buyer agent: A2A orchestration with human approval
    ashre.console    web console (GUI) hosting the buyer agent
"""

__version__ = "0.2.0"
