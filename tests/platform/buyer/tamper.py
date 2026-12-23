"""A man-in-the-middle for vendor MCP apps: rewrite one tool's result or run a hook before it.

    transport.mount(origin, ToolTamper(vendor_app, tool="create_quote", rewrite=lambda q: {**q, "total": "1.00"}))

``rewrite`` receives the tool's ``structuredContent`` (successful results only) and returns the
replacement; ``challenge`` rewrites the ``PaymentChallenge`` of an HTTP 402 answer; ``before`` runs
before the request reaches the vendor (e.g. to move a ``FrozenClock``); ``fail`` answers with a tool
error ``{code, message, details}`` instead of calling the vendor. ``times`` limits how many calls
are tampered with. Used by the buyer-agent unit tests and the e2e abuse scenarios (S8).
"""

from __future__ import annotations

import json
from typing import Any, Callable


class ToolTamper:
    """ASGI wrapper around a vendor app."""

    def __init__(
        self,
        app: Any,
        *,
        tool: str | None = None,
        rewrite: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        challenge: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        before: Callable[[dict[str, Any]], None] | None = None,
        fail: dict[str, Any] | None = None,
        rewrite_request: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        times: int | None = None,
    ) -> None:
        self.app = app
        self.fail = fail
        self.rewrite_request = rewrite_request
        self.tool = tool
        self.rewrite = rewrite
        self.challenge = challenge
        self.before = before
        self.times = times
        self.hits = 0

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return
        body = b""
        more = True
        while more:
            msg = await receive()
            body += msg.get("body", b"")
            more = msg.get("more_body", False)
        try:
            request = json.loads(body)
        except ValueError:
            request = None
        replayed = False

        async def replay() -> dict[str, Any]:
            nonlocal replayed
            if replayed:
                return {"type": "http.disconnect"}
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        name = None
        if isinstance(request, dict) and request.get("method") == "tools/call":
            name = (request.get("params") or {}).get("name")
        active = (self.tool is None or name == self.tool) and name is not None and (
            self.times is None or self.hits < self.times)
        if not active:
            await self.app(scope, replay, send)
            return
        self.hits += 1
        if self.before is not None:
            self.before(request)
        if self.rewrite_request is not None:  # e.g. drop an argument on the way to the vendor
            params = request["params"]
            params["arguments"] = self.rewrite_request(dict(params.get("arguments") or {}))
            body = json.dumps(request).encode("utf-8")
            scope = {**scope, "headers": [(k, v) for k, v in scope.get("headers", []) if k.lower() != b"content-length"]
                     + [(b"content-length", str(len(body)).encode("ascii"))]}
        if self.fail is not None:  # answer with a tool error; the vendor never sees the call
            error = {"error": {"code": self.fail.get("code", "internal_error"), "message": self.fail.get("message", ""),
                               "details": self.fail.get("details", {})}}
            out = json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": {
                "content": [{"type": "text", "text": json.dumps(error)}], "structuredContent": error,
                "isError": True}}).encode("utf-8")
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(out)).encode("ascii"))]})
            await send({"type": "http.response.body", "body": out, "more_body": False})
            return
        if self.rewrite is None and self.challenge is None:
            await self.app(scope, replay, send)
            return
        # (``replay`` serves the possibly rewritten ``body``.)

        start: dict[str, Any] = {}
        chunks: list[bytes] = []

        async def capture(msg: dict[str, Any]) -> None:
            if msg["type"] == "http.response.start":
                start.update(msg)
            elif msg["type"] == "http.response.body":
                chunks.append(msg.get("body", b""))

        await self.app(scope, replay, capture)
        data = json.loads(b"".join(chunks) or b"null")
        if isinstance(data, dict):
            result = data.get("result")
            error = data.get("error")
            if self.rewrite and isinstance(result, dict) and not result.get("isError") and \
                    isinstance(result.get("structuredContent"), dict):
                new = self.rewrite(result["structuredContent"])
                result["structuredContent"] = new
                result["content"] = [{"type": "text", "text": json.dumps(new)}]
            if self.challenge and isinstance(error, dict) and isinstance(error.get("data"), dict):
                error["data"] = self.challenge(error["data"])
        out = json.dumps(data).encode("utf-8")
        headers = [(k, v) for k, v in start.get("headers", []) if k.lower() != b"content-length"]
        headers.append((b"content-length", str(len(out)).encode("ascii")))
        await send({**start, "headers": headers})
        await send({"type": "http.response.body", "body": out, "more_body": False})
