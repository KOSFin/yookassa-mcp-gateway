import asyncio
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
import yaml
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from jsonschema import Draft202012Validator

from gateway.actions import ActionStore, CustomAction
from gateway.compiler import compile_openapi
from gateway.config import GatewayConfig
from gateway.demo import build_demo_plan
from gateway.main import create_gateway
from gateway.registry import ToolRegistry
from tests.test_gateway import call, serve


SPEC = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"


def test_mapping_hides_unauthed_actions_and_binds_valid_agent_to_its_account(tmp_path):
    plan = {"steps": [{"id": "shop", "tool": "get_me", "arguments": {}}], "return": ["shop"]}
    store = ActionStore(tmp_path)
    for account_id in ("alice", "bob"):
        store.save(CustomAction(
            name=f"{account_id}_private", description="Private action", tags=(),
            input_schema={"type": "object"}, plan=plan, account_id=account_id,
        ))
    config = GatewayConfig(
        openapi_source=str(SPEC), rest_base_url="http://unused.invalid", poll_interval_secs=0,
        custom_actions_dir=str(tmp_path), admin_api_key="audit-admin",
    )

    async def check():
        async with serve(create_gateway(config=config)) as url, httpx.AsyncClient(base_url=url) as http:
            admin = {"X-Admin-Key": "audit-admin"}
            agent = (await http.post(
                "/agents", headers=admin, json={"name": "alice", "role": "admin", "account_id": "alice"},
            )).raise_for_status().json()
            for headers in ({}, {"Authorization": "Bearer invalid"}, {"X-Admin-Key": "invalid"}):
                result = (await http.get("/mapping?account_id=alice", headers=headers)).raise_for_status()
                items = result.json()["items"]
                assert any(item["name"] == "get_me" for item in items)
                assert all(item["source"] != "custom" and "plan" not in item and "account_id" not in item for item in items)

            for headers, owner in (({"Authorization": f"Bearer {agent['token']}"}, "alice"), (admin, "bob")):
                response = (await http.get("/mapping?account_id=bob", headers=headers)).raise_for_status()
                custom = [item for item in response.json()["items"] if item["source"] == "custom"]
                assert [(item["name"], item["account_id"], item["plan"]) for item in custom] == [
                    (f"{owner}_private", owner, plan)
                ]
                assert response.headers["cache-control"] == "no-store"

    asyncio.run(check())


@pytest.mark.parametrize(("quantity_type", "expected"), [("number", 1), ("string", "1.00")])
def test_refund_preview_accepts_official_mcp_receipt_schema(quantity_type, expected):
    tools = compile_openapi(yaml.safe_load(SPEC.read_text())).tools
    # Validation rules from the hackathon gateway's /mapping, with prose annotations removed.
    fixture = Path(__file__).with_name("fixtures") / "yk_create_refund.schema.json"
    schema = json.loads(fixture.read_text())
    if quantity_type == "string":
        receipt = schema["properties"]["receipt"]
        item = receipt["properties"]["items"]["items"]
        item["properties"]["quantity"] = {"type": quantity_type}
        schema["$defs"] = {"Receipt": receipt, "ReceiptItem": item}
        receipt["properties"]["items"]["items"] = {"$ref": "#/$defs/ReceiptItem"}
        schema["properties"]["receipt"] = {"$ref": "#/$defs/Receipt"}
    refund = replace(tools[0], name="yk_create_refund", method="MCP", source="upstream_mcp", input_schema=schema)

    async def check():
        async with httpx.AsyncClient() as http:
            registry = ToolRegistry("http://unused.invalid", http)
            registry.replace(tools)
            registry.replace_upstream((refund,), {"yk_create_refund": "create_refund"}, None)
            step, = build_demo_plan("refund_hitl_preview", registry)["steps"]
            assert step["tool"] == "yk_create_refund"
            Draft202012Validator(schema).validate(step["arguments"])
            receipt = step["arguments"]["receipt"]
            assert receipt["internet"] is True
            assert receipt["tax_system_code"] == 1
            assert receipt["items"][0]["measure"] == "piece"
            assert receipt["items"][0]["quantity"] == expected

    asyncio.run(check())


