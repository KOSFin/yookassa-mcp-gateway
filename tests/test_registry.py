import asyncio
from uuid import UUID

import httpx
import pytest

from gateway.compiler import compile_openapi
from gateway.config import GatewayConfig
from gateway.registry import ToolRegistry


def test_http_call_uses_configured_api_and_does_not_follow_redirects():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "http://other.test"})

    async def check():
        document = {
            "openapi": "3.1.0",
            "servers": [{"url": "http://other.test"}],
            "paths": {
                "/items/{id}": {
                    "get": {
                        "parameters": [
                            {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                            {"name": "q", "in": "query", "schema": {"type": "array", "items": {"type": "string"}}},
                        ],
                        "responses": {"200": {"description": "OK"}},
                    }
                }
            },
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
        (request,) = requests
        assert request.url.host == "demo.test"
        assert request.url.raw_path.split(b"?")[0] == b"/api/items/test%3F%23"
        assert request.url.params.get_list("q") == ["x&y", "z"]

    asyncio.run(check())


def test_headers_auto_idempotence_deep_object_and_auth():
    captured = []

    def respond(request):
        captured.append(request)
        if request.url.path == "/fail":
            return httpx.Response(422, json={"description": "Invalid payment amount"})
        return httpx.Response(200, json={"ok": True})

    document = {
        "openapi": "3.0.2",
        "paths": {
            "/payments": {
                "post": {
                    "operationId": "create_payment",
                    "tags": ["Payments"],
                    "summary": "Create payment",
                    "parameters": [
                        {
                            "name": "Idempotence-Key",
                            "in": "header",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "X-Trace",
                            "in": "header",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    },
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/payouts/search": {
                "get": {
                    "operationId": "search_payouts",
                    "parameters": [
                        {
                            "name": "metadata",
                            "in": "query",
                            "style": "deepObject",
                            "explode": True,
                            "schema": {
                                "type": "object",
                                "additionalProperties": {"type": "string"},
                            },
                        }
                    ],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/fail": {
                "get": {
                    "operationId": "fail_op",
                    "responses": {"200": {"description": "OK"}},
                }
            },
        },
    }

    async def check():
        cfg = GatewayConfig(auth_basic_user="shop123", auth_basic_password="secret")
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            registry = ToolRegistry("http://demo.test", http, default_headers=cfg.build_auth_headers())
            registry.replace(compile_openapi(document).tools)

            summary = registry.catalog_summary()
            assert len(summary) == 3
            assert summary[0]["tags"] == ["Payments"]

            # Auto-generated Idempotence-Key
            await registry.call("create_payment", {"body": {"amount": 100}})
            # Explicit Idempotence-Key + custom header
            await registry.call(
                "create_payment",
                {"Idempotence-Key": "custom-key-1", "X-Trace": "trace-42", "body": {"amount": 200}},
            )
            # CRLF injection in header rejected
            with pytest.raises(ValueError, match="Invalid newline in header"):
                await registry.call("create_payment", {"X-Trace": "bad\r\nheader", "body": {}})

            # deepObject query serialization
            await registry.call("search_payouts", {"metadata": {"order_id": "ord-99"}})

            # HTTP error detail extraction
            with pytest.raises(ValueError, match="REST API returned HTTP 422: Invalid payment amount"):
                await registry.call("fail_op", {})

        req1, req2, req3 = captured[0], captured[1], captured[2]
        assert UUID(req1.headers["idempotence-key"])
        assert req1.headers["authorization"].startswith("Basic ")
        assert req2.headers["idempotence-key"] == "custom-key-1"
        assert req2.headers["x-trace"] == "trace-42"
        assert req3.url.params["metadata[order_id]"] == "ord-99"

    asyncio.run(check())
