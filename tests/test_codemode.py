import asyncio

from pathlib import Path

import httpx
import pytest
from pydantic_monty import AsyncMonty

from gateway.codemode import MAX_CODE_BYTES, MAX_QUERY_CHARS, MAX_RESULT_BYTES, filter_catalog, search_catalog
from gateway.compiler import compile_openapi, load_openapi
from gateway.registry import ToolRegistry

YOO_SPEC = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"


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

            # Query by tags, method, path, required_args, source, and schema
            by_tag = await search_catalog(
                '[{"name": t["name"], "method": t["method"], "path": t["path"], '
                '"required_args": t["required_args"], "source": t["source"]} '
                'for t in tools if "Payments" in t["tags"]]',
                registry,
                monty,
            )
            assert by_tag == [
                {"name": "create_payment", "method": "POST", "path": "/payments", "required_args": ["body"], "source": "openapi"},
                {"name": "list_payments", "method": "GET", "path": "/payments", "required_args": [], "source": "openapi"},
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


def test_filter_catalog_regex_metadata_and_size_guard():
    async def check():
        async with httpx.AsyncClient() as http:
            registry = _sample_registry(http)

            # Empty filter lists all summaries without schemas
            all_tools = filter_catalog(registry)
            assert [t["name"] for t in all_tools] == ["create_payment", "list_payments", "get_receipt"]
            assert all_tools[0]["source"] == "openapi"
            assert all_tools[0]["required_args"] == ["body"]
            assert "input_schema" not in all_tools[0]

            # Regex query
            by_regex = filter_catalog(registry, query="create|receipt")
            assert [t["name"] for t in by_regex] == ["create_payment", "get_receipt"]

            # Invalid regex falls back safely to literal match
            assert filter_catalog(registry, query="[unclosed") == []

            # Tag and method filters
            assert [t["name"] for t in filter_catalog(registry, tag="payments", method="get")] == ["list_payments"]

            # Exact names + include_schemas
            with_schemas = filter_catalog(registry, names=["get_receipt"], include_schemas=True)
            assert len(with_schemas) == 1
            assert with_schemas[0]["input_schema"]["required"] == ["receipt_id"]

            # Query length guard
            with pytest.raises(ValueError, match="Search query exceeds"):
                filter_catalog(registry, query="a" * (MAX_QUERY_CHARS + 1))

            # YooKassa read tools fit easily under 16 KiB when response_schema is omitted (default)
            yoo_reg = ToolRegistry("https://api.yookassa.ru/v3", http)
            yoo_reg.replace(compile_openapi(await load_openapi(str(YOO_SPEC), http)).tools)
            assert len(filter_catalog(yoo_reg)) == 36
            reads = filter_catalog(yoo_reg, names=["get_payments", "get_refunds", "get_receipts"], include_schemas=True)
            assert len(reads) == 3 and "response_schema" not in reads[0]

            # YooKassa post_payments full input_schema exceeds 16 KiB and guides caller to compact=True or Code Mode
            with pytest.raises(ValueError, match="use search\\(code=\\.\\.\\.\\)"):
                filter_catalog(yoo_reg, names=["post_payments"], include_schemas=True)

            # compact=True keeps post_payments well under 16 KiB while preserving body fields
            comp = filter_catalog(yoo_reg, names=["post_payments"], include_schemas=True, compact=True)
            assert len(comp) == 1
            body_props = comp[0]["input_schema"]["properties"]["body"]["properties"]
            assert "amount" in body_props and "receipt" in body_props and "confirmation" in body_props

    asyncio.run(check())
