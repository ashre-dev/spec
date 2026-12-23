"""A deliberately raw MCP/JSON-RPC client for the conformance kit.

Unlike ``ashre.mcp.McpClient`` it never interprets failures: every call returns the HTTP status,
headers and parsed body, so the kit can check exact status codes, malformed requests and 402s.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass
from typing import Any

import httpx

from ..protocol.version import MCP_PROTOCOL_VERSION

SESSION_HEADER = "Mcp-Session-Id"
PROTOCOL_HEADER = "MCP-Protocol-Version"


@dataclass
class Reply:
    """One HTTP exchange with the MCP endpoint."""

    status: int
    headers: httpx.Headers
    text: str
    body: Any = None
    """Parsed JSON body (``None`` when empty or not JSON)."""

    @property
    def error(self) -> dict[str, Any] | None:
        return self.body.get("error") if isinstance(self.body, dict) and isinstance(self.body.get("error"), dict) else None

    @property
    def result(self) -> dict[str, Any] | None:
        return self.body.get("result") if isinstance(self.body, dict) and isinstance(self.body.get("result"), dict) else None


@dataclass
class ToolReply:
    """A ``tools/call`` outcome: success payload, business error, or JSON-RPC/HTTP error."""

    tool: str
    reply: Reply

    @property
    def status(self) -> int:
        return self.reply.status

    @property
    def rpc_error(self) -> dict[str, Any] | None:
        return self.reply.error

    @property
    def is_error(self) -> bool:
        return bool(self.reply.result and self.reply.result.get("isError"))

    @property
    def ok(self) -> bool:
        return self.reply.status == 200 and self.reply.result is not None and not self.is_error

    @property
    def payload(self) -> Any:
        return self.reply.result.get("structuredContent") if self.reply.result else None

    @property
    def error(self) -> dict[str, Any]:
        """The business error ``{code, message, details}`` (empty dict when there is none)."""
        if self.is_error and isinstance(self.payload, dict) and isinstance(self.payload.get("error"), dict):
            return self.payload["error"]
        return {}

    @property
    def code(self) -> str | None:
        """Business error code, or ``"rpc:<code>"`` for a JSON-RPC error, or ``None`` on success."""
        if self.rpc_error is not None:
            return f"rpc:{self.rpc_error.get('code')}"
        return self.error.get("code") if self.is_error else None

    def describe(self) -> str:
        if self.ok:
            return "success"
        if self.rpc_error is not None:
            return f"HTTP {self.status} JSON-RPC {self.rpc_error.get('code')} {self.rpc_error.get('message', '')!r}"
        if self.is_error:
            return f"error {self.error.get('code')!r}: {str(self.error.get('message', ''))[:200]}"
        return f"HTTP {self.status} {self.reply.text[:200]!r}"


class RawMcp:
    """POSTs JSON-RPC messages to one MCP endpoint and returns raw ``Reply`` objects."""

    def __init__(self, url: str, http: httpx.AsyncClient, *, timeout: float = 30.0) -> None:
        self.url = url
        self.http = http
        self.timeout = timeout
        self.session_id: str | None = None
        self._ids = itertools.count(1)

    def headers(self, *, token: str | None = None, session: bool = True,
                extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
             PROTOCOL_HEADER: MCP_PROTOCOL_VERSION}
        if session and self.session_id:
            h[SESSION_HEADER] = self.session_id
        if token:
            h["Authorization"] = f"Bearer {token}"
        h.update(extra or {})
        return h

    async def post(self, content: bytes | str, *, headers: dict[str, str] | None = None) -> Reply:
        data = content.encode("utf-8") if isinstance(content, str) else content
        resp = await self.http.post(self.url, content=data, headers=headers or self.headers(), timeout=self.timeout)
        return self._reply(resp)

    async def get(self) -> Reply:
        return self._reply(await self.http.get(self.url, timeout=self.timeout))

    @staticmethod
    def _reply(resp: httpx.Response) -> Reply:
        text = resp.text
        try:
            body = json.loads(text) if text else None
        except ValueError:
            body = None
        return Reply(resp.status_code, resp.headers, text, body)

    async def rpc(self, method: str, params: dict[str, Any] | None = None, *, token: str | None = None,
                  session: bool = True, headers: dict[str, str] | None = None, id_: Any = None) -> Reply:
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": next(self._ids) if id_ is None else id_, "method": method}
        if params is not None:
            msg["params"] = params
        return await self.post(json.dumps(msg), headers=self.headers(token=token, session=session, extra=headers))

    async def initialize(self, protocol: str = MCP_PROTOCOL_VERSION) -> Reply:
        reply = await self.rpc("initialize", {"protocolVersion": protocol, "capabilities": {},
                                              "clientInfo": {"name": "ashre-conformance-kit", "version": "0.2.0"}},
                               session=False)
        sid = reply.headers.get(SESSION_HEADER)
        if reply.status == 200 and sid:
            self.session_id = sid
            await self.post(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        return reply

    async def call(self, tool: str, arguments: dict[str, Any] | None = None, *, token: str | None = None) -> ToolReply:
        return ToolReply(tool, await self.rpc("tools/call", {"name": tool, "arguments": arguments or {}}, token=token))
