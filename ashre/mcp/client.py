"""MCP client for ASHRE vendor agents, with HTTP 402 handling and a wire log.

    client = McpClient("http://kestrel.test/mcp", http, on_wire=log.append)
    await client.initialize()
    info = await client.call("catalog_info")
    try:
        await client.call("search_products", {"query": "jacket"})
    except PaymentRequired as pr:
        ...  # pay pr.challenge, then:
        grant = await client.call("redeem_access", {"payment_reference": ref})
        client.access_token = grant["access_token"]

Every exchange is reported to ``on_wire`` as a ``WireRecord`` so a GUI can show the raw
agent-to-agent conversation.
"""

from __future__ import annotations

import copy
import inspect
import itertools
import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from ..protocol.clock import SystemClock, utc_iso
from ..protocol.errors import JsonRpcCode
from ..protocol.models import PaymentChallenge
from ..protocol.version import MCP_PROTOCOL_VERSION
from .server import PROTOCOL_HEADER, SESSION_HEADER

T = TypeVar("T", bound=BaseModel)


@dataclass
class WireRecord:
    """One HTTP exchange on the MCP transport."""

    at: str
    endpoint: str
    method: str
    tool: str | None
    request: dict[str, Any]
    http_status: int | None
    response: dict[str, Any] | None
    elapsed_ms: float
    error: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class McpError(Exception):
    """Base class for client-side MCP failures."""


class McpTransportError(McpError):
    """The endpoint could not be reached or answered with something that is not JSON-RPC."""

    def __init__(self, endpoint: str, message: str, http_status: int | None = None) -> None:
        super().__init__(f"{endpoint}: {message}")
        self.endpoint = endpoint
        self.http_status = http_status


class McpProtocolError(McpError):
    """A JSON-RPC error (invalid params, unknown method, ...)."""

    def __init__(self, code: int, message: str, data: Any = None, http_status: int | None = None) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data
        self.http_status = http_status


class PaymentRequired(McpError):
    """HTTP 402 from a gated tool. ``challenge`` says what to pay and where."""

    def __init__(self, tool: str, challenge: PaymentChallenge) -> None:
        super().__init__(f"{tool}: payment required ({challenge.price} {challenge.currency})")
        self.tool = tool
        self.challenge = challenge


