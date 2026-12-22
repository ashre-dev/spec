"""Minimal MCP server (JSON-RPC 2.0 over Streamable HTTP, JSON responses) with HTTP 402 support.

Supported methods: ``initialize``, ``notifications/initialized``, ``ping``, ``tools/list``,
``tools/call``. One JSON-RPC message per POST (no batching, as in MCP 2025-06-18). Responses are
``application/json``; the server offers no SSE stream (``GET`` answers 405).

ASHRE extension: a gated tool called without valid paid access gets **HTTP 402** with a JSON-RPC
error ``{code: -32040, message: "Payment Required", data: <PaymentChallenge>}``.

Usage::

    server = McpServer(name="kestrel-outdoor", version="0.2.0", authorizer=my_authorizer)
    server.add_tool(TOOLS["search_products"], handler)
    app.include_router(server.router("/mcp"))
"""

from __future__ import annotations

import json
import logging
import secrets
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ValidationError

from ..protocol.errors import AshreError, JsonRpcCode, PaymentRequiredError
from ..protocol.tools import ToolSpec
from ..protocol.version import MCP_PROTOCOL_VERSION, PROTOCOL_VERSION, SUPPORTED_MCP_VERSIONS

log = logging.getLogger("ashre.mcp.server")

SESSION_HEADER = "Mcp-Session-Id"
PROTOCOL_HEADER = "MCP-Protocol-Version"


@dataclass
class CallContext:
    """Passed to every tool handler."""

    request: Request
    tool: ToolSpec
    session_id: str | None
    access: Any = None
    """Whatever the authorizer returned for gated tools (e.g. the payer's access record)."""


ToolHandler = Callable[[BaseModel, CallContext], Awaitable[BaseModel | dict[str, Any]]]
Authorizer = Callable[[Request, ToolSpec], Awaitable[Any]]
"""Called before every gated tool. Return an access context, or raise ``PaymentRequiredError``."""