def test_mcp_natural_search_and_actionable_errors():
    async def check():
        upstream = FastMCP("Official MCP test catalog")

        @upstream.tool
        def create_refund() -> dict:
            """Create a refund."""
            raise ToolError("Invalid receipt")

        @upstream.tool
        def get_payments() -> dict:
            """List payments."""
            return {"items": []}

        upstream_app = upstream.http_app(path="/mcp", stateless_http=True, json_response=True)
        async with serve(upstream_app) as source:
            config = GatewayConfig(
                openapi_source=str(SPEC), rest_base_url="http://unused.invalid", poll_interval_secs=0,
                upstream_mcp_url=source + "/mcp", upstream_mcp_prefix="yk_",
            )
            async with serve(create_gateway(config=config)) as url:
                analyst_transport = StreamableHttpTransport(url + "/mcp", headers={"X-Agent-Role": "analyst"})
                async with (
                    Client(url + "/mcp") as admin, Client(analyst_transport) as analyst,
                    httpx.AsyncClient(base_url=url) as http,
                ):
                    settings = await call(analyst, "search", {"query": "настройки магазина get_me"})
                    assert settings["result"][0]["name"] == "get_me"
                    payments = await call(analyst, "search", {"query": "список платежей"})
                    assert payments["result"][0]["name"] == "yk_get_payments"
                    refunds = await call(admin, "search", {"query": "сделать возврат"})
                    assert refunds["result"][0]["name"] == "yk_create_refund"
                    hidden = await call(analyst, "search", {"query": "^yk_create_refund$"})
                    assert not hidden["result"]
                    for word in ("analyst", "yk_create_refund", "support", "admin", "Authorization: Bearer"):
                        assert word in hidden["_note"]
                    missing = await call(analyst, "search", {"query": "unmatched term"})
                    assert "payment, refund, invoice, receipt, get_me" in missing["_note"]

                    steps = [{"id": "s1", "tool": "missing_tool", "arguments": {}}]
                    unknown = await call(admin, "execute", {"plan": {"steps": steps, "return": ["s1"]}}, error=True)
                    assert "Unknown tool: missing_tool" in unknown
                    assert "Call search(query='...') first to discover exact tool names" in unknown
                    assert "Official MCP tools use the 'yk_' prefix" in unknown
                    plan = {"steps": steps}
                    invalid = await call(admin, "execute", {"plan": plan}, error=True)
                    response = await http.post("/api/execute", json={"plan": plan})
                    assert response.status_code == 422
                    for error in (invalid, response.json()["error"]):
                        assert "Plan validation error: return: Field required" in error
                        assert 'Required format: {"steps": [{"id": "s1", "tool": "...", "arguments": {}}], "return": ["s1"]}' in error
                        assert "errors.pydantic.dev" not in error
                    refund_plan = {"steps": [dict(steps[0], tool="yk_create_refund")], "return": ["s1"]}
                    error = await call(admin, "execute", {"plan": refund_plan}, error=True)
                    assert "Upstream MCP error" in error
                    assert "Inspect exact input schema via search(names=[...], include_schemas=True)" in error
                    assert "do not blindly retry mutating operations" in error

    asyncio.run(check())


def test_rest_stream_stops_at_byte_limit_and_closes_response():
    limit = 4096

    class OversizedStream(httpx.AsyncByteStream):
        bytes_read = 0
        closed = False

        async def __aiter__(self):
            for chunk in (b"x" * limit, b"y"):
                self.bytes_read += len(chunk)
                yield chunk
            pytest.fail("The REST stream was read beyond the response-size probe byte")

        async def aclose(self):
            self.closed = True

    async def check():
        stream = OversizedStream()
        transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=stream))
        async with httpx.AsyncClient(transport=transport) as http:
            registry = ToolRegistry("http://mock", http, max_response_bytes=limit)
            registry.replace(compile_openapi(yaml.safe_load(SPEC.read_text())).tools)
            result = await registry.call("get_me", {})
            assert result["_truncated"]
            assert result["raw_bytes"] == stream.bytes_read == limit + 1
            assert stream.closed

    asyncio.run(check())
