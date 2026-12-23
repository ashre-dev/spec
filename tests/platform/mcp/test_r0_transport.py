"""Regression tests for R0 findings on the MCP transport."""

import pytest
from fastapi import FastAPI

from ashre.mcp import McpClient, McpServer, McpTransportError
from ashre.protocol import models as m
from ashre.protocol.errors import JsonRpcCode, PaymentRequiredError
from ashre.protocol.tools import TOOLS
from ashre.testing import routed_client


def make_server(**kw) -> FastAPI:
    async def authorizer(request, spec):
        if request.headers.get("authorization") != "Bearer good":
            raise PaymentRequiredError({"vendor_id": "x"})
        return None

    server = McpServer(name="t", version="0", authorizer=authorizer, **kw)

    @server.tool(TOOLS["redeem_access"])
    async def redeem(params, ctx):
        return {"access_token": "at_" + "s" * 40, "expires_at": "2027-01-15T11:00:00.000Z", "payer_id": "b"}

    app = FastAPI()
    app.include_router(server.router("/mcp"))
    return app


def test_r0_06_gated_tool_without_authorizer_is_refused():
    server = McpServer(name="t", version="0")
    with pytest.raises(ValueError):
        server.add_tool(TOOLS["search_products"], lambda p, c: None)
    server.add_tool(TOOLS["catalog_info"], lambda p, c: None)  # ungated is fine


async def test_r0_18_oversized_body_is_rejected():
    http, _ = routed_client({"http://t.test": make_server(max_body_bytes=200)})
    r = await http.post("http://t.test/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * 500}})
    assert r.status_code == 413
    await http.aclose()


async def test_r0_19_id_and_protocol_and_origin_validation():
    http, _ = routed_client({"http://t.test": make_server(allowed_origins=["http://console.test"])})
    url = "http://t.test/mcp"
    for bad_id in (None, True, {"a": 1}):
        r = await http.post(url, json={"jsonrpc": "2.0", "id": bad_id, "method": "ping"})
        assert r.status_code == 400 and r.json()["error"]["code"] == JsonRpcCode.INVALID_REQUEST
    r = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"MCP-Protocol-Version": "1999-01-01"})
    assert r.status_code == 400
    r = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Origin": "http://evil.test"})
    assert r.status_code == 403
    r = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers={"Origin": "http://console.test"})
    assert r.status_code == 200
    r = await http.post(url, content=b'{"jsonrpc":"2.0","id":1,"id":2,"method":"ping"}', headers={"content-type": "application/json"})
    assert r.json()["error"]["code"] == JsonRpcCode.PARSE_ERROR
    await http.aclose()


async def test_r0_21_client_initializes_once_and_redacts_secrets_in_wire_log():
    http, _ = routed_client({"http://t.test": make_server()})
    wire = []
    client = McpClient("http://t.test/mcp", http, on_wire=wire.append)
    out = await client.call("redeem_access", {"payment_reference": "pi_1"})
    client.session_id = None  # a sessionless server would never return one
    await client.call("redeem_access", {"payment_reference": "pi_2"})
    assert [w.method for w in wire] == ["initialize", "tools/call", "tools/call"]
    assert out["access_token"].startswith("at_ss")  # caller gets the real token
    logged = wire[1].response["result"]["structuredContent"]["access_token"]
    assert "ssssssssss" not in logged and logged.startswith("at_")
    await http.aclose()


async def test_r0_21_mismatched_response_id_is_a_transport_error():
    async def app(scope, receive, send):
        body = b'{"jsonrpc":"2.0","id":999,"result":{}}'
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    http, _ = routed_client({"http://t.test": app})
    with pytest.raises(McpTransportError):
        await McpClient("http://t.test/mcp", http).ping()
    await http.aclose()


async def test_r1_07_tokens_are_masked_inside_text_content_blocks_too():
    http, _ = routed_client({"http://t.test": make_server()})
    wire = []
    await McpClient("http://t.test/mcp", http, on_wire=wire.append).call("redeem_access", {"payment_reference": "pi_1"})
    text = wire[-1].response["result"]["content"][0]["text"]
    assert "ssssssssss" not in text and "at_" in text
    await http.aclose()


async def test_r1_18_non_integer_error_codes_become_protocol_errors():
    from ashre.mcp import McpProtocolError

    async def app(scope, receive, send):
        await receive()
        body = b'{"jsonrpc":"2.0","id":1,"error":{"code":"oops","message":"bad"}}'
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    http, _ = routed_client({"http://t.test": app})
    with pytest.raises(McpProtocolError):
        await McpClient("http://t.test/mcp", http).ping()
    await http.aclose()


@pytest.mark.parametrize("result", [
    '"just a string"',
    '{"content": [{"type": "text", "text": "{not json"}]}',
    '{"structuredContent": [1, 2, 3]}',
])
async def test_r2_04_malformed_tool_results_become_protocol_errors(result):
    from ashre.mcp import McpProtocolError

    async def app(scope, receive, send):
        msg = await receive()
        import json as _json
        req = _json.loads(msg.get("body") or b"{}")
        if req.get("method") == "initialize":
            body = _json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-06-18", "serverInfo": {}}}).encode()
        elif "id" not in req:
            await send({"type": "http.response.start", "status": 202, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        else:
            body = ('{"jsonrpc":"2.0","id":%d,"result":%s}' % (req["id"], result)).encode()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": body})

    http, _ = routed_client({"http://t.test": app})
    with pytest.raises(McpProtocolError):
        await McpClient("http://t.test/mcp", http).call("catalog_info")
    await http.aclose()


async def test_r2_18_payment_references_are_masked_in_wire_logs():
    http, _ = routed_client({"http://t.test": make_server()})
    wire = []
    await McpClient("http://t.test/mcp", http, on_wire=wire.append).call("redeem_access", {"payment_reference": "pi_0123456789abcdef"})
    assert "pi_0123456789abcdef" not in str(wire[-1].request)
    await http.aclose()
