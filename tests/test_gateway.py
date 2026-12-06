import asyncio
import json
import socket
from contextlib import asynccontextmanager

import httpx
import pytest
import uvicorn
import yaml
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
        server = uvicorn.Server(uvicorn.Config(app, lifespan="on", log_level="error", ws="none", proxy_headers=False))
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


def test_streamable_http_plan_health_catalog_and_manual_reload():
    async def check():
        demo = create_demo_api()
        gw = create_gateway(None, None)
        async with (
            serve(demo) as url,
            serve(create_gateway(url + "/openapi.json", url, poll_interval_secs=0, custom_actions_dir="")) as gateway,
        ):
            _ = gw
            async with Client(gateway + "/mcp") as client, httpx.AsyncClient() as http:
                assert {tool.name for tool in await client.list_tools()} == {"search", "execute", "save_action"}

                health = (await http.get(gateway + "/health")).raise_for_status().json()
                assert health["status"] == "ok"
                assert health["tools"] == 7
                assert health["reload_count"] == 1

                catalog = (await http.get(gateway + "/catalog")).raise_for_status().json()
                assert catalog["count"] == 7
                assert any(t["name"] == "create_payment" and "Payments" in t["tags"] for t in catalog["tools"])

                names = await call(client, "search", {"code": '[t["name"] for t in tools]'})
                assert len(names["result"]) == 7

                # Hybrid structured/regex search mode over Streamable HTTP
                filtered_tools = await call(client, "search", {"query": "payment|receipt", "tag": "Receipts"})
                assert [t["name"] for t in filtered_tools["result"]] == ["get_receipt"]
                assert "input_schema" not in filtered_tools["result"][0]

                with_schemas = await call(
                    client, "search", {"names": ["get_receipt"], "include_schemas": True}
                )
                assert with_schemas["result"][0]["input_schema"]["required"] == ["receipt_id"]

                # Mutual exclusion of code and structured filters
                err_msg = await call(
                    client, "search", {"query": "payment", "code": '[t["name"] for t in tools]'}, error=True
                )
                assert "not both" in err_msg

                schemas = await call(
                    client,
                    "search",
                    {"code": '[t["input_schema"] for t in tools if t["name"] == "get_receipt"]'},
                )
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

                filtered = await call(
                    client,
                    "execute",
                    {
                        "plan": {
                            "steps": [
                                {
                                    "id": "p",
                                    "tool": "list_payments",
                                    "arguments": {"status": "succeeded", "limit": 1},
                                }
                            ],
                            "return": ["p"],
                        }
                    },
                )
                assert [p["id"] for p in filtered["p"]] == ["demo-1"]

                assert "HTTP 404" in await call(
                    client,
                    "execute",
                    {
                        "plan": {
                            "steps": [
                                {"id": "p", "tool": "get_payment", "arguments": {"payment_id": "missing"}},
                                {"id": "r", "tool": "create_refund", "arguments": {"body": {"payment_id": "demo-1"}}},
                            ],
                            "return": ["r"],
                        }
                    },
                    error=True,
                )
                assert (await http.get(url + "/payments/demo-1")).json()["status"] == "succeeded"

                payment_id = result["r"]["payment_id"]
                refund_plan = {
                    "plan": {
                        "steps": [
                            {
                                "id": "refund",
                                "tool": "create_refund",
                                "arguments": {
                                    "body": {
                                        "payment_id": payment_id,
                                        "reason": {"$template": "Возврат {p.amount}"},
                                    }
                                },
                            }
                        ],
                        "return": ["refund"],
                    }
                }
                # Test direct refund with $ref + $template + list_refunds
                refunded = await call(
                    client,
                    "execute",
                    {
                        "plan": {
                            "steps": [
                                {"id": "p", "tool": "get_payment", "arguments": {"payment_id": payment_id}},
                                {
                                    "id": "refund",
                                    "tool": "create_refund",
                                    "arguments": {
                                        "body": {
                                            "payment_id": {"$ref": "p.id"},
                                            "reason": {"$template": "Возврат платежа {p.id}"},
                                        }
                                    },
                                },
                                {
                                    "id": "refunds",
                                    "tool": "list_refunds",
                                    "arguments": {"payment_id": {"$ref": "p.id"}},
                                },
                            ],
                            "return": ["refund", "refunds"],
                        }
                    },
                )
                assert refunded["refund"]["amount"] == 990
                assert refunded["refund"]["reason"] == f"Возврат платежа {payment_id}"
                assert len(refunded["refunds"]) == 1
                assert "HTTP 409" in await call(
                    client,
                    "execute",
                    {
                        "plan": {
                            "steps": [
                                {"id": "refund", "tool": "create_refund", "arguments": {"body": {"payment_id": payment_id}}}
                            ],
                            "return": ["refund"],
                        }
                    },
                    error=True,
                )
                _ = refund_plan

                @demo.get("/currency", operation_id="get_currency", tags=["Reference"])
                async def currency() -> dict[str, str]:
                    return {"currency": "RUB"}

                demo.openapi_schema = None
                search_q = {"code": '[t["name"] for t in tools if t["name"] == "get_currency"]'}
                assert (await call(client, "search", search_q))["result"] == []

                # A failed refresh retains the last valid catalog.
                original_openapi = demo.openapi
                demo.openapi = lambda: {"wrong": True}
                assert (await http.post(gateway + "/reload")).status_code == 422
                assert (await call(client, "search", {"code": "len(tools)"}))["result"] == 7

                demo.openapi = original_openapi
                reloaded = (await http.post(gateway + "/reload")).raise_for_status().json()
                assert reloaded["changed"] is True
                assert reloaded["tools"] == 8
                assert reloaded["skipped"] == {}
                assert reloaded["added"] == ["get_currency"]
                assert reloaded["removed"] == []
                assert (await call(client, "search", search_q))["result"] == ["get_currency"]
                assert await call(
                    client,
                    "execute",
                    {
                        "plan": {
                            "steps": [{"id": "c", "tool": "get_currency", "arguments": {}}],
                            "return": ["c"],
                        }
                    },
                ) == {"c": {"currency": "RUB"}}

    asyncio.run(check())


