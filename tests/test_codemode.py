import asyncio

import httpx
import pytest
from pydantic_monty import AsyncMonty

from gateway.codemode import MAX_CODE_BYTES, MAX_RESULT_BYTES, search_catalog
from gateway.compiler import compile_openapi
from gateway.registry import ToolRegistry


def _sample_registry(http: httpx.AsyncClient) -> ToolRegistry:
    document = {
        "openapi": "3.1.0",
        "paths": {
            "/payments": {
                "post": {
                    "operationId": "create_payment",
                    "tags": ["Payments"],
                    "summary": "Create a payment",
                    "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object"}}}},
                    "responses": {"201": {"description": "Created", "content": {"application/json": {"schema": {"type": "object"}}}}},
                },
                "get": {
                    "operationId": "list_payments",
                    "tags": ["Payments"],
                    "summary": "List payments",
                    "responses": {"200": {"description": "OK"}},
                },
            },
            "/receipts/{receipt_id}": {
                "get": {
                    "operationId": "get_receipt",
                    "tags": ["Receipts"],
                    "summary": "Get receipt",
                    "parameters": [{"name": "receipt_id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    }
    registry = ToolRegistry("http://demo.test", http)
    registry.replace(compile_openapi(document).tools)
    return registry


def test_codemode_queries_metadata_and_enforces_sandbox_limits():
    async def check():
        async with (
            httpx.AsyncClient() as http,
            AsyncMonty(max_processes=1, request_timeout=2) as monty,
        ):
            registry = _sample_registry(http)

            # Query by tags, method, path, and schema
            by_tag = await search_catalog(
                '[{"name": t["name"], "method": t["method"], "path": t["path"]} '
                'for t in tools if "Payments" in t["tags"]]',
                registry,
                monty,
            )
            assert by_tag == [
                {"name": "create_payment", "method": "POST", "path": "/payments"},
                {"name": "list_payments", "method": "GET", "path": "/payments"},
            ]

            schema = await search_catalog(
                '[t["input_schema"] for t in tools if t["name"] == "get_receipt"][0]',
                registry,
                monty,
            )
            assert schema["required"] == ["receipt_id"]

            # Code size limit
            with pytest.raises(ValueError, match="Search code exceeds"):
                await search_catalog("1" * (MAX_CODE_BYTES + 1), registry, monty)

            # Result size limit
            with pytest.raises(ValueError, match="Search result exceeds"):
                await search_catalog(f"'x' * {MAX_RESULT_BYTES + 100}", registry, monty)

            # Non-JSON value rejected
            with pytest.raises(ValueError, match="JSON-compatible"):
                await search_catalog("{1, 2, 3}", registry, monty)

            # Syntax error diagnostic
            with pytest.raises(ValueError, match="Search failed"):
                await search_catalog("def broken(:", registry, monty)

            # Runtime error diagnostic
            with pytest.raises(ValueError, match="Search failed"):
                await search_catalog("1 / 0", registry, monty)

            # Filesystem access blocked, infinite loop timed out, memory capped
            for bad_code in ("open('/etc/passwd').read()", "while True:\n    pass", "'x' * 999999999"):
                with pytest.raises(ValueError, match="Search failed"):
                    await search_catalog(bad_code, registry, monty)

    asyncio.run(check())