def _rpc_error(id_: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": id_, "error": err}


def _rpc_result(id_: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": id_, "result": result}


class _DuplicateKey(ValueError):
    pass


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise _DuplicateKey(k)
        out[k] = v
    return out


def _valid_id(id_: Any) -> bool:
    return isinstance(id_, (str, int)) and not isinstance(id_, bool)


def _validation_details(exc: ValidationError) -> list[dict[str, Any]]:
    return [
        {"loc": [str(p) for p in e.get("loc", ())], "msg": e.get("msg", ""), "type": e.get("type", "")}
        for e in exc.errors()
    ]


def tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    """Wrap a payload as an MCP ``tools/call`` result with text and structured content."""
    return {
        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
        "structuredContent": payload,
        "isError": is_error,
    }


class McpServer:
    """Registry of tools plus the JSON-RPC dispatcher."""

    def __init__(
        self,
        *,
        name: str,
        version: str,
        instructions: str | None = None,
        authorizer: Authorizer | None = None,
        experimental: dict[str, Any] | None = None,
        max_sessions: int = 10000,
        max_body_bytes: int = 1_000_000,
        allowed_origins: list[str] | None = None,
    ) -> None:
        self.name = name
        self.version = version
        self.instructions = instructions
        self.authorizer = authorizer
        self.experimental = experimental or {"ashre": {"version": PROTOCOL_VERSION}}
        self._tools: dict[str, tuple[ToolSpec, ToolHandler]] = {}
        self._sessions: OrderedDict[str, str] = OrderedDict()  # session id -> negotiated protocol
        self._max_sessions = max_sessions
        self.max_body_bytes = max_body_bytes
        self.allowed_origins = allowed_origins

    # ----------------------------------------------------------------- registration

    def add_tool(self, spec: ToolSpec, handler: ToolHandler) -> None:
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name!r} already registered")
        if spec.gated and self.authorizer is None:
            raise ValueError(f"tool {spec.name!r} is gated but this server has no authorizer")
        self._tools[spec.name] = (spec, handler)

    def tool(self, spec: ToolSpec) -> Callable[[ToolHandler], ToolHandler]:
        def deco(fn: ToolHandler) -> ToolHandler:
            self.add_tool(spec, fn)
            return fn

        return deco

    @property
    def tool_names(self) -> list[str]:
        return list(self._tools)

    def describe_tools(self) -> list[dict[str, Any]]:
        out = []
        for spec, _ in self._tools.values():
            out.append(
                {
                    "name": spec.name,
                    "title": spec.title,
                    "description": spec.description,
                    "inputSchema": spec.input_schema(),
                    "outputSchema": spec.output_schema(),
                    "annotations": {"title": spec.title, "readOnlyHint": spec.read_only},
                    "_meta": {"ashre/gated": spec.gated},
                }
            )
        return out

    # ----------------------------------------------------------------- HTTP binding

    def router(self, path: str = "/mcp") -> APIRouter:
        r = APIRouter()

        @r.post(path, include_in_schema=False)
        async def mcp_post(request: Request) -> Response:
            return await self.handle(request)

        @r.get(path, include_in_schema=False)
        async def mcp_get() -> Response:
            return Response(status_code=405, headers={"Allow": "POST, DELETE"})

        @r.delete(path, include_in_schema=False)
        async def mcp_delete(request: Request) -> Response:
            sid = request.headers.get(SESSION_HEADER)
            if sid and sid in self._sessions:
                del self._sessions[sid]
                return Response(status_code=204)
            return Response(status_code=404)

        return r

    def _new_session(self, protocol: str) -> str:
        sid = secrets.token_urlsafe(24)
        self._sessions[sid] = protocol
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)
        return sid

    async def handle(self, request: Request) -> Response:
        origin = request.headers.get("origin")
        if self.allowed_origins is not None and origin and origin not in self.allowed_origins:
            return JSONResponse(_rpc_error(None, JsonRpcCode.INVALID_REQUEST, "Origin not allowed"), status_code=403)
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > self.max_body_bytes:
            return JSONResponse(_rpc_error(None, JsonRpcCode.INVALID_REQUEST, "Request too large"), status_code=413)
        raw = await request.body()
        if len(raw) > self.max_body_bytes:
            return JSONResponse(_rpc_error(None, JsonRpcCode.INVALID_REQUEST, "Request too large"), status_code=413)
        try:
            msg = json.loads(raw, object_pairs_hook=_no_duplicate_keys)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return JSONResponse(_rpc_error(None, JsonRpcCode.PARSE_ERROR, "Parse error"), status_code=400)

        if isinstance(msg, list):
            return JSONResponse(
                _rpc_error(None, JsonRpcCode.INVALID_REQUEST, "Batch requests are not supported"), status_code=400
            )
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
            id_ = msg.get("id") if isinstance(msg, dict) else None
            return JSONResponse(_rpc_error(id_, JsonRpcCode.INVALID_REQUEST, "Invalid Request"), status_code=400)

        method: str = msg["method"]
        id_ = msg.get("id")
        params = msg.get("params") or {}
        is_notification = "id" not in msg

        if is_notification:
            # notifications/initialized, notifications/cancelled, ... are acknowledged and ignored.
            return Response(status_code=202)

        if not _valid_id(id_):
            return JSONResponse(_rpc_error(None, JsonRpcCode.INVALID_REQUEST, "id must be a string or integer"),
                                status_code=400)

        declared_protocol = request.headers.get(PROTOCOL_HEADER)
        if method != "initialize" and declared_protocol and declared_protocol not in SUPPORTED_MCP_VERSIONS:
            return JSONResponse(
                _rpc_error(id_, JsonRpcCode.INVALID_REQUEST, f"Unsupported {PROTOCOL_HEADER}: {declared_protocol}"),
                status_code=400,
            )

        if not isinstance(params, dict):
            return JSONResponse(_rpc_error(id_, JsonRpcCode.INVALID_PARAMS, "params must be an object"))

        session_id = request.headers.get(SESSION_HEADER)
        if method != "initialize" and session_id and session_id not in self._sessions:
            return JSONResponse(
                _rpc_error(id_, JsonRpcCode.SESSION_NOT_FOUND, "Session not found; re-initialize"), status_code=404
            )

        if method == "initialize":
            requested = str(params.get("protocolVersion", ""))
            negotiated = requested if requested in SUPPORTED_MCP_VERSIONS else MCP_PROTOCOL_VERSION
            sid = self._new_session(negotiated)
            result = {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}, "experimental": self.experimental},
                "serverInfo": {"name": self.name, "version": self.version},
            }
            if self.instructions:
                result["instructions"] = self.instructions
            return JSONResponse(_rpc_result(id_, result), headers={SESSION_HEADER: sid})

        if method == "ping":
            return JSONResponse(_rpc_result(id_, {}))

        if method == "tools/list":
            return JSONResponse(_rpc_result(id_, {"tools": self.describe_tools()}))

        if method == "tools/call":
            return await self._call_tool(request, id_, params, session_id)

        return JSONResponse(_rpc_error(id_, JsonRpcCode.METHOD_NOT_FOUND, f"Method not found: {method}"))

    async def _call_tool(self, request: Request, id_: Any, params: dict[str, Any], session_id: str | None) -> Response:
        name = params.get("name")
        entry = self._tools.get(name) if isinstance(name, str) else None
        if entry is None:
            return JSONResponse(_rpc_error(id_, JsonRpcCode.INVALID_PARAMS, f"Unknown tool: {name!r}"))
        spec, handler = entry

        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return JSONResponse(_rpc_error(id_, JsonRpcCode.INVALID_PARAMS, "arguments must be an object"))
        try:
            parsed = spec.params.model_validate(arguments)
        except ValidationError as exc:
            return JSONResponse(
                _rpc_error(id_, JsonRpcCode.INVALID_PARAMS, f"Invalid arguments for {spec.name}",
                           {"errors": _validation_details(exc)})
            )

        access = None
        if spec.gated and self.authorizer is not None:
            try:
                access = await self.authorizer(request, spec)
            except PaymentRequiredError as exc:
                return JSONResponse(
                    _rpc_error(id_, JsonRpcCode.PAYMENT_REQUIRED, exc.message, exc.challenge),
                    status_code=402,
                    headers={"WWW-Authenticate": 'Bearer realm="ashre", error="payment_required"'},
                )
            except AshreError as exc:
                return JSONResponse(_rpc_result(id_, tool_result({"error": exc.to_dict()}, is_error=True)))

        ctx = CallContext(request=request, tool=spec, session_id=session_id, access=access)
        try:
            out = await handler(parsed, ctx)
        except PaymentRequiredError as exc:
            return JSONResponse(
                _rpc_error(id_, JsonRpcCode.PAYMENT_REQUIRED, exc.message, exc.challenge), status_code=402,
                headers={"WWW-Authenticate": 'Bearer realm="ashre", error="payment_required"'},
            )
        except AshreError as exc:
            return JSONResponse(_rpc_result(id_, tool_result({"error": exc.to_dict()}, is_error=True)))
        except Exception:  # never leak internals to callers
            log.exception("tool %s failed", spec.name)
            err = {"code": "internal_error", "message": f"{spec.name} failed unexpectedly", "details": {}}
            return JSONResponse(_rpc_result(id_, tool_result({"error": err}, is_error=True)))

        payload = out.model_dump(mode="json") if isinstance(out, BaseModel) else out
        return JSONResponse(_rpc_result(id_, tool_result(payload)))