def test_streamable_http_multi_action_foreach_when_and_on_error():
    async def check():
        demo = create_demo_api()
        async with (
            serve(demo) as url,
            serve(create_gateway(url + "/openapi.json", url, poll_interval_secs=0, custom_actions_dir="")) as gateway,
        ):
            async with Client(gateway + "/mcp") as client:
                plan = {
                    "steps": [
                        {
                            "id": "succeeded",
                            "tool": "list_payments",
                            "arguments": {"status": "succeeded"},
                        },
                        {
                            "id": "receipts",
                            "tool": "get_receipt",
                            "for_each": {"$ref": "succeeded"},
                            "arguments": {"receipt_id": {"$item": "receipt_id"}},
                        },
                        {
                            "id": "p3",
                            "tool": "get_payment",
                            "arguments": {"payment_id": "demo-3"},
                        },
                        {
                            "id": "capture_p3",
                            "tool": "capture_payment",
                            "when": {"ref": "p3.status", "eq": "pending"},
                            "arguments": {"payment_id": {"$ref": "p3.id"}},
                        },
                        {
                            "id": "missing_check",
                            "tool": "get_payment",
                            "on_error": "continue",
                            "arguments": {"payment_id": "nonexistent-id"},
                        },
                    ],
                    "return": ["receipts", "capture_p3", "missing_check"],
                }
                result = await call(client, "execute", {"plan": plan})
                assert [r["id"] for r in result["receipts"]] == ["receipt-1", "receipt-2"]
                assert result["capture_p3"]["status"] == "succeeded"
                assert "HTTP 404" in result["missing_check"]["error"]

    asyncio.run(check())


