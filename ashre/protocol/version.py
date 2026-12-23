"""Protocol version constants."""

PROTOCOL_VERSION = "0.2.0"
"""ASHRE protocol version implemented by this package (manifest ``schema_version``)."""

MCP_PROTOCOL_VERSION = "2025-06-18"
"""MCP protocol revision spoken on the wire (``MCP-Protocol-Version`` header)."""

SUPPORTED_MCP_VERSIONS = ("2025-06-18", "2025-03-26")
"""MCP revisions a server accepts in ``initialize``; anything else is answered with ours."""
