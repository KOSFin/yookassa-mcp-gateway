import asyncio
import json
import socket
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
from fastmcp import Client
from openai import AsyncOpenAI
from pydantic import ValidationError

from agent.main import run_agent
from gateway.executor import Plan
from gateway.main import create_gateway
from mock_api.main import create_demo_api


@asynccontextmanager
async def serve(app):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="error", ws="none"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Server failed to start")
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            await task


async def call(client, name, arguments, *, error=False):
    result = await client.call_tool(name, arguments, raise_on_error=not error)
    assert result.is_error == error
    if error:
        return " ".join(block.text for block in result.content)
    return result.structured_content


def test_streamable_http_plan_and_reload():
    async def check():
        demo = create_demo_api()
        async with serve(demo) as url, serve(create_gateway(url + "/openapi.json", url)) as gateway:
            async with Client(gateway + "/mcp") as client, httpx.AsyncClient() as http:
                assert {tool.name for tool in await client.list_tools()} == {"search", "execute"}
                names = await call(client, "search", {"code": '[t["name"] for t in tools]'})
                assert len(names["result"]) == 5
                schemas = await call(client, "search", {
                    "code": '[t["input_schema"] for t in tools if t["name"] == "get_receipt"]',
                })
                assert schemas["result"][0]["required"] == ["receipt_id"]

                plan = {
                    "steps": [
                        {"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 990}}},
                        {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}},
                    ],
                    "return": ["r"],
                }
                result = await call(client, "execute", {"plan": plan})
                assert set(result) == {"r"}
                assert result["r"]["amount"] == 990
                assert result["r"]["payment_id"] != "demo-1"
                filtered = await call(client, "execute", {"plan": {
                    "steps": [{"id": "p", "tool": "list_payments", "arguments": {"status": "succeeded", "limit": 1}}],
                    "return": ["p"],
                }})
                assert [p["id"] for p in filtered["p"]] == ["demo-1"]

                assert "HTTP 404" in await call(client, "execute", {"plan": {
                    "steps": [
                        {"id": "p", "tool": "get_payment", "arguments": {"payment_id": "missing"}},
                        {"id": "r", "tool": "create_refund", "arguments": {"body": {"payment_id": "demo-1"}}},
                    ],
                    "return": ["r"],
                }}, error=True)
                assert (await http.get(url + "/payments/demo-1")).json()["status"] == "succeeded"

                payment_id = result["r"]["payment_id"]
                refund_plan = {"plan": {
                    "steps": [
                        {"id": "refund", "tool": "create_refund", "arguments": {
                            "body": {"payment_id": payment_id},
                        }},
                        {"id": "payments", "tool": "list_payments", "arguments": {"status": "refunded"}},
                    ],
                    "return": ["refund", "payments"],
                }}
                refunded = await call(client, "execute", refund_plan)
                assert refunded["refund"]["amount"] == 990
                assert [p["id"] for p in refunded["payments"]] == [payment_id]
                assert "HTTP 409" in await call(client, "execute", refund_plan, error=True)

                for code in ("open('/etc/passwd').read()", "while True:\n    pass", "'x' * 999999999"):
                    assert "Search failed" in await call(client, "search", {"code": code}, error=True)
                assert "result exceeds" in await call(client, "search", {"code": "'x' * 20000"}, error=True)

                @demo.get("/currency", operation_id="get_currency")
                async def currency() -> dict[str, str]:
                    return {"currency": "RUB"}

                demo.openapi_schema = None
                search = {"code": '[t["name"] for t in tools if t["name"] == "get_currency"]'}
                assert (await call(client, "search", search))["result"] == []
                # A failed refresh retains the last valid catalog.
                original_openapi = demo.openapi
                demo.openapi = lambda: {"wrong": True}
                assert (await http.post(gateway + "/reload")).status_code == 422
                assert (await call(client, "search", {"code": "len(tools)"}))["result"] == 5
                demo.openapi = original_openapi
                assert (await http.post(gateway + "/reload")).json() == {"tools": 6, "skipped": {}}
                assert (await call(client, "search", search))["result"] == ["get_currency"]
                assert await call(client, "execute", {"plan": {
                    "steps": [{"id": "c", "tool": "get_currency", "arguments": {}}], "return": ["c"],
                }}) == {"c": {"currency": "RUB"}}

    asyncio.run(check())


@pytest.mark.parametrize("plan", [
    {"steps": [{"id": "a", "tool": "read", "arguments": {"id": {"$ref": "b.id"}}}], "return": ["a"]},
    {"steps": [{"id": "a", "tool": "read", "arguments": {}}] * 2, "return": ["a"]},
    {"steps": [{"id": "a", "tool": "read", "arguments": {}}], "return": ["b"]},
])
def test_invalid_plan(plan):
    with pytest.raises(ValidationError):
        Plan.model_validate(plan)


def test_agent_with_mock_chat_completions():
    rounds = 0

    def fake_llm(request):
        nonlocal rounds
        rounds += 1
        body = json.loads(request.content)
        assert request.url.path == "/v1/chat/completions"
        assert {tool["function"]["name"] for tool in body["tools"]} == {"search", "execute"}
        message = {"role": "assistant", "content": None}
        if rounds == 1:
            name, args = "search", {
                "code": '[t["input_schema"] for t in tools if t["name"] == "create_payment"]',
            }
        elif rounds == 2:
            schema, = json.loads(body["messages"][-1]["content"])["result"]
            assert schema["required"] == ["body"]
            name, args = "execute", {"plan": {
                "steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 4200}}}],
                "return": ["p"],
            }}
        else:
            previous, first, duplicate, malformed = body["messages"][-4:]
            assert first["tool_call_id"] != duplicate["tool_call_id"]
            assert first["content"] == duplicate["content"]
            assert json.loads(first["content"])["p"]["amount"] == 4200
            assert previous["tool_calls"][-1]["function"]["arguments"] == "{}"
            assert json.loads(malformed["content"])["is_error"]
            message["content"] = "Создан платёж на 4200 копеек."
            return httpx.Response(200, json={"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]})
        message["tool_calls"] = [{
            "id": f"call_{rounds}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }]
        if rounds == 2:
            message["tool_calls"].extend([{
                "id": "duplicate_call", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, indent=2)},
            }, {
                "id": "malformed_call", "type": "function",
                "function": {"name": name, "arguments": '{"plan":'},
            }])
        return httpx.Response(200, json={"choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}]})

    async def check():
        async with (
            serve(create_demo_api()) as url,
            serve(create_gateway(url + "/openapi.json", url)) as gateway,
            Client(gateway + "/mcp") as mcp,
            httpx.AsyncClient() as http,
            AsyncOpenAI(
                api_key="unused", base_url="http://llm.test/v1",
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake_llm)),
            ) as llm,
        ):
            assert await run_agent(mcp, llm, "stub", "Создай платёж на 4200 копеек") == (
                "Создан платёж на 4200 копеек."
            )
            payments = (await http.get(url + "/payments")).raise_for_status().json()
            assert [payment["amount"] for payment in payments if payment["id"] != "demo-1"] == [4200]
        assert rounds == 3

    asyncio.run(check())
