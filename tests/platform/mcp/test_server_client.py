"""MCP transport: server dispatch, HTTP 402, error mapping, client behaviour, wire log."""

import httpx
import pytest
from fastapi import FastAPI, Request

from ashre.mcp import McpClient, McpProtocolError, McpServer, McpTransportError, PaymentRequired, ToolError
from ashre.protocol import models as m
from ashre.protocol.errors import AshreError, ErrorCode, JsonRpcCode, PaymentRequiredError
from ashre.protocol.tools import TOOLS
from ashre.testing import RoutingTransport, routed_client

CHALLENGE = m.PaymentChallenge(
    vendor_id="demo", price="0.05", currency="EUR",
    pay_to=m.PayTo(provider="ashre-pay-sim", account_id="acct_demo"), methods=["card"], token_ttl_seconds=3600,
).model_dump(mode="json")

STATS = m.CatalogStats(version=1, product_count=1, active_count=1, digest="sha256:" + "0" * 64)


def build_app() -> FastAPI:
    async def authorizer(request: Request, spec):
        auth = request.headers.get("authorization", "")
        if auth != "Bearer good-token":
            raise PaymentRequiredError(CHALLENGE)
        return {"payer_id": "buyer-1"}

    server = McpServer(name="demo", version="0.2.0", authorizer=authorizer, instructions="demo vendor")

    @server.tool(TOOLS["catalog_info"])
    async def catalog_info(params, ctx):
        return m.CatalogInfo(vendor_id="demo", name="Demo", currency="EUR", ships_to=["FI"], catalog=STATS,
                             access=m.AccessTerms(price="0.05", currency="EUR"),
                             payment=m.PaymentTerms(account_id="acct_demo"), policies=m.Policies())

    @server.tool(TOOLS["search_products"])
    async def search(params, ctx):
        assert ctx.access == {"payer_id": "buyer-1"}
        return m.SearchResult(total=0, page=params.page, page_size=params.page_size, catalog_version=1, results=[])

    @server.tool(TOOLS["get_product"])
    async def get_product(params, ctx):
        raise AshreError(ErrorCode.NOT_FOUND, f"no product {params.sku}", {"sku": params.sku})

    @server.tool(TOOLS["create_quote"])
    async def create_quote(params, ctx):
        raise RuntimeError("database password is hunter2")

    app = FastAPI()
    app.include_router(server.router("/mcp"))
    return app


@pytest.fixture
async def env():
    http, transport = routed_client({"http://demo.test": build_app()})
    wire = []
    client = McpClient("http://demo.test/mcp", http, on_wire=wire.append)
    yield client, http, wire
    await http.aclose()


async def test_initialize_negotiates_protocol_and_issues_session(env):
    client, _, _ = env
    result = await client.initialize()
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"] == {"name": "demo", "version": "0.2.0"}
    assert result["capabilities"]["experimental"]["ashre"]["version"] == "0.2.0"
    assert result["instructions"] == "demo vendor"
    assert client.session_id


async def test_tools_list_exposes_schemas_and_gating(env):
    client, _, _ = env
    await client.initialize()
    listed = {t["name"]: t for t in await client.list_tools()}
    assert set(listed) == {"catalog_info", "search_products", "get_product", "create_quote"}
    assert listed["search_products"]["_meta"]["ashre/gated"] is True
    assert listed["catalog_info"]["_meta"]["ashre/gated"] is False
    assert "page_size" in listed["search_products"]["inputSchema"]["properties"]
    assert listed["search_products"]["annotations"]["readOnlyHint"] is True


async def test_ungated_tool_returns_structured_content(env):
    client, _, _ = env
    info = await client.call_model("catalog_info", {}, m.CatalogInfo)
    assert info.vendor_id == "demo" and info.access.price == "0.05"


async def test_gated_tool_without_token_raises_payment_required_with_challenge(env):
    client, _, wire = env
    with pytest.raises(PaymentRequired) as exc:
        await client.call("search_products", {"query": "x"})
    assert exc.value.challenge.price == "0.05"
    assert exc.value.challenge.pay_to.account_id == "acct_demo"
    assert wire[-1].http_status == 402
    assert wire[-1].response["error"]["code"] == JsonRpcCode.PAYMENT_REQUIRED


