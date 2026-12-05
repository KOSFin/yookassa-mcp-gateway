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


def test_official_mcp_dry_run_hitl_analyst_scope_and_sandbox_pack():
    def _create_yookassa_like_mcp():
        mcp = FastMCP("Mock YooKassa Official MCP")
        created_payments: list[dict[str, object]] = []

        @mcp.tool
        async def create_payment(amount: dict[str, str], description: str = "") -> dict[str, object]:
            item = {"id": f"yk-{len(created_payments) + 1}", "amount": amount, "description": description, "status": "pending"}
            created_payments.append(item)
            return item

        @mcp.tool
        async def create_invoice(amount: dict[str, str], cart: list[dict[str, object]], expires_at: str, description: str = "") -> dict[str, object]:
            return {"id": "in-1", "amount": amount, "cart": cart, "expires_at": expires_at, "description": description, "status": "pending"}

        @mcp.tool
        async def get_invoice(id: str) -> dict[str, object]:
            return {"id": id, "status": "pending"}

        @mcp.tool
        async def get_payments() -> dict[str, object]:
            return {"items": list(created_payments)}

        @mcp.tool
        async def get_refunds() -> dict[str, object]:
            return {"items": []}

        return mcp.http_app(path="/mcp", transport="streamable-http", stateless_http=True, json_response=True), created_payments

    async def check():
        demo = create_demo_api()
        up_app, created_payments = _create_yookassa_like_mcp()
        async with serve(demo) as api_url, serve(up_app) as up_url:
            cfg = GatewayConfig(
                openapi_source=api_url + "/openapi.json",
                rest_base_url=api_url,
                poll_interval_secs=0,
                upstream_mcp_url=up_url + "/mcp",
                upstream_mcp_prefix="yk_",
                require_approval=True,
                approval_amount_threshold=10000,
            )
            async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient() as http, Client(gw_url + "/mcp") as client:
                # 1. yookassa_sandbox_mcp pack becomes compatible and installs cleanly
                pack_res = (await http.post(gw_url + "/packs/yookassa_sandbox_mcp/install")).raise_for_status().json()
                assert set(pack_res["installed"]) == {"yk_create_and_inspect_invoice", "yk_sandbox_overview"}

                # 2. yk_sandbox_overview runs yk_get_payments + yk_get_refunds without HITL block
                overview = await call(
                    client,
                    "execute",
                    {"plan": {"steps": [{"id": "ov", "tool": "yk_sandbox_overview", "arguments": {}}], "return": ["ov"]}},
                )
                assert overview["ov"]["payments"] == {"items": []}
                assert overview["ov"]["refunds"] == {"items": []}

                # 3. dry_run runs yk_get_refunds (read-only), simulates yk_create_payment, sums top-level amount
                dry = await call(
                    client,
                    "execute",
                    {
                        "dry_run": True,
                        "plan": {
                            "steps": [
                                {"id": "refs", "tool": "yk_get_refunds", "arguments": {}},
                                {
                                    "id": "pay",
                                    "tool": "yk_create_payment",
                                    "arguments": {"amount": {"value": "250.00", "currency": "RUB"}, "description": "Test"},
                                },
                            ],
                            "return": ["refs", "pay"],
                        },
                    },
                )
                assert dry["dry_run"] is True
                assert dry["summary"]["read_calls_executed"] == 1
                assert dry["summary"]["mutations_planned"] == 1
                assert dry["summary"]["total_amount_minor"] == 25000
                assert dry["summary"]["would_require_approval"] is True
                assert created_payments == []

                # 4. Live yk_create_payment >= threshold hits HITL approval_required
                blocked = await call(
                    client,
                    "execute",
                    {
                        "plan": {
                            "steps": [
                                {
                                    "id": "pay",
                                    "tool": "yk_create_payment",
                                    "arguments": {"amount": {"value": "250.00", "currency": "RUB"}, "description": "Big"},
                                }
                            ],
                            "return": ["pay"],
                        }
                    },
                )
                assert blocked["status"] == "approval_required"
                assert created_payments == []

                # 5. Analyst role sees yk_get_payments/yk_get_refunds + yk_sandbox_overview, NOT yk_create_payment
                analyst_tok = (await http.post(gw_url + "/agents", json={"name": "an", "role": "analyst"})).raise_for_status().json()["token"]
                async with Client(gw_url + "/mcp", auth=analyst_tok) as analyst_mcp:
                    an_mcp_tools = await call(analyst_mcp, "search", {"tag": "Official MCP"})
                    an_names = {t["name"] for t in an_mcp_tools["result"]}
                    assert "yk_get_payments" in an_names
                    assert "yk_get_refunds" in an_names
                    assert "yk_create_payment" not in an_names

    asyncio.run(check())
