import asyncio
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator
from pydantic_monty import AsyncMonty

from gateway.codemode import search_catalog
from gateway.compiler import compile_openapi, fetch_openapi, load_openapi
from gateway.registry import ToolRegistry

YOO_SPEC = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"


def test_yookassa_catalog_compiles_all_operations_without_network():
    def no_network(request):
        pytest.fail(f"Unexpected network call: {request.url}")

    async def check():
        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(no_network)) as http,
            AsyncMonty(max_processes=1, request_timeout=2) as monty,
        ):
            document = await load_openapi(str(YOO_SPEC), http)
            catalog = compile_openapi(document)
            assert document["openapi"] == "3.0.2"
            assert len(catalog.tools) == 36
            assert catalog.skipped == {}

            for tool in catalog.tools:
                Draft202012Validator.check_schema(tool.input_schema)
                if tool.response_schema is not None:
                    Draft202012Validator.check_schema(tool.response_schema)

            registry = ToolRegistry("http://demo.test", http)
            registry.replace(catalog.tools)

            payment_read = registry.get("get_payments_payment_id")
            assert payment_read.path == "/payments/{payment_id}"
            assert payment_read.method == "GET"
            assert payment_read.input_schema["required"] == ["payment_id"]
            assert payment_read.response_schema["$defs"]
            assert "limit" in registry.get("get_payments").input_schema["properties"]

            payment_create = registry.get("post_payments")
            assert payment_create.method == "POST"
            assert payment_create.tags == ("Payments",)
            assert "Idempotence-Key" in payment_create.input_schema["properties"]
            assert "Idempotence-Key" not in payment_create.input_schema["required"]
            assert payment_create.input_schema["required"] == ["body"]
            idemp_param = next(p for p in payment_create.parameters if p.name == "Idempotence-Key")
            assert idemp_param.auto_idempotence is True

            payouts_search = registry.get("get_payouts_search")
            meta_param = next(p for p in payouts_search.parameters if p.name == "metadata")
            assert meta_param.location == "query"
            assert meta_param.style == "deepObject"
            assert meta_param.explode is True

            # Validate polymorphic oneOf + discriminator payload on post_payments (confirmation.type == "redirect")
            Draft202012Validator(payment_create.input_schema).validate(
                {
                    "body": {
                        "amount": {"value": "150.00", "currency": "RUB"},
                        "capture": True,
                        "confirmation": {"type": "redirect", "return_url": "https://example.com/return"},
                        "receipt": {
                            "customer": {"email": "user@example.com"},
                            "items": [
                                {
                                    "description": "Coffee",
                                    "quantity": 1,
                                    "amount": {"value": "150.00", "currency": "RUB"},
                                    "vat_code": 1,
                                }
                            ],
                        },
                    }
                }
            )

            assert await search_catalog(
                '[t["name"] for t in tools if t["name"] == "get_payments"]', registry, monty
            ) == ["get_payments"]

    asyncio.run(check())


def test_parameter_override_and_recursive_body():
    document = {
        "openapi": "3.1.0",
        "paths": {
            "/items/{id}": {
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                "post": {
                    "operationId": "store_item",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                    "requestBody": {"$ref": "#/components/requestBodies/Item"},
                    "responses": {"201": {"$ref": "#/components/responses/Item"}},
                },
            }
        },
        "components": {
            "requestBodies": {
                "Item": {
                    "required": True,
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Item"}}},
                }
            },
            "responses": {
                "Item": {
                    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Item"}}},
                }
            },
            "schemas": {
                "Item": {
                    "type": "object",
                    "properties": {"child": {"$ref": "#/components/schemas/Item"}},
                }
            },
        },
    }
    (tool,) = compile_openapi(document).tools
    assert tool.name == "store_item"
    assert tool.input_schema["properties"]["id"] == {"type": "integer"}
    assert tool.input_schema["required"] == ["body", "id"]
    Draft202012Validator(tool.input_schema).validate({"id": 1, "body": {"child": {}}})
    Draft202012Validator(tool.response_schema).validate({"child": {"child": {}}})


def test_blocked_headers_handling():
    document = {
        "openapi": "3.1.0",
        "paths": {
            "/protected": {
                "get": {
                    "operationId": "protected_op",
                    "parameters": [
                        {"name": "Authorization", "in": "header", "required": True, "schema": {"type": "string"}}
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/public": {
                "get": {
                    "operationId": "public_op",
                    "parameters": [
                        {"name": "Cookie", "in": "header", "required": False, "schema": {"type": "string"}},
                        {"name": "X-Request-Id", "in": "header", "required": False, "schema": {"type": "string"}},
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    }
    comp = compile_openapi(document)
    assert [t.name for t in comp.tools] == ["public_op"]
    assert "Cookie" not in comp.tools[0].input_schema["properties"]
    assert "X-Request-Id" in comp.tools[0].input_schema["properties"]
    assert comp.skipped == {"GET /protected": "Blocked required header parameter: Authorization"}


def test_fetch_openapi_etag_not_modified():
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={"openapi": "3.1.0", "paths": {}},
                headers={"ETag": '"v1"'},
            )
        assert request.headers.get("If-None-Match") == '"v1"'
        return httpx.Response(304, headers={"ETag": '"v1"'})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            first = await fetch_openapi("http://spec.test/openapi.json", http)
            assert not first.not_modified
            assert first.etag == '"v1"'
            second = await fetch_openapi("http://spec.test/openapi.json", http, etag=first.etag)
            assert second.not_modified
            assert second.document is None

    asyncio.run(check())
