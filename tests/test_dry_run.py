import asyncio

import httpx
from fastmcp import Client

from gateway.config import GatewayConfig
from gateway.main import create_gateway
from mock_api.main import create_demo_api
from tests.test_gateway import call, serve


def test_dry_run_batch_impact_and_no_side_effects():
    async def check():
        demo = create_demo_api()
        async with serve(demo) as api_url:
            cfg = GatewayConfig(
                openapi_source=api_url + "/openapi.json",
                rest_base_url=api_url,
                poll_interval_secs=0,
                require_approval=True,
                approval_amount_threshold=10000,
            )
            async with serve(create_gateway(config=cfg)) as gw_url:
                async with Client(gw_url + "/mcp") as client, httpx.AsyncClient() as http:
                    # 1. Dry-run list_payments(succeeded) -> for_each create_refund
                    report = await call(
                        client,
                        "execute",
                        {
                            "dry_run": True,
                            "plan": {
                                "steps": [
                                    {"id": "paid", "tool": "list_payments", "arguments": {"status": "succeeded"}},
                                    {
                                        "id": "refunds",
                                        "tool": "create_refund",
                                        "for_each": {"$ref": "paid"},
                                        "arguments": {"body": {"payment_id": {"$item": "id"}, "reason": "Test dry run"}},
                                    },
                                ],
                                "return": ["paid", "refunds"],
                            },
                        },
                    )
                    assert report["dry_run"] is True
                    summary = report["summary"]
                    assert summary["read_calls_executed"] == 1
                    assert summary["mutations_planned"] == 2
                    assert summary["affected_ids"] == ["demo-1", "demo-2"]
                    assert summary["affected_tools"] == ["create_refund"]
                    assert summary["risky_steps_count"] == 2
                    assert summary["would_require_approval"] is True
                    assert len(report["read_results"]["paid"]) == 2
                    # Verify ZERO refunds created and ZERO HITL approvals queued during dry_run
                    assert (await http.get(api_url + "/refunds")).json() == []
                    assert (await http.get(gw_url + "/approvals")).json()["pending_count"] == 0

                    # 2. Dry-run create_payment -> get_receipt -> create_refund chains simulated values
                    chain = await call(
                        client,
                        "execute",
                        {
                            "dry_run": True,
                            "plan": {
                                "steps": [
                                    {"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 4200, "description": "Coffee"}}},
                                    {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}},
                                    {
                                        "id": "ref",
                                        "tool": "create_refund",
                                        "arguments": {
                                            "body": {
                                                "payment_id": {"$ref": "p.id"},
                                                "reason": {"$template": "Refund {r.id}"},
                                            }
                                        },
                                    },
                                ],
                                "return": ["p", "ref"],
                            },
                        },
                    )
                    assert chain["summary"]["mutations_planned"] == 2
                    assert chain["summary"]["total_amount_minor"] == 4200
                    assert chain["planned_mutations"][1]["depends_on"] == ["p", "r"]
                    assert any(t["action"] == "simulated_dependent_read" for t in chain["step_trace"])
                    # Mock API still has only the 3 seed payments
                    assert len((await http.get(api_url + "/payments")).json()) == 3

                    # 3. Dry-run respects `when` conditions against live GET data
                    when_rep = await call(
                        client,
                        "execute",
                        {
                            "dry_run": True,
                            "plan": {
                                "steps": [
                                    {"id": "p1", "tool": "get_payment", "arguments": {"payment_id": "demo-1"}},
                                    {
                                        "id": "cap1",
                                        "tool": "capture_payment",
                                        "when": {"ref": "p1.status", "eq": "pending"},
                                        "arguments": {"payment_id": {"$ref": "p1.id"}},
                                    },
                                    {"id": "p3", "tool": "get_payment", "arguments": {"payment_id": "demo-3"}},
                                    {
                                        "id": "cap3",
                                        "tool": "capture_payment",
                                        "when": {"ref": "p3.status", "eq": "pending"},
                                        "arguments": {"payment_id": {"$ref": "p3.id"}},
                                    },
                                ],
                                "return": ["cap1", "cap3"],
                            },
                        },
                    )
                    assert when_rep["summary"]["steps_skipped"] == 1
                    assert when_rep["summary"]["mutations_planned"] == 1
                    assert when_rep["summary"]["affected_ids"] == ["demo-3"]
                    assert (await http.get(api_url + "/payments/demo-3")).json()["status"] == "pending"

                    # 4. Dry-run expands CustomAction inner mutations
                    await call(
                        client,
                        "save_action",
                        {
                            "name": "pay_and_refund",
                            "description": "Create and refund payment",
                            "input_schema": {
                                "type": "object",
                                "properties": {"amount": {"type": "integer"}},
                                "required": ["amount"],
                            },
                            "plan": {
                                "steps": [
                                    {"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": {"$input": "amount"}}}},
                                    {"id": "r", "tool": "create_refund", "arguments": {"body": {"payment_id": {"$ref": "p.id"}}}},
                                ],
                                "return": ["r"],
                            },
                        },
                    )
                    act_rep = await call(
                        client,
                        "execute",
                        {
                            "dry_run": True,
                            "plan": {
                                "steps": [{"id": "a", "tool": "pay_and_refund", "arguments": {"amount": 15000}}],
                                "return": ["a"],
                            },
                        },
                    )
                    assert act_rep["summary"]["mutations_planned"] == 2
                    assert act_rep["summary"]["affected_tools"] == ["create_payment", "create_refund"]
                    assert act_rep["summary"]["total_amount_minor"] == 15000
                    assert act_rep["summary"]["risky_steps_count"] == 2

                    # 5. Invalid schema arguments fail fast during dry_run
                    bad_msg = await call(
                        client,
                        "execute",
                        {
                            "dry_run": True,
                            "plan": {
                                "steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": -10}}}],
                                "return": ["p"],
                            },
                        },
                        error=True,
                    )
                    assert "Invalid arguments" in bad_msg

    asyncio.run(check())
