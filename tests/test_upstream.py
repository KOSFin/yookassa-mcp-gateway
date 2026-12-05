import asyncio

import httpx
from fastmcp import Client, FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

from gateway.config import GatewayConfig
from gateway.main import create_gateway
from mock_api.main import create_demo_api
from tests.test_gateway import call, serve


def _create_mock_official_mcp(expected_token: str):
    mcp = FastMCP("Mock Official YooKassa MCP")

    @mcp.tool
    async def yoo_create_invoice(payment_id: str, amount: int) -> dict[str, object]:
        """Official YooKassa MCP tool: create invoice linked to a payment."""
        return {"invoice_id": f"inv-{payment_id}", "payment_id": payment_id, "amount": amount, "status": "issued"}

    inner = mcp.http_app(path="/mcp", transport="streamable-http", stateless_http=True, json_response=True)

    async def authed_app(scope, receive, send):
        if scope["type"] == "http":
            req = Request(scope, receive)
            if req.headers.get("authorization") != f"Bearer {expected_token}":
                resp = JSONResponse({"error": "Unauthorized"}, status_code=401)
                await resp(scope, receive, send)
                return
        await inner(scope, receive, send)

    return authed_app, mcp


def test_upstream_official_mcp_bridge_search_and_execute_chain():
    async def check():
        demo = create_demo_api()
        upstream_app, _ = _create_mock_official_mcp("test-yoo-token")
        async with (
            serve(demo) as api_url,
            serve(upstream_app) as up_url,
        ):
            # Also verify header-checked endpoint separately with UpstreamMCPBridge
            cfg = GatewayConfig(
                openapi_source=api_url + "/openapi.json",
                rest_base_url=api_url,
                poll_interval_secs=0,
                upstream_mcp_url=up_url + "/mcp",
                upstream_mcp_token="test-yoo-token",
            )
            async with serve(create_gateway(config=cfg)) as gw_url:
                async with Client(gw_url + "/mcp") as client, httpx.AsyncClient() as http:
                    health = (await http.get(gw_url + "/health")).raise_for_status().json()
                    assert health["upstream_mcp_tools"] == 1
                    assert health["openapi_tools"] == 7
                    assert health["upstream_error"] is None

                    found = await call(client, "search", {"tag": "Official MCP"})
                    assert [t["name"] for t in found["result"]] == ["yoo_create_invoice"]
                    assert found["result"][0]["source"] == "upstream_mcp"

                    by_code = await call(
                        client,
                        "search",
                        {"code": '[t["name"] for t in tools if t["source"] == "upstream_mcp"]'},
                    )
                    assert by_code["result"] == ["yoo_create_invoice"]

                    # Chain OpenAPI get_payment -> Official MCP yoo_create_invoice in one execute plan
                    chained = await call(
                        client,
                        "execute",
                        {
                            "plan": {
                                "steps": [
                                    {"id": "p", "tool": "get_payment", "arguments": {"payment_id": "demo-1"}},
                                    {
                                        "id": "inv",
                                        "tool": "yoo_create_invoice",
                                        "arguments": {
                                            "payment_id": {"$ref": "p.id"},
                                            "amount": {"$ref": "p.amount"},
                                        },
                                    },
                                ],
                                "return": ["inv"],
                            }
                        },
                    )
                    assert chained["inv"]["invoice_id"] == "inv-demo-1"
                    assert chained["inv"]["amount"] == 15000

    asyncio.run(check())


def test_upstream_mcp_unreachable_does_not_crash_gateway_startup():
    async def check():
        demo = create_demo_api()
        async with serve(demo) as api_url:
            cfg = GatewayConfig(
                openapi_source=api_url + "/openapi.json",
                rest_base_url=api_url,
                poll_interval_secs=0,
                http_timeout_secs=1.0,
                upstream_mcp_url="http://127.0.0.1:59999/mcp",
                upstream_mcp_token="secret-token-never-leaked",
            )
            async with serve(create_gateway(config=cfg)) as gw_url:
                async with httpx.AsyncClient() as http:
                    health = (await http.get(gw_url + "/health")).raise_for_status().json()
                    assert health["status"] == "ok"
                    assert health["openapi_tools"] == 7
                    assert health["upstream_mcp_tools"] == 0
                    assert health["upstream_error"] is not None
                    assert "secret-token-never-leaked" not in str(health)

    asyncio.run(check())
