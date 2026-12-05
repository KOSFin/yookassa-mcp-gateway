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
        async def get_payments_list() -> dict[str, object]:
            return {"items": list(created_payments)}

        @mcp.tool
        async def get_refunds_list() -> dict[str, object]:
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

                # 2. yk_sandbox_overview runs yk_get_payments_list + yk_get_refunds_list without HITL block
                overview = await call(
                    client,
                    "execute",
                    {"plan": {"steps": [{"id": "ov", "tool": "yk_sandbox_overview", "arguments": {}}], "return": ["ov"]}},
                )
                assert overview["ov"]["payments"] == {"items": []}
                assert overview["ov"]["refunds"] == {"items": []}

                schema = (await call(client, "search", {
                    "names": ["yk_create_payment"], "include_schemas": True,
                }))["result"][0]
                assert "receipt" not in schema["input_schema"]["properties"]
                assert "не принимает receipt" in schema["description"]

                # 3. dry_run runs yk_get_refunds_list (read-only), simulates yk_create_payment, sums top-level amount
                dry = await call(
                    client,
                    "execute",
                    {
                        "dry_run": True,
                        "plan": {
                            "steps": [
                                {"id": "refs", "tool": "yk_get_refunds_list", "arguments": {}},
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

                # 5. Analyst role sees yk_get_payments_list/yk_get_refunds_list + yk_sandbox_overview, NOT yk_create_payment
                analyst_tok = (await http.post(gw_url + "/agents", json={"name": "an", "role": "analyst"})).raise_for_status().json()["token"]
                async with Client(gw_url + "/mcp", auth=analyst_tok) as analyst_mcp:
                    an_mcp_tools = await call(analyst_mcp, "search", {"tag": "Official MCP"})
                    an_names = {t["name"] for t in an_mcp_tools["result"]}
                    assert "yk_get_payments_list" in an_names
                    assert "yk_get_refunds_list" in an_names
                    assert "yk_create_payment" not in an_names

    asyncio.run(check())


def test_hackathon_pack_and_atomic_approval_over_http():
    from pathlib import Path

    from starlette.applications import Starlette
    from starlette.routing import Route
    from fastmcp.client.transports import StreamableHttpTransport

    async def check():
        upstream = FastMCP("Mock hackathon")
        refund_started = asyncio.Event()
        release_refund = asyncio.Event()
        refunds = []
        payment_id = "00000000-0000-0000-0000-000000000001"
        amount = {"value": "3.00", "currency": "RUB"}
        receipt = {"items": [{"description": "Test"}]}

        @upstream.tool
        def create_payment(
            amount: dict, receipt: dict, save_payment_method: bool = False, payment_method_id: str = "",
        ) -> dict:
            return dict(
                id=payment_id, amount=amount, receipt=receipt,
                save_payment_method=save_payment_method, payment_method_id=payment_method_id,
            )

        @upstream.tool
        def get_payment(id: str) -> dict:
            return {"id": id, "amount": amount}

        @upstream.tool
        def get_receipts(payment_id: str) -> dict:
            return {"items": [{"id": "test-receipt", "payment_id": payment_id}]}

        @upstream.tool
        def get_refunds_list(payment_id: str = "") -> dict:
            return {"items": [refund for refund in refunds if not payment_id or refund["payment_id"] == payment_id]}

        @upstream.tool
        async def create_refund(payment_id: str, amount: dict, receipt: dict) -> dict:
            refund_started.set()
            await release_refund.wait()
            refund = {"id": "refund-1", "payment_id": payment_id, "amount": amount, "receipt": receipt}
            refunds.append(refund)
            return refund

        @upstream.tool
        def get_refund(id: str) -> dict:
            return {"id": id}

        @upstream.tool
        def get_payments_list(status: str = "", limit: int = 1) -> dict:
            return {"items": [{"id": payment_id, "status": status, "amount": amount}][:limit]}

        @upstream.tool
        def create_invoice() -> dict:
            return {"id": "invoice-1"}

        @upstream.tool
        def get_invoice(id: str) -> dict:
            return {"id": id}

        async def capture(request: Request) -> JSONResponse:
            return JSONResponse({
                "id": request.path_params["payment_id"], "status": "succeeded", **await request.json(),
            })

        shop = Starlette(routes=[Route("/payments/{payment_id}/capture", capture, methods=["POST"])])
        app = upstream.http_app(path="/hackathon", transport="streamable-http", stateless_http=True, json_response=True)
        async with serve(shop) as rest, serve(app) as upstream_url:
            spec = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"
            cfg = GatewayConfig(
                openapi_source=str(spec), rest_base_url=rest, poll_interval_secs=0,
                upstream_mcp_url=upstream_url + "/hackathon",
            )
            async with serve(create_gateway(config=cfg)) as url, httpx.AsyncClient() as http:
                assert (await http.get(url + "/health")).json()["upstream_mcp_tools"] == 9
                mapping = (await http.get(url + "/mapping")).raise_for_status().json()["items"]
                covered = {item["name"]: item["official_mcp_tool"] for item in mapping if item.get("covered_by_official_mcp")}
                assert len(covered) == 9
                assert covered["get_payments"] == "get_payments_list"

                account = {"X-Account-Id": "alice"}
                transport = StreamableHttpTransport(url + "/mcp", headers=account)
                async with Client(transport) as client:
                    result = (await call(client, "search", {"names": ["post_payments", "create_payment"]}))["result"]
                    assert [tool["name"] for tool in result] == ["create_payment", "post_payments"]
                    schema = (await call(client, "search", {
                        "names": ["create_payment"], "include_schemas": True,
                    }))["result"][0]["input_schema"]
                    assert "receipt" in schema["properties"]
                    assert "не принимает" not in result[0]["description"]
                    assert result[1]["official_mcp_tool"] == "create_payment"
                    installed = (await http.post(
                        url + "/packs/yookassa_hackathon_pro/install", headers=account,
                    )).raise_for_status().json()
                    assert installed["count"] == 5

                    def action(name, args):
                        return {"steps": [{"id": "a", "tool": name, "arguments": args}], "return": ["a"]}

                    args = {"amount": amount, "receipt": receipt}
                    saved = await call(client, "execute", {"plan": action("yk_payment_with_saved_method", args)})
                    assert saved["a"]["payment"]["save_payment_method"] is True
                    repeated = await call(client, "execute", {"plan": action(
                        "yk_repeat_payment", {**args, "payment_method_id": "test-method"},
                    )})
                    assert repeated["a"]["payment"]["payment_method_id"] == "test-method"
                    audit = await call(client, "execute", {"plan": action("yk_payment_audit", {"payment_id": payment_id})})
                    assert set(audit["a"]) == {"payment", "receipts", "refunds"}
                    captured = await call(client, "execute", {"plan": action("yk_capture_waiting_payment", {})})
                    assert captured["a"]["capture"]["status"] == "succeeded"

                    plan = action("yk_refund_with_receipt", {**args, "payment_id": payment_id})
                    preview = await call(client, "execute", {"plan": plan, "dry_run": True})
                    assert preview["summary"]["would_require_approval"]
                    queued = await call(client, "execute", {"plan": plan})
                    assert queued["status"] == "approval_required" and not refunds

                # The approve route must run the plan in Alice's registry, where the pack was installed.
                approval_id = queued["approval_id"]
                approval_route = url + f"/approvals/{approval_id}/approve"
                running = asyncio.create_task(http.post(approval_route))
                try:
                    await asyncio.wait_for(refund_started.wait(), 3)
                    duplicate = await http.post(url + "/api/execute", headers=account, json={
                        "approval_id": approval_id, "plan": plan,
                    })
                    assert duplicate.status_code == 422 and "executing" in duplicate.json()["error"]
                    assert not refunds
                finally:
                    release_refund.set()
                response = (await running).raise_for_status().json()
                assert response["approval"]["account_id"] == "alice"
                assert response["approval"]["status"] == "executed"
                assert refunds == [{"id": "refund-1", "payment_id": payment_id, **args}]

    asyncio.run(check())
