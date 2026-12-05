import asyncio
from collections import Counter
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator
from pydantic_monty import AsyncMonty

from gateway.codemode import search_catalog
from gateway.compiler import compile_openapi, load_openapi
from gateway.registry import ToolRegistry

YOO_SPEC = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"


def test_yookassa_catalog_without_rest_requests():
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
            assert len(catalog.tools) == 21
            assert Counter(catalog.skipped.values()) == {
                "Required header parameter: Idempotence-Key": 14,
                "Unsupported serialization for query parameter: metadata": 1,
            }
            registry = ToolRegistry("http://demo.test", http)
            registry.replace(catalog.tools)
            payment = registry.get("get_payments_payment_id")
            assert payment.path == "/payments/{payment_id}"
            assert payment.method == "GET"
            assert payment.input_schema["required"] == ["payment_id"]
            assert payment.response_schema["$defs"]
            assert "limit" in registry.get("get_payments").input_schema["properties"]
            assert await search_catalog(
                '[t["name"] for t in tools if t["name"] == "get_payments"]', registry, monty
            ) == ["get_payments"]

    asyncio.run(check())


def test_parameter_override_and_recursive_body():
    document = {
        "openapi": "3.1.0",
        "paths": {"/items/{id}": {
            "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
            "post": {
                "operationId": "store_item",
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}],
                "requestBody": {"$ref": "#/components/requestBodies/Item"},
                "responses": {"201": {"$ref": "#/components/responses/Item"}},
            },
        }},
        "components": {
            "requestBodies": {"Item": {"required": True, "content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/Item"}}
            }}},
            "responses": {"Item": {"content": {
                "application/json": {"schema": {"$ref": "#/components/schemas/Item"}}
            }}},
            "schemas": {"Item": {"type": "object", "properties": {
                "child": {"$ref": "#/components/schemas/Item"},
            }}},
        },
    }
    tool, = compile_openapi(document).tools
    assert tool.name == "store_item"
    assert tool.input_schema["properties"]["id"] == {"type": "integer"}
    assert tool.input_schema["required"] == ["body", "id"]
    Draft202012Validator(tool.input_schema).validate({"id": 1, "body": {"child": {}}})
    Draft202012Validator(tool.response_schema).validate({"child": {"child": {}}})


def test_http_call_uses_configured_api_and_does_not_follow_redirects():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "http://other.test"})

    async def check():
        document = {
            "openapi": "3.1.0",
            "servers": [{"url": "http://other.test"}],
            "paths": {"/items/{id}": {"get": {
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                    {"name": "q", "in": "query", "schema": {"type": "array", "items": {"type": "string"}}},
                ],
                "responses": {"200": {"description": "OK"}},
            }}},
        }
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), follow_redirects=True
        ) as http:
            registry = ToolRegistry("http://demo.test/api", http)
            registry.replace(compile_openapi(document).tools)
            with pytest.raises(ValueError, match="Invalid path segment"):
                await registry.call("get_items_id", {"id": "../other"})
            with pytest.raises(ValueError, match="HTTP 307"):
                await registry.call("get_items_id", {"id": "test?#", "q": ["x&y", "z"]})
        request, = requests
        assert request.url.host == "demo.test"
        assert request.url.raw_path.split(b"?")[0] == b"/api/items/test%3F%23"
        assert request.url.params.get_list("q") == ["x&y", "z"]

    asyncio.run(check())
