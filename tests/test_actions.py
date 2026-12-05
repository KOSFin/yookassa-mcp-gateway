import asyncio

import httpx
import pytest
from pydantic import ValidationError

from gateway.actions import ActionStore, CustomAction
from gateway.compiler import compile_openapi
from gateway.executor import MAX_TOTAL_CALLS, Plan, execute_plan
from gateway.registry import ToolRegistry


def _build_registry(handler) -> ToolRegistry:
    doc = {
        "openapi": "3.1.0",
        "paths": {
            "/payments/{payment_id}": {
                "get": {
                    "operationId": "get_payment",
                    "parameters": [
                        {"name": "payment_id", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/receipts/{receipt_id}": {
                "get": {
                    "operationId": "get_receipt",
                    "parameters": [
                        {"name": "receipt_id", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/notes": {
                "post": {
                    "operationId": "post_note",
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    }
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    registry = ToolRegistry("http://demo.test", http)
    registry.replace(compile_openapi(doc).tools)
    return registry


def test_action_store_persistence(tmp_path):
    store = ActionStore(tmp_path)
    assert store.load_all() == []

    action = CustomAction(
        name="payment_with_receipt",
        description="Fetch payment and its receipt",
        tags=("Payments", "Custom"),
        input_schema={
            "type": "object",
            "properties": {"payment_id": {"type": "string"}},
            "required": ["payment_id"],
            "additionalProperties": False,
        },
        plan={
            "steps": [
                {"id": "p", "tool": "get_payment", "arguments": {"payment_id": {"$input": "payment_id"}}},
                {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}},
            ],
            "return": ["p", "r"],
        },
    )
    path = store.save(action)
    assert path.exists()

    loaded = store.load_all()
    assert len(loaded) == 1
    assert loaded[0].name == "payment_with_receipt"
    assert loaded[0].tags == ("Payments", "Custom")

    assert store.delete("payment_with_receipt") is True
    assert store.delete("payment_with_receipt") is False
    assert store.load_all() == []


def test_custom_action_execution_nesting_reload_survival_and_guards():
    posted_notes = []

    def handler(request):
        if request.url.path == "/payments/p-1":
            return httpx.Response(200, json={"id": "p-1", "receipt_id": "rc-1", "amount": 500})
        if request.url.path == "/payments/p-2":
            return httpx.Response(200, json={"id": "p-2", "receipt_id": "rc-2", "amount": 900})
        if request.url.path == "/receipts/rc-1":
            return httpx.Response(200, json={"id": "rc-1", "amount": 500})
        if request.url.path == "/receipts/rc-2":
            return httpx.Response(200, json={"id": "rc-2", "amount": 900})
        if request.url.path == "/notes":
            posted_notes.append(request.content.decode())
            return httpx.Response(200, json={"saved": True, "ids": ["p-1", "p-2"]})
        return httpx.Response(404)

    async def check():
        registry = _build_registry(handler)
        async with registry.http:
            # 1. Normal plans cannot use $input
            with pytest.raises(ValidationError, match="\\$input is only allowed inside custom action plans"):
                Plan.model_validate(
                    {
                        "steps": [{"id": "p", "tool": "get_payment", "arguments": {"payment_id": {"$input": "id"}}}],
                        "return": ["p"],
                    }
                )

            # 2. Cannot overwrite OpenAPI tool
            with pytest.raises(ValueError, match="Cannot overwrite OpenAPI tool"):
                registry.register_action(
                    CustomAction(
                        name="get_payment",
                        description="bad",
                        tags=("Custom",),
                        input_schema={"type": "object", "properties": {}},
                        plan={"steps": [{"id": "n", "tool": "post_note", "arguments": {"body": {}}}], "return": ["n"]},
                    )
                )

            # 3. Unknown $input key rejected
            with pytest.raises(ValueError, match="Unknown \\$input parameter"):
                registry.register_action(
                    CustomAction(
                        name="bad_input_ref",
                        description="bad",
                        tags=("Custom",),
                        input_schema={"type": "object", "properties": {"a": {"type": "string"}}},
                        plan={
                            "steps": [{"id": "p", "tool": "get_payment", "arguments": {"payment_id": {"$input": "missing"}}}],
                            "return": ["p"],
                        },
                    )
                )

            # 4. Register valid action with $input and {@input.*} template
            act1 = CustomAction(
                name="payment_with_note",
                description="Read payment, receipt, and log formatted note",
                tags=("Payments", "Custom"),
                input_schema={
                    "type": "object",
                    "properties": {
                        "payment_id": {"type": "string"},
                        "label": {"type": "string"},
                    },
                    "required": ["payment_id"],
                    "additionalProperties": False,
                },
                plan={
                    "steps": [
                        {"id": "p", "tool": "get_payment", "arguments": {"payment_id": {"$input": "payment_id"}}},
                        {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}},
                        {
                            "id": "note",
                            "tool": "post_note",
                            "arguments": {
                                "body": {
                                    "msg": {"$template": "{@input.label}: {r.id}"},
                                    "opt": {"$input": "label", "default": "fallback"},
                                }
                            },
                        },
                    ],
                    "return": ["r", "note"],
                },
            )
            tool = registry.register_action(act1)
            assert tool.source == "custom"
            assert tool.method == "ACTION"

            # 5. Survives OpenAPI catalog replace()
            current_openapi = registry.list_openapi()
            registry.replace(current_openapi)
            assert registry.get("payment_with_note").source == "custom"

            # 6. Execute custom action inside a plan (including for_each over custom action!)
            act2 = CustomAction(
                name="batch_payment_notes",
                description="Run payment_with_note for a list of payment IDs",
                tags=("Custom",),
                input_schema={
                    "type": "object",
                    "properties": {"ids": {"type": "array", "items": {"type": "string"}}},
                    "required": ["ids"],
                    "additionalProperties": False,
                },
                plan={
                    "steps": [
                        {
                            "id": "p1",
                            "tool": "payment_with_note",
                            "arguments": {"payment_id": "p-1", "label": "single"},
                        },
                        {
                            "id": "n2",
                            "tool": "post_note",
                            "arguments": {"body": {"ids": {"$input": "ids"}}},
                        },
                    ],
                    "return": ["p1", "n2"],
                },
            )
            registry.register_action(act2)

            plan = Plan.model_validate(
                {
                    "steps": [
                        {"id": "res", "tool": "batch_payment_notes", "arguments": {"ids": ["p-1", "p-2"]}},
                        {
                            "id": "foreach_custom",
                            "tool": "payment_with_note",
                            "for_each": {"$ref": "res.n2.ids"},
                            "arguments": {"payment_id": {"$item": ""}, "label": "batch"},
                        },
                    ],
                    "return": ["res", "foreach_custom"],
                }
            )
            out = await execute_plan(plan, registry)
            assert out["res"]["p1"]["r"]["id"] == "rc-1"
            assert [item["r"]["id"] for item in out["foreach_custom"]] == ["rc-1", "rc-2"]
            assert '"single: rc-1"' in posted_notes[0]

            # 7. Circular dependency across custom actions rejected
            registry.register_action(
                CustomAction(
                    name="step_x",
                    description="calls payment_with_note",
                    tags=("Custom",),
                    input_schema={"type": "object", "properties": {}},
                    plan={
                        "steps": [{"id": "x", "tool": "payment_with_note", "arguments": {"payment_id": "p-1", "label": "x"}}],
                        "return": ["x"],
                    },
                )
            )
            # Re-registering payment_with_note to depend on step_x creates cycle payment_with_note -> step_x -> payment_with_note
            with pytest.raises(ValueError, match="Circular custom action dependency"):
                registry.register_action(
                    CustomAction(
                        name="payment_with_note",
                        description="cyclic",
                        tags=("Custom",),
                        input_schema={"type": "object", "properties": {}},
                        plan={
                            "steps": [{"id": "x", "tool": "step_x", "arguments": {}}],
                            "return": ["x"],
                        },
                    )
                )

            # 8. Shared budget across nested custom action calls (MAX_TOTAL_CALLS = 100)
            registry.register_action(
                CustomAction(
                    name="heavy_35",
                    description="35 REST calls per invocation",
                    tags=("Custom",),
                    input_schema={"type": "object", "properties": {}},
                    plan={
                        "steps": [{"id": f"s{i}", "tool": "get_payment", "arguments": {"payment_id": "p-1"}} for i in range(35)],
                        "return": ["s0"],
                    },
                )
            )
            over_budget = Plan.model_validate(
                {
                    "steps": [
                        {"id": "a", "tool": "heavy_35", "arguments": {}},
                        {"id": "b", "tool": "heavy_35", "arguments": {}},
                        {"id": "c", "tool": "heavy_35", "arguments": {}},
                    ],
                    "return": ["c"],
                }
            )
            with pytest.raises(ValueError, match=f"maximum call budget \\({MAX_TOTAL_CALLS}\\)"):
                await execute_plan(over_budget, registry)

    asyncio.run(check())