async def test_gated_tool_with_token_passes_access_context(env):
    client, _, _ = env
    client.access_token = "good-token"
    out = await client.call("search_products", {"query": "x", "page": 2})
    assert out["page"] == 2


async def test_business_error_maps_to_tool_error(env):
    client, _, _ = env
    client.access_token = "good-token"
    with pytest.raises(ToolError) as exc:
        await client.call("get_product", {"sku": "nope-1"})
    assert exc.value.code == "not_found"
    assert exc.value.details == {"sku": "NOPE-1"}


async def test_unexpected_exception_is_internal_error_without_leaking(env):
    client, _, wire = env
    client.access_token = "good-token"
    with pytest.raises(ToolError) as exc:
        await client.call("create_quote", {"items": [{"sku": "A-1", "quantity": 1}], "ships_to": "FI"})
    assert exc.value.code == "internal_error"
    assert "hunter2" not in str(wire[-1].response)


async def test_invalid_params_and_unknown_tool_are_json_rpc_errors(env):
    client, _, _ = env
    client.access_token = "good-token"
    with pytest.raises(McpProtocolError) as exc:
        await client.call("search_products", {"page_size": 999})
    assert exc.value.code == JsonRpcCode.INVALID_PARAMS
    assert exc.value.data["errors"][0]["loc"] == ["page_size"]
    with pytest.raises(McpProtocolError) as exc2:
        await client.call("does_not_exist", {})
    assert exc2.value.code == JsonRpcCode.INVALID_PARAMS


async def test_raw_protocol_edge_cases(env):
    _, http, _ = env
    url = "http://demo.test/mcp"
    r = await http.post(url, content=b"{not json", headers={"content-type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["code"] == JsonRpcCode.PARSE_ERROR
    r = await http.post(url, json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert r.status_code == 400 and r.json()["error"]["code"] == JsonRpcCode.INVALID_REQUEST
    r = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
    assert r.json()["error"]["code"] == JsonRpcCode.METHOD_NOT_FOUND
    r = await http.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert r.status_code == 202
    r = await http.post(url, json={"jsonrpc": "2.0", "id": 9, "method": "ping"})
    assert r.json() == {"jsonrpc": "2.0", "id": 9, "result": {}}
    r = await http.get(url)
    assert r.status_code == 405
    r = await http.post(url, json={"jsonrpc": "1.0", "id": 1, "method": "ping"})
    assert r.status_code == 400


async def test_unknown_session_triggers_transparent_reinitialize(env):
    client, _, wire = env
    await client.initialize()
    client.session_id = "stale-session"
    info = await client.call("catalog_info")
    assert info["vendor_id"] == "demo"
    assert [w.method for w in wire[-3:]] == ["tools/call", "initialize", "tools/call"]
    assert wire[-3].http_status == 404


async def test_delete_terminates_session(env):
    client, http, _ = env
    await client.initialize()
    sid = client.session_id
    await client.close()
    r = await http.post("http://demo.test/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                        headers={"Mcp-Session-Id": sid})
    assert r.status_code == 404


async def test_wire_log_records_every_exchange(env):
    client, _, wire = env
    await client.call("catalog_info")
    methods = [w.method for w in wire]
    assert methods == ["initialize", "tools/call"]
    rec = wire[-1].to_dict()
    assert rec["tool"] == "catalog_info" and rec["http_status"] == 200 and rec["elapsed_ms"] >= 0
    assert rec["request"]["params"]["name"] == "catalog_info"


async def test_unreachable_endpoint_raises_transport_error_and_logs():
    http, transport = routed_client({})
    wire = []
    client = McpClient("http://down.test/mcp", http, on_wire=wire.append)
    with pytest.raises(McpTransportError):
        await client.initialize()
    assert wire[0].error and wire[0].http_status is None
    await http.aclose()


async def test_routing_transport_unmount_makes_host_unreachable():
    transport = RoutingTransport({"http://demo.test": build_app()})
    async with httpx.AsyncClient(transport=transport) as http:
        assert (await http.get("http://demo.test/mcp")).status_code == 405
        transport.unmount("http://demo.test")
        with pytest.raises(httpx.ConnectError):
            await http.get("http://demo.test/mcp")
