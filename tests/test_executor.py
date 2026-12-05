import asyncio

import httpx
import pytest
from pydantic import ValidationError

from gateway.compiler import compile_openapi
from gateway.executor import MAX_FOREACH_ITEMS, MAX_TOTAL_CALLS, Plan, execute_plan
from gateway.registry import ToolRegistry


def _build_registry(handler) -> ToolRegistry:
    doc = {
        "openapi": "3.1.0",
        "paths": {
            "/items": {
                "get": {"operationId": "list_items", "responses": {"200": {"description": "OK"}}},
            },
            "/items/{id}": {
                "get": {
                    "operationId": "get_item",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/logs": {
                "post": {
                    "operationId": "write_log",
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


def test_plan_schema_and_validation_errors():
    # JSON schema generation works cleanly for FastMCP
    schema = Plan.model_json_schema()
    assert "steps" in schema["properties"]
    assert "return" in schema["properties"]

    bad_plans = [
        # Forward reference
        {"steps": [{"id": "a", "tool": "get_item", "arguments": {"id": {"$ref": "b.id"}}}], "return": ["a"]},
        # Duplicate step ID
        {"steps": [{"id": "a", "tool": "list_items"}] * 2, "return": ["a"]},
        # Unknown return ID
        {"steps": [{"id": "a", "tool": "list_items"}], "return": ["b"]},
        # $item outside for_each
        {"steps": [{"id": "a", "tool": "get_item", "arguments": {"id": {"$item": "id"}}}], "return": ["a"]},
        # {@item} in $template outside for_each
        {
            "steps": [{"id": "a", "tool": "write_log", "arguments": {"body": {"msg": {"$template": "{@item}"}}}}],
            "return": ["a"],
        },
        # when with zero operators
        {
            "steps": [
                {"id": "a", "tool": "list_items"},
                {"id": "b", "tool": "list_items", "when": {"ref": "a.ok"}},
            ],
            "return": ["b"],
        },
        # when with two operators
        {
            "steps": [
                {"id": "a", "tool": "list_items"},
                {"id": "b", "tool": "list_items", "when": {"ref": "a.ok", "eq": True, "exists": True}},
            ],
            "return": ["b"],
        },
        # Forward ref in when
        {
            "steps": [{"id": "a", "tool": "list_items", "when": {"ref": "b.ok", "eq": True}}],
            "return": ["a"],
        },
    ]
    for bad in bad_plans:
        with pytest.raises(ValidationError):
            Plan.model_validate(bad)


def test_ref_default_template_and_when_operators():
    recorded = []

    def handler(request):
        recorded.append((request.method, request.url.path, request.content.decode()))
        if request.url.path == "/items":
            return httpx.Response(
                200,
                json={"active": False, "flag": None, "status": "pending", "items": [{"id": "i1"}]},
            )
        return httpx.Response(200, json={"logged": True})

    async def check():
        registry = _build_registry(handler)
        async with registry.http:
            plan = Plan.model_validate(
                {
                    "steps": [
                        {"id": "init", "tool": "list_items"},
                        {
                            "id": "skip_eq_true",
                            "tool": "list_items",
                            "when": {"ref": "init.active", "eq": True},
                        },
                        {
                            "id": "run_eq_false",
                            "tool": "write_log",
                            "when": {"ref": "init.active", "eq": False},
                            "arguments": {
                                "body": {
                                    "note": {"$template": "First={init.items.0.id}, active={init.active}"},
                                    "fallback": {"$ref": "skip_eq_true.missing", "default": "used-default"},
                                }
                            },
                        },
                        {
                            "id": "run_eq_none",
                            "tool": "list_items",
                            "when": {"ref": "init.flag", "eq": None},
                        },
                        {
                            "id": "run_in",
                            "tool": "list_items",
                            "when": {"ref": "init.status", "in": ["pending", "waiting"]},
                        },
                        {
                            "id": "skip_exists",
                            "tool": "list_items",
                            "when": {"ref": "skip_eq_true.id", "exists": True},
                        },
                        {
                            "id": "run_not_exists",
                            "tool": "list_items",
                            "when": {"ref": "skip_eq_true.id", "exists": False},
                        },
                    ],
                    "return": [
                        "skip_eq_true",
                        "run_eq_false",
                        "run_eq_none",
                        "run_in",
                        "skip_exists",
                        "run_not_exists",
                    ],
                }
            )
            out = await execute_plan(plan, registry)
            assert out["skip_eq_true"] == {"skipped": True}
            assert out["run_eq_false"] == {"logged": True}
            assert out["run_eq_none"]["status"] == "pending"
            assert out["run_in"]["status"] == "pending"
            assert out["skip_exists"] == {"skipped": True}
            assert out["run_not_exists"]["status"] == "pending"
            assert '"First=i1, active=false"' in recorded[1][2]
            assert '"used-default"' in recorded[1][2]

    asyncio.run(check())


def test_foreach_template_and_on_error_continue():
    def handler(request):
        if request.url.path == "/items":
            return httpx.Response(
                200,
                json={
                    "ids": ["ok-1", "fail-2", "ok-3"],
                    "objs": [{"id": "a1", "n": 10}, {"id": "a2", "n": 20}],
                },
            )
        if request.url.path == "/items/fail-2":
            return httpx.Response(404, json={"detail": "Not found"})
        if request.url.path.startswith("/items/"):
            item_id = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"id": item_id, "ok": True})
        return httpx.Response(200, json={"body": request.content.decode()})

    async def check():
        registry = _build_registry(handler)
        async with registry.http:
            # for_each with scalar $item + on_error="continue", and object $item + $template
            plan = Plan.model_validate(
                {
                    "steps": [
                        {"id": "src", "tool": "list_items"},
                        {
                            "id": "fetched",
                            "tool": "get_item",
                            "for_each": {"$ref": "src.ids"},
                            "on_error": "continue",
                            "arguments": {"id": {"$item": ""}},
                        },
                        {
                            "id": "logged",
                            "tool": "write_log",
                            "for_each": {"$ref": "src.objs"},
                            "arguments": {
                                "body": {
                                    "id": {"$item": "id"},
                                    "msg": {"$template": "Item {@item.id} count={@item.n}"},
                                }
                            },
                        },
                    ],
                    "return": ["fetched", "logged"],
                }
            )
            out = await execute_plan(plan, registry)
            assert out["fetched"][0] == {"id": "ok-1", "ok": True}
            assert "HTTP 404: Not found" in out["fetched"][1]["error"]
            assert out["fetched"][2] == {"id": "ok-3", "ok": True}
            assert len(out["logged"]) == 2
            assert '"Item a1 count=10"' in out["logged"][0]["body"]

            # Non-list for_each fails
            bad_target = Plan.model_validate(
                {
                    "steps": [
                        {"id": "src", "tool": "list_items"},
                        {
                            "id": "loop",
                            "tool": "get_item",
                            "for_each": {"$ref": "src"},
                            "arguments": {"id": {"$item": ""}},
                        },
                    ],
                    "return": ["loop"],
                }
            )
            with pytest.raises(ValueError, match="for_each target must be a list"):
                await execute_plan(bad_target, registry)

    asyncio.run(check())


def test_foreach_and_total_call_limits():
    def handler(request):
        if request.url.path == "/items":
            return httpx.Response(
                200,
                json={
                    "too_many": list(range(MAX_FOREACH_ITEMS + 1)),
                    "batch_40": [f"i{i}" for i in range(40)],
                },
            )
        return httpx.Response(200, json={"ok": True})

    async def check():
        registry = _build_registry(handler)
        async with registry.http:
            over_items = Plan.model_validate(
                {
                    "steps": [
                        {"id": "src", "tool": "list_items"},
                        {
                            "id": "loop",
                            "tool": "get_item",
                            "for_each": {"$ref": "src.too_many"},
                            "arguments": {"id": "x"},
                        },
                    ],
                    "return": ["loop"],
                }
            )
            with pytest.raises(ValueError, match="exceeds limit"):
                await execute_plan(over_items, registry)

            # 1 + 40 + 40 + 40 = 121 > MAX_TOTAL_CALLS (100)
            over_budget = Plan.model_validate(
                {
                    "steps": [
                        {"id": "src", "tool": "list_items"},
                        {"id": "b1", "tool": "get_item", "for_each": {"$ref": "src.batch_40"}, "arguments": {"id": {"$item": ""}}},
                        {"id": "b2", "tool": "get_item", "for_each": {"$ref": "src.batch_40"}, "arguments": {"id": {"$item": ""}}},
                        {"id": "b3", "tool": "get_item", "for_each": {"$ref": "src.batch_40"}, "arguments": {"id": {"$item": ""}}},
                    ],
                    "return": ["b3"],
                }
            )
            with pytest.raises(ValueError, match=f"maximum call budget \\({MAX_TOTAL_CALLS}\\)"):
                await execute_plan(over_budget, registry)

    asyncio.run(check())