class ToolError(McpError):
    """A tool returned ``isError: true`` with an ASHRE error object."""

    def __init__(self, tool: str, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{tool}: {code}: {message}")
        self.tool = tool
        self.code = code
        self.message = message
        self.details = details or {}


WireCallback = Callable[[WireRecord], Any | Awaitable[Any]]

REDACT_KEYS = frozenset({"access_token", "order_token", "payment_reference"})


def redact(obj: Any) -> Any:
    """Copy of ``obj`` with bearer secrets masked (``at_…ab12``) for wire logs shown in GUIs.

    Also masks secrets inside JSON carried as strings in MCP ``text`` content blocks (R1-07): tool
    results duplicate ``structuredContent`` there.
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in REDACT_KEYS and isinstance(v, str) and v:
                out[k] = f"{v[:3]}…{v[-4:]}" if len(v) > 10 else "…"
            elif k == "text" and isinstance(v, str) and v.lstrip().startswith(("{", "[")):
                try:
                    out[k] = json.dumps(redact(json.loads(v)), ensure_ascii=False)
                except ValueError:
                    out[k] = v
            else:
                out[k] = redact(v)
        return out
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


class McpClient:
    """Async client for one vendor MCP endpoint."""

    def __init__(
        self,
        endpoint: str,
        http: httpx.AsyncClient,
        *,
        client_name: str = "ashre-buyer-agent",
        client_version: str = "0.2.0",
        access_token: str | None = None,
        on_wire: WireCallback | None = None,
        timeout: float = 20.0,
        clock: Any = None,
        redact_wire: bool = True,
    ) -> None:
        self.endpoint = endpoint
        self.http = http
        self.client_name = client_name
        self.client_version = client_version
        self.access_token = access_token
        self.on_wire = on_wire
        self.timeout = timeout
        self.clock = clock or SystemClock()
        self.redact_wire = redact_wire
        self.session_id: str | None = None
        self.initialized = False
        self.server_info: dict[str, Any] = {}
        self.protocol_version: str | None = None
        self._ids = itertools.count(1)

    # ----------------------------------------------------------------- public API

    async def initialize(self) -> dict[str, Any]:
        """Open a session. Returns the server's ``initialize`` result."""
        self.session_id = None
        result = await self._rpc(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": self.client_name, "version": self.client_version},
            },
        )
        self.server_info = result.get("serverInfo", {})
        self.protocol_version = result.get("protocolVersion")
        self.initialized = True
        await self._notify("notifications/initialized")
        return result

    async def ping(self) -> None:
        await self._rpc("ping", {})

    async def list_tools(self) -> list[dict[str, Any]]:
        result = await self._rpc("tools/list", {})
        return list(result.get("tools", []))

    async def call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Call a tool and return its ``structuredContent``.

        Raises ``PaymentRequired`` (HTTP 402), ``ToolError`` (``isError``), ``McpProtocolError``
        (JSON-RPC error) or ``McpTransportError``.
        """
        if not self.initialized:
            await self.initialize()
        result = await self._rpc("tools/call", {"name": tool, "arguments": arguments or {}}, tool=tool)
        if not isinstance(result, dict):
            raise McpProtocolError(JsonRpcCode.INTERNAL_ERROR, f"{tool}: tool result is not an object")
        payload = result.get("structuredContent")
        if payload is None:  # fall back to the first text block
            content = result.get("content") if isinstance(result.get("content"), list) else []
            texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            try:
                payload = json.loads(texts[0]) if texts else {}
            except (ValueError, TypeError) as exc:
                raise McpProtocolError(JsonRpcCode.INTERNAL_ERROR, f"{tool}: tool result text is not JSON") from exc
        if not isinstance(payload, dict):
            raise McpProtocolError(JsonRpcCode.INTERNAL_ERROR, f"{tool}: structured content is not an object")
        if result.get("isError"):
            err = payload.get("error", {}) if isinstance(payload, dict) else {}
            raise ToolError(tool, str(err.get("code", "internal_error")), str(err.get("message", "")), err.get("details"))
        return payload

    async def call_model(self, tool: str, arguments: dict[str, Any] | None, model: type[T]) -> T:
        """``call()`` and validate the result into ``model``."""
        return model.model_validate(await self.call(tool, arguments))

    async def close(self) -> None:
        """Terminate the session (best effort)."""
        if self.session_id:
            try:
                await self.http.delete(self.endpoint, headers=self._headers(), timeout=self.timeout)
            except httpx.HTTPError:
                pass
            self.session_id = None
        self.initialized = False

    # ----------------------------------------------------------------- internals

    def _headers(self) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            PROTOCOL_HEADER: self.protocol_version or MCP_PROTOCOL_VERSION,
        }
        if self.session_id:
            h[SESSION_HEADER] = self.session_id
        if self.access_token:
            h["Authorization"] = f"Bearer {self.access_token}"
        return h

    async def _emit(self, record: WireRecord) -> None:
        if self.on_wire is None:
            return
        if self.redact_wire:
            record = copy.copy(record)
            record.request = redact(record.request)
            record.response = redact(record.response) if record.response is not None else None
        out = self.on_wire(record)
        if inspect.isawaitable(out):
            await out

    async def _notify(self, method: str) -> None:
        body = {"jsonrpc": "2.0", "method": method}
        try:
            await self.http.post(self.endpoint, json=body, headers=self._headers(), timeout=self.timeout)
        except httpx.HTTPError:
            pass

    async def _rpc(self, method: str, params: dict[str, Any], *, tool: str | None = None, _retry: bool = True) -> dict[str, Any]:
        body = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        started = time.perf_counter()
        at = utc_iso(self.clock.now())
        try:
            resp = await self.http.post(self.endpoint, json=body, headers=self._headers(), timeout=self.timeout)
        except httpx.HTTPError as exc:
            elapsed = round((time.perf_counter() - started) * 1000, 2)
            await self._emit(WireRecord(at, self.endpoint, method, tool, body, None, None, elapsed, error=str(exc) or type(exc).__name__))
            raise McpTransportError(self.endpoint, f"{type(exc).__name__}: {exc}") from exc

        elapsed = round((time.perf_counter() - started) * 1000, 2)
        try:
            data = resp.json()
        except ValueError:
            data = None
        await self._emit(
            WireRecord(at, self.endpoint, method, tool, body, resp.status_code, data if isinstance(data, dict) else None, elapsed,
                       headers={k: v for k, v in resp.headers.items() if k.lower() in ("mcp-session-id", "www-authenticate")})
        )

        if method == "initialize" and resp.status_code == 200:
            self.session_id = resp.headers.get(SESSION_HEADER)

        if not isinstance(data, dict):
            raise McpTransportError(self.endpoint, f"non-JSON response (HTTP {resp.status_code})", resp.status_code)
        if data.get("id") is not None and data.get("id") != body["id"]:
            raise McpTransportError(self.endpoint, "response id does not match request id", resp.status_code)

        err = data.get("error")
        if err:
            if not isinstance(err, dict):
                raise McpTransportError(self.endpoint, "malformed JSON-RPC error object", resp.status_code)
            raw_code = err.get("code", JsonRpcCode.INTERNAL_ERROR)
            code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else JsonRpcCode.INTERNAL_ERROR
            if resp.status_code == 402 or code == JsonRpcCode.PAYMENT_REQUIRED:
                try:
                    challenge = PaymentChallenge.model_validate(err.get("data") or {})
                except ValidationError as exc:
                    raise McpProtocolError(code, "malformed payment challenge", err.get("data"), resp.status_code) from exc
                raise PaymentRequired(tool or method, challenge)
            if code == JsonRpcCode.SESSION_NOT_FOUND and _retry and method != "initialize":
                await self.initialize()
                return await self._rpc(method, params, tool=tool, _retry=False)
            raise McpProtocolError(code, str(err.get("message", "")), err.get("data"), resp.status_code)
        if "result" not in data:
            raise McpTransportError(self.endpoint, "response has neither result nor error", resp.status_code)
        if not isinstance(data["result"], dict):
            raise McpProtocolError(JsonRpcCode.INTERNAL_ERROR, f"{method}: result is not an object", http_status=resp.status_code)
        return data["result"]
