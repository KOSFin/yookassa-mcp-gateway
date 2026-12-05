import asyncio
from pathlib import Path

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from gateway.config import GatewayConfig
from gateway.main import create_gateway
from mock_api.main import create_demo_api
from tests.test_gateway import call, serve

YOO_SPEC = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"


def test_role_scopes_and_issued_bearer_tokens():
    async def check():
        demo = create_demo_api()
        async with (
            serve(demo) as api_url,
            serve(create_gateway(config=GatewayConfig(
                openapi_source=api_url + "/openapi.json", rest_base_url=api_url,
                poll_interval_secs=0, admin_api_key="test-admin",
            ))) as gw_url,
        ):
            async with httpx.AsyncClient(headers={"X-Admin-Key": "test-admin"}) as http:
                # 1. Admin creates a read-only custom action and a refund custom action
                (
                    await http.post(
                        gw_url + "/api/actions",
                        json={
                            "name": "readonly_payment_receipt",
                            "description": "Read-only payment and receipt",
                            "input_schema": {
                                "type": "object",
                                "properties": {"payment_id": {"type": "string"}},
                                "required": ["payment_id"],
                            },
                            "plan": {
                                "steps": [
                                    {"id": "p", "tool": "get_payment", "arguments": {"payment_id": {"$input": "payment_id"}}},
                                    {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}},
                                ],
                                "return": ["p", "r"],
                            },
                        },
                    )
                ).raise_for_status()
                (
                    await http.post(
                        gw_url + "/api/actions",
                        json={
                            "name": "mutating_refund_action",
                            "description": "Refund action",
                            "input_schema": {
                                "type": "object",
                                "properties": {"payment_id": {"type": "string"}},
                                "required": ["payment_id"],
                            },
                            "plan": {
                                "steps": [
                                    {"id": "ref", "tool": "create_refund", "arguments": {"body": {"payment_id": {"$input": "payment_id"}}}},
                                ],
                                "return": ["ref"],
                            },
                        },
                    )
                ).raise_for_status()

                # 2. Issue tokens for analyst and support agents
                analyst_res = (
                    await http.post(gw_url + "/agents", json={"name": "BI-Аналитик", "role": "analyst"})
                ).raise_for_status().json()
                support_res = (
                    await http.post(gw_url + "/agents", json={"name": "Бот поддержки", "role": "support"})
                ).raise_for_status().json()
                analyst_token = analyst_res["token"]
                support_token = support_res["token"]

                # 3. Analyst connects over Streamable HTTP with Bearer token:
                #    - sees ONLY GET tools + readonly_payment_receipt (NOT create_payment / mutating_refund_action)
                #    - cannot execute create_payment or call save_action
                async with Client(
                    StreamableHttpTransport(
                        url=gw_url + "/mcp",
                        headers={"Authorization": f"Bearer {analyst_token}"},
                    )
                ) as analyst_mcp:
                    visible = await call(analyst_mcp, "search", {})
                    names = {t["name"] for t in visible["result"]}
                    assert "get_payment" in names
                    assert "readonly_payment_receipt" in names
                    assert "create_payment" not in names
                    assert "create_refund" not in names
                    assert "mutating_refund_action" not in names

                    code_names = set(
                        (
                            await call(
                                analyst_mcp,
                                "search",
                                {"code": '[t["name"] for t in tools]'},
                            )
                        )["result"]
                    )
                    assert code_names == names

                    # Analyst CAN execute the read-only custom action
                    ro = await call(
                        analyst_mcp,
                        "execute",
                        {"plan": {"steps": [{"id": "x", "tool": "readonly_payment_receipt", "arguments": {"payment_id": "demo-1"}}], "return": ["x"]}},
                    )
                    assert ro["x"]["r"]["id"] == "receipt-1"

                    # Analyst CANNOT execute mutating tools or save_action
                    err_exec = await call(
                        analyst_mcp,
                        "execute",
                        {"plan": {"steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 100}}}], "return": ["p"]}},
                        error=True,
                    )
                    assert "Доступ запрещён для роли 'analyst'" in err_exec

                    err_save = await call(
                        analyst_mcp,
                        "save_action",
                        {
                            "name": "hack_act",
                            "description": "nope",
                            "input_schema": {"type": "object", "properties": {}},
                            "plan": {"steps": [{"id": "p", "tool": "list_payments"}], "return": ["p"]},
                        },
                        error=True,
                    )
                    assert "не имеет прав" in err_save

                # 4. Support agent connects over Streamable HTTP:
                #    - allowed <= 50000 kopecks, blocked > 50000 kopecks
                async with Client(
                    StreamableHttpTransport(
                        url=gw_url + "/mcp",
                        headers={"Authorization": f"Bearer {support_token}"},
                    )
                ) as support_mcp:
                    ok_pay = await call(
                        support_mcp,
                        "execute",
                        {"plan": {"steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 12000}}}], "return": ["p"]}},
                    )
                    assert ok_pay["p"]["amount"] == 12000

                    too_big = await call(
                        support_mcp,
                        "execute",
                        {"plan": {"steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 60000}}}], "return": ["p"]}},
                        error=True,
                    )
                    assert "превышает лимит роли" in too_big

                # 5. Check /roles, /metrics agent attribution, and revoking token
                roles = (await http.get(gw_url + "/roles")).raise_for_status().json()["roles"]
                by_role = {r["name"]: r["allowed_tools_count"] for r in roles}
                assert by_role["analyst"] < by_role["admin"]

                metrics = (await http.get(gw_url + "/metrics")).raise_for_status().json()
                assert any(
                    ev["agent_name"] == "BI-Аналитик" and ev["agent_role"] == "analyst"
                    for ev in metrics["events"]
                )
                assert any(
                    ev["agent_name"] == "Бот поддержки" and ev["agent_role"] == "support"
                    for ev in metrics["events"]
                )

                (await http.delete(f"{gw_url}/agents/{analyst_res['agent']['id']}")).raise_for_status()
                async with Client(
                    StreamableHttpTransport(
                        url=gw_url + "/mcp",
                        headers={"Authorization": f"Bearer {analyst_token}"},
                    )
                ) as revoked_mcp:
                    revoked_err = await call(revoked_mcp, "search", {}, error=True)
                    assert "Неверный или отозванный" in revoked_err

    asyncio.run(check())


def test_support_role_hides_yookassa_payouts_and_webhooks():
    async def check():
        demo = create_demo_api()
        async with serve(demo) as api_url:
            cfg = GatewayConfig(
                openapi_source=str(YOO_SPEC),
                rest_base_url=api_url,
                poll_interval_secs=0,
                agent_tokens="sup-secret=support",
            )
            async with serve(create_gateway(config=cfg)) as gw_url:
                # Without token -> rejected when AGENT_TOKENS strict_auth is set
                async with Client(gw_url + "/mcp") as unauth:
                    err = await call(unauth, "search", {}, error=True)
                    assert "Требуется заголовок Authorization" in err

                async with Client(
                    StreamableHttpTransport(
                        url=gw_url + "/mcp",
                        headers={"Authorization": "Bearer sup-secret"},
                    )
                ) as sup:
                    res = await call(sup, "search", {})
                    names = {t["name"] for t in res["result"]}
                    assert "post_payments" in names
                    assert "get_payouts_search" not in names
                    assert "delete_webhooks_webhook_id" not in names

    asyncio.run(check())
