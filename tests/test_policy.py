import asyncio

import httpx
from fastmcp import Client

from gateway.actions import CustomAction
from gateway.compiler import compile_openapi
from gateway.config import GatewayConfig
from gateway.executor import Plan
from gateway.main import create_gateway
from gateway.policy import ApprovalPolicy
from gateway.registry import ToolRegistry
from mock_api.main import create_demo_api
from tests.test_gateway import call, serve


def test_approval_policy_inspects_risky_steps_and_custom_actions():
    doc = {
        "openapi": "3.1.0",
        "paths": {
            "/payments": {
                "post": {
                    "operationId": "create_payment",
                    "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object"}}}},
                    "responses": {"201": {"description": "OK"}},
                }
            },
            "/refunds": {
                "post": {
                    "operationId": "create_refund",
                    "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object"}}}},
                    "responses": {"201": {"description": "OK"}},
                }
            },
            "/webhooks/{id}": {
                "delete": {
                    "operationId": "delete_webhook",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"204": {"description": "OK"}},
                }
            },
        },
    }

    async def check():
        async with httpx.AsyncClient() as http:
            registry = ToolRegistry("http://demo.test", http)
            registry.replace(compile_openapi(doc).tools)
            registry.register_action(
                CustomAction(
                    name="undo_wrapper",
                    description="Wrapper around create_refund",
                    tags=("Custom",),
                    input_schema={"type": "object", "properties": {"pid": {"type": "string"}}},
                    plan={
                        "steps": [{"id": "r", "tool": "create_refund", "arguments": {"body": {"payment_id": {"$input": "pid"}}}}],
                        "return": ["r"],
                    },
                )
            )
            policy = ApprovalPolicy(enabled=True, amount_threshold=10000)

            small_payment = Plan.model_validate(
                {"steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 500}}}], "return": ["p"]}
            )
            assert policy.inspect_plan(small_payment, registry) == []

            large_payment = Plan.model_validate(
                {"steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 15000}}}], "return": ["p"]}
            )
            assert len(policy.inspect_plan(large_payment, registry)) == 1

            yoo_large_payment = Plan.model_validate(
                {
                    "steps": [
                        {
                            "id": "p",
                            "tool": "create_payment",
                            "arguments": {"body": {"amount": {"value": "500.00", "currency": "RUB"}}},
                        }
                    ],
                    "return": ["p"],
                }
            )
            assert len(policy.inspect_plan(yoo_large_payment, registry)) == 1

            delete_plan = Plan.model_validate(
                {"steps": [{"id": "d", "tool": "delete_webhook", "arguments": {"id": "wh-1"}}], "return": ["d"]}
            )
            assert "DELETE" in policy.inspect_plan(delete_plan, registry)[0].reason

            wrapped_refund = Plan.model_validate(
                {"steps": [{"id": "w", "tool": "undo_wrapper", "arguments": {"pid": "demo-1"}}], "return": ["w"]}
            )
            findings = policy.inspect_plan(wrapped_refund, registry)
            assert len(findings) == 1
            assert findings[0].tool == "create_refund"

    asyncio.run(check())


def test_hitl_approval_workflow_over_streamable_http():
    async def check():
        demo = create_demo_api()
        async with serve(demo) as url:
            cfg = GatewayConfig(
                openapi_source=url + "/openapi.json",
                rest_base_url=url,
                poll_interval_secs=0,
                require_approval=True,
                approval_amount_threshold=10000,
            )
            async with serve(create_gateway(config=cfg)) as gw_url:
                async with Client(gw_url + "/mcp") as client, httpx.AsyncClient() as http:
                    # 1. Small safe payment runs immediately without approval
                    small = await call(
                        client,
                        "execute",
                        {"plan": {"steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 1500}}}], "return": ["p"]}},
                    )
                    assert small["p"]["amount"] == 1500

                    # 2. Refund triggers approval_required and does NOT execute yet
                    refund_plan = {
                        "steps": [{"id": "ref", "tool": "create_refund", "arguments": {"body": {"payment_id": "demo-1"}}}],
                        "return": ["ref"],
                    }
                    blocked = await call(client, "execute", {"plan": refund_plan})
                    assert blocked["status"] == "approval_required"
                    approval_id = blocked["approval_id"]
                    assert (await http.get(url + "/payments/demo-1")).json()["status"] == "succeeded"

                    # 3. Approve with execute=false, check tampered plan is rejected, then execute with approval_id
                    (await http.post(f"{gw_url}/approvals/{approval_id}/approve", json={"execute": False})).raise_for_status()
                    tampered_plan = {
                        "steps": [{"id": "ref", "tool": "create_refund", "arguments": {"body": {"payment_id": "demo-2"}}}],
                        "return": ["ref"],
                    }
                    err_msg = await call(client, "execute", {"plan": tampered_plan, "approval_id": approval_id}, error=True)
                    assert "hash" in err_msg

                    executed = await call(client, "execute", {"plan": refund_plan, "approval_id": approval_id})
                    assert executed["ref"]["payment_id"] == "demo-1"
                    assert (await http.get(url + "/payments/demo-1")).json()["status"] == "refunded"

                    # Replay of same approval_id is blocked
                    replay_err = await call(client, "execute", {"plan": refund_plan, "approval_id": approval_id}, error=True)
                    assert "executed" in replay_err

                    # 4. Large payment (>= 10000) -> approve and execute directly from /approvals/{id}/approve
                    large_plan = {
                        "steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 25000}}}],
                        "return": ["p"],
                    }
                    blocked2 = await call(client, "execute", {"plan": large_plan})
                    assert blocked2["status"] == "approval_required"
                    app_res = (await http.post(f"{gw_url}/approvals/{blocked2['approval_id']}/approve")).raise_for_status().json()
                    assert app_res["approval"]["status"] == "executed"
                    assert app_res["result"]["p"]["amount"] == 25000

                    # 5. Reject workflow + live /policy toggle
                    blocked3 = await call(client, "execute", {"plan": large_plan})
                    rej_res = (await http.post(f"{gw_url}/approvals/{blocked3['approval_id']}/reject")).raise_for_status().json()
                    assert rej_res["approval"]["status"] == "rejected"

                    pol = (await http.post(f"{gw_url}/policy", json={"enabled": False})).raise_for_status().json()
                    assert pol["enabled"] is False
                    direct_large = await call(client, "execute", {"plan": large_plan})
                    assert direct_large["p"]["amount"] == 25000

    asyncio.run(check())