def test_automatic_openapi_polling_http_source():
    async def check():
        demo = create_demo_api()
        async with (
            serve(demo) as url,
            serve(create_gateway(url + "/openapi.json", url, poll_interval_secs=0.1)) as gateway,
        ):
            async with Client(gateway + "/mcp") as client, httpx.AsyncClient() as http:
                initial = await call(client, "search", {"code": '[t["name"] for t in tools]'})
                assert "get_payment_summary" not in initial["result"]

                # Enable new routes on mock API WITHOUT calling /reload on the gateway
                (await http.post(url + "/_demo/enable-extra-routes")).raise_for_status()

                async with asyncio.timeout(3):
                    while True:
                        found = await call(
                            client,
                            "search",
                            {"code": '[t["name"] for t in tools if t["name"] == "get_payment_summary"]'},
                        )
                        if found["result"] == ["get_payment_summary"]:
                            break
                        await asyncio.sleep(0.05)

                summary = await call(
                    client,
                    "execute",
                    {"plan": {"steps": [{"id": "s", "tool": "get_payment_summary"}], "return": ["s"]}},
                )
                assert summary["s"]["total_payments"] == 3
                assert summary["s"]["succeeded_count"] == 2

    asyncio.run(check())


def test_automatic_openapi_polling_local_file(tmp_path):
    spec_file = tmp_path / "openapi.yaml"
    base_spec = {
        "openapi": "3.1.0",
        "paths": {
            "/payments": {
                "get": {"operationId": "list_payments", "responses": {"200": {"description": "OK"}}}
            }
        },
    }
    spec_file.write_text(yaml.safe_dump(base_spec), encoding="utf-8")

    async def check():
        demo = create_demo_api()
        async with (
            serve(demo) as url,
            serve(create_gateway(str(spec_file), url, poll_interval_secs=0.1)) as gateway,
        ):
            async with Client(gateway + "/mcp") as client:
                names = await call(client, "search", {"code": '[t["name"] for t in tools]'})
                assert names["result"] == ["list_payments"]

                updated_spec = {
                    "openapi": "3.1.0",
                    "paths": {
                        **base_spec["paths"],
                        "/receipts/{receipt_id}": {
                            "get": {
                                "operationId": "get_receipt",
                                "parameters": [
                                    {"name": "receipt_id", "in": "path", "required": True, "schema": {"type": "string"}}
                                ],
                                "responses": {"200": {"description": "OK"}},
                            }
                        },
                    },
                }
                spec_file.write_text(yaml.safe_dump(updated_spec), encoding="utf-8")

                async with asyncio.timeout(3):
                    while True:
                        found = await call(
                            client,
                            "search",
                            {"code": '[t["name"] for t in tools if t["name"] == "get_receipt"]'},
                        )
                        if found["result"] == ["get_receipt"]:
                            break
                        await asyncio.sleep(0.05)

                res = await call(
                    client,
                    "execute",
                    {
                        "plan": {
                            "steps": [
                                {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": "receipt-1"}}
                            ],
                            "return": ["r"],
                        }
                    },
                )
                assert res["r"]["amount"] == 15000

    asyncio.run(check())


@pytest.mark.parametrize(
    "plan",
    [
        {"steps": [{"id": "a", "tool": "read", "arguments": {"id": {"$ref": "b.id"}}}], "return": ["a"]},
        {"steps": [{"id": "a", "tool": "read", "arguments": {}}] * 2, "return": ["a"]},
        {"steps": [{"id": "a", "tool": "read", "arguments": {}}], "return": ["b"]},
    ],
)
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
        assert {tool["function"]["name"] for tool in body["tools"]} == {"search", "execute", "save_action"}
        message = {"role": "assistant", "content": None}
        if rounds == 1:
            name, args = (
                "search",
                {"code": '[t["input_schema"] for t in tools if t["name"] == "create_payment"]'},
            )
        elif rounds == 2:
            (schema,) = json.loads(body["messages"][-1]["content"])["result"]
            assert schema["required"] == ["body"]
            name, args = (
                "execute",
                {
                    "plan": {
                        "steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 4200}}}],
                        "return": ["p"],
                    }
                },
            )
        else:
            previous, first, duplicate, malformed = body["messages"][-4:]
            assert first["tool_call_id"] != duplicate["tool_call_id"]
            assert first["content"] == duplicate["content"]
            assert json.loads(first["content"])["p"]["amount"] == 4200
            assert previous["tool_calls"][-1]["function"]["arguments"] == "{}"
            assert json.loads(malformed["content"])["is_error"]
            message["content"] = "Создан платёж на 4200 копеек."
            return httpx.Response(200, json={"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]})
        message["tool_calls"] = [
            {
                "id": f"call_{rounds}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ]
        if rounds == 2:
            message["tool_calls"].extend(
                [
                    {
                        "id": "duplicate_call",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args, indent=2)},
                    },
                    {
                        "id": "malformed_call",
                        "type": "function",
                        "function": {"name": name, "arguments": '{"plan":'},
                    },
                ]
            )
        return httpx.Response(200, json={"choices": [{"index": 0, "message": message, "finish_reason": "tool_calls"}]})

    async def check():
        async with (
            serve(create_demo_api()) as url,
            serve(create_gateway(url + "/openapi.json", url, poll_interval_secs=0)) as gateway,
            Client(gateway + "/mcp") as mcp,
            httpx.AsyncClient() as http,
            AsyncOpenAI(
                api_key="unused",
                base_url="http://llm.test/v1",
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake_llm)),
            ) as llm,
        ):
            assert (
                await run_agent(mcp, llm, "stub", "Создай платёж на 4200 копеек")
                == "Создан платёж на 4200 копеек."
            )
            payments = (await http.get(url + "/payments")).raise_for_status().json()
            assert [payment["amount"] for payment in payments if payment["id"] not in {"demo-1", "demo-2", "demo-3"}] == [
                4200
            ]
        assert rounds == 3

    asyncio.run(check())


def test_agent_verbose_logging(capsys):
    rounds = 0

    def fake_llm(request):
        nonlocal rounds
        rounds += 1
        if rounds == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "c1",
                                        "type": "function",
                                        "function": {
                                            "name": "search",
                                            "arguments": json.dumps({"code": '[t["name"] for t in tools]'}),
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Готово."},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    async def check():
        async with (
            serve(create_demo_api()) as url,
            serve(create_gateway(url + "/openapi.json", url, poll_interval_secs=0)) as gateway,
            Client(gateway + "/mcp") as mcp,
            AsyncOpenAI(
                api_key="unused",
                base_url="http://llm.test/v1",
                http_client=httpx.AsyncClient(transport=httpx.MockTransport(fake_llm)),
            ) as llm,
        ):
            answer = await run_agent(mcp, llm, "stub", "Список инструментов", verbose=True)
            assert answer == "Готово."

    asyncio.run(check())
    captured = capsys.readouterr()
    assert "[round 1] call search" in captured.err
    assert "[round 2] final answer" in captured.err


def test_custom_actions_persistence_cross_agent_discovery_and_skill_endpoint(tmp_path):
    actions_dir = str(tmp_path / "actions")

    async def check():
        demo = create_demo_api()
        async with serve(demo) as url:
            # 1. Agent #1 connects, creates a reusable custom action, and verifies /skill
            async with serve(
                create_gateway(
                    url + "/openapi.json",
                    url,
                    poll_interval_secs=0,
                    custom_actions_dir=actions_dir,
                )
            ) as gateway1:
                async with Client(gateway1 + "/mcp") as client1, httpx.AsyncClient() as http:
                    saved = await call(
                        client1,
                        "save_action",
                        {
                            "name": "payment_with_receipt",
                            "description": "Получить платёж и его чек по payment_id",
                            "tags": ["Payments", "Receipts"],
                            "input_schema": {
                                "type": "object",
                                "properties": {"payment_id": {"type": "string"}},
                                "required": ["payment_id"],
                                "additionalProperties": False,
                            },
                            "plan": {
                                "steps": [
                                    {
                                        "id": "p",
                                        "tool": "get_payment",
                                        "arguments": {"payment_id": {"$input": "payment_id"}},
                                    },
                                    {
                                        "id": "r",
                                        "tool": "get_receipt",
                                        "arguments": {"receipt_id": {"$ref": "p.receipt_id"}},
                                    },
                                ],
                                "return": ["p", "r"],
                            },
                        },
                    )
                    assert saved["saved"] is True
                    assert saved["name"] == "payment_with_receipt"
                    assert saved["source"] == "custom"
                    assert "Custom" in saved["tags"]

                    # Verify HTTP /skill and MCP resource gateway://skill
                    skill_resp = (await http.get(gateway1 + "/skill")).raise_for_status()
                    assert "yookassa-mcp-gateway" in skill_resp.text
                    resources = await client1.read_resource("gateway://skill")
                    assert any("yookassa-mcp-gateway" in r.text for r in resources)

            # 2. Gateway restarts; Agent #2 connects fresh and discovers the persisted action
            async with serve(
                create_gateway(
                    url + "/openapi.json",
                    url,
                    poll_interval_secs=0,
                    custom_actions_dir=actions_dir,
                )
            ) as gateway2:
                async with Client(gateway2 + "/mcp") as client2, httpx.AsyncClient() as http:
                    # Discover via structured search AND Monty Code Mode
                    found_filter = await call(client2, "search", {"tag": "Custom"})
                    assert [t["name"] for t in found_filter["result"]] == ["payment_with_receipt"]
                    assert found_filter["result"][0]["source"] == "custom"

                    found_code = await call(
                        client2,
                        "search",
                        {"code": '[t["name"] for t in tools if t["source"] == "custom"]'},
                    )
                    assert found_code["result"] == ["payment_with_receipt"]

                    # Invoke custom action via execute()
                    res = await call(
                        client2,
                        "execute",
                        {
                            "plan": {
                                "steps": [
                                    {
                                        "id": "out",
                                        "tool": "payment_with_receipt",
                                        "arguments": {"payment_id": "demo-2"},
                                    }
                                ],
                                "return": ["out"],
                            }
                        },
                    )
                    assert res["out"]["p"]["id"] == "demo-2"
                    assert res["out"]["r"]["id"] == "receipt-2"
                    assert res["out"]["r"]["amount"] == 4900

                    # Custom action survives OpenAPI reload
                    (await http.post(gateway2 + "/reload")).raise_for_status()
                    health = (await http.get(gateway2 + "/health")).raise_for_status().json()
                    assert health["custom_actions"] == 1
                    assert health["openapi_tools"] == 7
                    assert health["tools"] == 8

                    # /actions and DELETE /actions/{name}
                    actions_list = (await http.get(gateway2 + "/actions")).raise_for_status().json()
                    assert actions_list["count"] == 1
                    assert actions_list["actions"][0]["name"] == "payment_with_receipt"

                    (await http.delete(gateway2 + "/actions/payment_with_receipt")).raise_for_status()
                    assert (await http.get(gateway2 + "/actions")).json()["count"] == 0
                    assert (await call(client2, "search", {"tag": "Custom"}))["result"] == []

    asyncio.run(check())


def test_dashboard_ui_api_playground_and_dynamic_mock_route():
    async def check():
        demo = create_demo_api()
        async with (
            serve(demo) as api_url,
            serve(
                create_gateway(
                    api_url + "/openapi.json",
                    api_url,
                    poll_interval_secs=0.1,
                    custom_actions_dir="",
                )
            ) as gw_url,
        ):
            async with httpx.AsyncClient(follow_redirects=False) as http:
                root_resp = await http.get(gw_url + "/")
                ui_resp = root_resp.raise_for_status()
                redirect = await http.get(gw_url + "/ui")
                assert redirect.status_code == 307
                assert redirect.headers["location"] == "/"
                # Web cabinet: shell, assets, and the scenarios catalog rendered by app.js.
                assert "/assets/styles.css" in ui_resp.text
                assert "/assets/app.js" in ui_resp.text
                assert "Инструменты" in ui_resp.text
                assert "Репетиция (Dry-Run)" in ui_resp.text
                assert "Вебхуки" in ui_resp.text
                assert 'id="scenarios-catalog"' in ui_resp.text
                assert 'data-action="confirm-reset"' in ui_resp.text
                assert 'id="overlay-form"' in ui_resp.text
                assert 'id="create-role-form"' in ui_resp.text
                assert 'id="sidebar-account-select"' in ui_resp.text
                assert 'id="settings-drawer"' in ui_resp.text
                assert 'id="account-login-form"' in ui_resp.text
                assert 'id="create-agent-form"' in ui_resp.text
                assert "не является официальным сервисом" in ui_resp.text.casefold()
                app_js = (await http.get(gw_url + "/assets/app.js")).raise_for_status().text
                assert "$('scenarios-catalog')" in app_js
                assert "/webhooks/simulate" in app_js
                assert "/api/demo/run" in app_js

                # Playground /api/search, /api/execute, /api/actions
                s_resp = (
                    await http.post(gw_url + "/api/search", json={"query": "payment|receipt"})
                ).raise_for_status().json()
                assert len(s_resp["result"]) >= 4

                e_resp = (
                    await http.post(
                        gw_url + "/api/execute",
                        json={
                            "plan": {
                                "steps": [
                                    {"id": "p", "tool": "get_payment", "arguments": {"payment_id": "demo-1"}},
                                    {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}},
                                ],
                                "return": ["r"],
                            }
                        },
                    )
                ).raise_for_status().json()
                assert e_resp["r"]["id"] == "receipt-1"

                a_resp = (
                    await http.post(
                        gw_url + "/api/actions",
                        json={
                            "name": "ui_receipt_check",
                            "description": "Created via /api/actions",
                            "tags": ["UI"],
                            "input_schema": {
                                "type": "object",
                                "properties": {"payment_id": {"type": "string"}},
                                "required": ["payment_id"],
                            },
                            "plan": {
                                "steps": [{"id": "p", "tool": "get_payment", "arguments": {"payment_id": {"$input": "payment_id"}}}],
                                "return": ["p"],
                            },
                        },
                    )
                ).raise_for_status().json()
                assert a_resp["saved"] is True

                # Add dynamic route on mock_api -> wait for auto-polling -> check is_new in /mapping
                (
                    await http.post(
                        api_url + "/_demo/add-custom-route",
                        json={
                            "path": "/promo/check",
                            "operation_id": "check_promo",
                            "summary": "Check promo code",
                            "tag": "Promo",
                            "sample_response": {"discount_pct": 15},
                        },
                    )
                ).raise_for_status()

                async with asyncio.timeout(3):
                    while True:
                        mapping = (await http.get(gw_url + "/mapping")).raise_for_status().json()
                        match = [item for item in mapping["items"] if item["name"] == "check_promo"]
                        if match:
                            assert match[0]["is_new"] is True
                            assert match[0]["method"] == "GET"
                            assert match[0]["path"] == "/promo/check"
                            break
                        await asyncio.sleep(0.05)

                promo_exec = (
                    await http.post(
                        gw_url + "/api/execute",
                        json={"steps": [{"id": "pr", "tool": "check_promo", "arguments": {}}], "return": ["pr"]},
                    )
                ).raise_for_status().json()
                assert promo_exec["pr"]["discount_pct"] == 15

                metrics = (await http.get(gw_url + "/metrics")).raise_for_status().json()
                assert metrics["totals"]["execute_calls"] == 2
                assert metrics["totals"]["save_action_calls"] == 1

    asyncio.run(check())
