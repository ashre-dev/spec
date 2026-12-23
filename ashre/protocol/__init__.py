"""The ASHRE v0.2 protocol contract.

Everything that crosses a service boundary is defined here: wire models (``models``), the tool
set (``tools``), canonical JSON and digests (``canonical``), Ed25519 signing (``crypto``), money
(``money``), clocks (``clock``), ids (``ids``) and error codes (``errors``).
"""

from .version import MCP_PROTOCOL_VERSION, PROTOCOL_VERSION

__all__ = ["PROTOCOL_VERSION", "MCP_PROTOCOL_VERSION"]
