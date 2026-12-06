import asyncio
import json
import sqlite3
import tempfile
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastmcp import Client
from jsonschema import Draft202012Validator

from gateway.actions import CustomAction
from gateway.compiler import compile_openapi
from gateway.config import GatewayConfig
from gateway.main import create_gateway
from gateway.registry import ToolRegistry
from mock_api.main import create_demo_api
from tests.test_gateway import call, serve


def _build_large_openapi_spec(total_ops: int, *, start_idx: int = 0, extra_tag: str | None = None) -> dict:
    paths: dict[str, dict] = {}
    for i in range(start_idx, start_idx + total_ops):
        mod = i % 15
        path = f"/v1/mod_{mod}/res_{i}"
        method = ["get", "post", "patch"][i % 3]
        tag = extra_tag or f"Tag{mod}"

        op_id = f"op_{tag.lower()}_{i}"
        if i == 0:
            op_id = "Payments.Create.V2"
        elif i in (1, 2):
            op_id = "dup_op"

        op: dict = {
            "operationId": op_id,
            "tags": [tag],
            "summary": f"Операция #{i} ({method.upper()} {path})",
            "responses": {
                "200": {
                    "description": "OK",
                    "content": {
                        "application/json; charset=utf-8": {
                            "schema": {"$ref": "#/components/schemas/Node"}
                        }
                    },
                }
            },
        }
        if method == "get":
            op["parameters"] = [
                {
                    "name": "filter",
                    "in": "query",
                    "style": "deepObject",
                    "explode": True,
                    "schema": {"type": "object", "additionalProperties": {"type": "string"}},
                },
                {
                    "name": "ids",
                    "in": "query",
                    "schema": {"type": "array", "items": {"type": "string"}},
                },
            ]
        elif method == "post":
            op["parameters"] = [
                {"name": "Idempotence-Key", "in": "header", "required": True, "schema": {"type": "string"}}
            ]
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "amount": {"type": "integer"},
                                "meta": {"$ref": "#/components/schemas/Meta", "nullable": True},
                                "bad_regex": {"type": "string", "pattern": "[unclosed"},
                            },
                        }
                    }
                },
            }
        else:
            op["requestBody"] = {
                "required": True,
                "content": {
                    "application/merge-patch+json": {
                        "schema": {"type": "object", "properties": {"note": {"type": "string"}}}
                    }
                },
            }

        paths[path] = {method: op}

    # Add malformed/unsupported stubs to confirm resilient skipping without aborting whole catalog
    paths["/v1/broken-null"] = None  # type: ignore[assignment]
    paths["/v1/broken-xml"] = {
        "post": {
            "operationId": "xml_only_op",
            "requestBody": {"required": True, "content": {"application/xml": {"schema": {"type": "string"}}}},
            "responses": {"200": {"description": "OK"}},
        }
    }
    paths["/v1/broken-auth-hdr"] = {
        "get": {
            "operationId": "auth_hdr_op",
            "parameters": [{"name": "Authorization", "in": "header", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"description": "OK"}},
        }
    }

    return {
        "openapi": "3.0.2",
        "info": {"title": "Large API", "version": "1.0.0"},
        "paths": paths,
        "components": {
            "schemas": {
                "Meta": {"type": "object", "properties": {"source": {"type": "string"}}},
                "Node": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "child": {"$ref": "#/components/schemas/Node"},
                    },
                },
            }
        },
    }


def _create_catchall_rest_app() -> FastAPI:
    app = FastAPI(telemetry={"tracing": False, "metrics": False, "logs": False})

    @app.api_route("/v1/{rest:path}", methods=["GET", "POST", "PATCH"])
    async def catchall(rest: str, request: Request) -> JSONResponse:
        body = None
        if request.method in {"POST", "PATCH"}:
            body = await request.json()
        return JSONResponse({"ok": True, "method": request.method, "path": f"/v1/{rest}", "body": body})

    return app


def test_large_dynamic_openapi_150_plus_50_conversion_and_hot_reload():
    spec_v1 = _build_large_openapi_spec(150)
    compiled_v1 = compile_openapi(spec_v1)
    assert len(compiled_v1.tools) == 150
    assert len(compiled_v1.skipped) == 3
    tool_names_v1 = {t.name for t in compiled_v1.tools}
    assert "Payments_Create_V2" in tool_names_v1
    assert "dup_op" in tool_names_v1
    for tool in compiled_v1.tools:
        Draft202012Validator.check_schema(tool.input_schema)
        if tool.response_schema is not None:
            Draft202012Validator.check_schema(tool.response_schema)

    async def check():
        with tempfile.TemporaryDirectory() as tmpdir:
            spec_path = Path(tmpdir) / "large_spec.json"
            spec_path.write_text(json.dumps(spec_v1), encoding="utf-8")

            async with (
                serve(_create_catchall_rest_app()) as api_url,
                serve(
                    create_gateway(
                        str(spec_path),
                        api_url,
                        poll_interval_secs=0.15,
                        custom_actions_dir="",
                    )
                ) as gw_url,
                httpx.AsyncClient() as http,
                Client(gw_url + "/mcp") as mcp,
            ):
                ready = (await http.get(gw_url + "/ready")).raise_for_status().json()
                assert ready["ready"] is True
                assert ready["openapi_tools"] == 150

                # Simulate dynamic OpenAPI expansion: remove first 10 ops, add +50 brand new ops -> 190 total
                spec_v2 = _build_large_openapi_spec(140, start_idx=10)
                extra_50 = _build_large_openapi_spec(50, start_idx=200, extra_tag="NewTag")
                spec_v2["paths"].update(extra_50["paths"])
                spec_path.write_text(json.dumps(spec_v2), encoding="utf-8")

                for _ in range(40):
                    health = (await http.get(gw_url + "/health")).raise_for_status().json()
                    if health["tools"] == 190 and health["reload_count"] >= 2:
                        break
                    await asyncio.sleep(0.1)
                else:
                    raise AssertionError(f"Catalog did not hot-reload to 190 tools: {health}")

                assert len(health["last_diff"]["added"]) == 50
                assert len(health["last_diff"]["removed"]) == 10

                found = await call(mcp, "search", {"query": "res_249"})
                assert [t["name"] for t in found["result"]] == ["op_newtag_249"]

                code_found = await call(
                    mcp,
                    "search",
                    {"code": "[t['name'] for t in tools if 'NewTag' in t['tags']]"},
                )
                assert len(code_found["result"]) == 50

                # Execute one of the newly dynamically added PATCH ops (203 % 3 == 2 -> PATCH)
                exec_res = await call(
                    mcp,
                    "execute",
                    {
                        "plan": {
                            "steps": [
                                {
                                    "id": "call_new",
                                    "tool": "op_newtag_203",
                                    "arguments": {"body": {"note": "hot-reloaded-patch"}},
                                }
                            ],
                            "return": ["call_new"],
                        }
                    },
                )
                assert exec_res["call_new"]["ok"] is True
                assert exec_res["call_new"]["method"] == "PATCH"

    asyncio.run(check())


def test_concurrent_search_execute_and_hot_reload_plus_nested_action_restart():
    async def check():
        demo = create_demo_api()
        with tempfile.TemporaryDirectory() as actions_dir:
            actions_path = Path(actions_dir)
            # Save nested action where `a_wrapper` alphabetically precedes `z_helper` on disk
            (actions_path / "a_wrapper.json").write_text(
                json.dumps(
                    {
                        "name": "a_wrapper",
                        "description": "Calls z_helper",
                        "tags": ["Custom"],
                        "input_schema": {
                            "type": "object",
                            "properties": {"pid": {"type": "string"}},
                            "required": ["pid"],
                        },
                        "plan": {
                            "steps": [{"id": "inner", "tool": "z_helper", "arguments": {"pid": {"$input": "pid"}}}],
                            "return": ["inner"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            (actions_path / "z_helper.json").write_text(
                json.dumps(
                    {
                        "name": "z_helper",
                        "description": "Fetches payment",
                        "tags": ["Custom"],
                        "input_schema": {
                            "type": "object",
                            "properties": {"pid": {"type": "string"}},
                            "required": ["pid"],
                        },
                        "plan": {
                            "steps": [{"id": "p", "tool": "get_payment", "arguments": {"payment_id": {"$input": "pid"}}}],
                            "return": ["p"],
                        },
                    }
                ),
                encoding="utf-8",
            )

            async with (
                serve(demo) as api_url,
                serve(
                    create_gateway(
                        api_url + "/openapi.json",
                        api_url,
                        poll_interval_secs=0,
                        custom_actions_dir=actions_dir,
                    )
                ) as gw_url,
                httpx.AsyncClient() as http,
                Client(gw_url + "/mcp") as mcp,
            ):
                # Topological loader loaded both z_helper and a_wrapper cleanly
                actions = (await http.get(gw_url + "/actions")).raise_for_status().json()
                assert {a["name"] for a in actions["actions"]} == {"a_wrapper", "z_helper"}

                wrap_out = await call(
                    mcp,
                    "execute",
                    {"plan": {"steps": [{"id": "w", "tool": "a_wrapper", "arguments": {"pid": "demo-1"}}], "return": ["w"]}},
                )
                assert wrap_out["w"]["inner"]["p"]["id"] == "demo-1"

                # Concurrent search + execute + dry_run + dynamic OpenAPI reload mid-flight
                async def do_search(i: int):
                    if i % 2 == 0:
                        return await call(mcp, "search", {"query": "payment"})
                    return await call(mcp, "search", {"code": "[t['name'] for t in tools[:3]]"})

                async def do_exec(i: int):
                    return await call(
                        mcp,
                        "execute",
                        {
                            "dry_run": (i % 3 == 0),
                            "plan": {
                                "steps": [{"id": "p", "tool": "get_payment", "arguments": {"payment_id": "demo-2"}}],
                                "return": ["p"],
                            },
                        },
                    )

                async def do_reload(i: int):
                    await http.post(
                        api_url + "/_demo/add-custom-route",
                        json={"path": f"/dyn/check_{i}", "operation_id": f"dyn_check_{i}", "summary": "Dyn"},
                    )
                    return (await http.post(gw_url + "/reload")).raise_for_status().json()

                results = await asyncio.gather(
                    *[do_search(i) for i in range(8)],
                    *[do_exec(i) for i in range(8)],
                    *[do_reload(i) for i in range(3)],
                )
                assert len(results) == 19

    asyncio.run(check())


def test_sqlite_persistence_across_restart_and_no_plaintext_token():
    async def check():
        demo = create_demo_api()
        with tempfile.TemporaryDirectory() as data_dir:
            async with serve(demo) as api_url:
                cfg = GatewayConfig(
                    openapi_source=api_url + "/openapi.json",
                    rest_base_url=api_url,
                    poll_interval_secs=0,
                    data_dir=data_dir,
                    admin_api_key="test-admin",
                    agent_tokens="test-admin-agent=admin",
                )

                # Phase 1: create agent, enable HITL, queue an approval, install pack & deliver webhook
                async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient(headers={"X-Admin-Key": "test-admin"}) as http, Client(gw_url + "/mcp", auth="test-admin-agent") as mcp:
                    created = (
                        await http.post(gw_url + "/agents", json={"name": "persisted-support", "role": "support"})
                    ).raise_for_status().json()
                    support_token = created["token"]

                    (await http.post(gw_url + "/policy", json={"enabled": True, "amount_threshold": 5000})).raise_for_status()
                    blocked = await call(
                        mcp,
                        "execute",
                        {
                            "plan": {
                                "steps": [
                                    {"id": "ref", "tool": "create_refund", "arguments": {"body": {"payment_id": "demo-1", "reason": "persist"}}}
                                ],
                                "return": ["ref"],
                            }
                        },
                    )
                    assert blocked["status"] == "approval_required"
                    approval_id = blocked["approval_id"]

                    (await http.post(gw_url + "/packs/shop_starter/install")).raise_for_status()
                    (
                        await http.post(
                            gw_url + "/webhooks/rules",
                            json={
                                "event": "payment.waiting_for_capture",
                                "action_name": "capture_if_pending",
                                "argument_mapping": {"payment_id": "object.id"},
                            },
                        )
                    ).raise_for_status()
                    (
                        await http.post(
                            gw_url + "/webhooks/yookassa",
                            json={"type": "notification", "event": "payment.waiting_for_capture", "object": {"id": "demo-3"}},
                        )
                    ).raise_for_status()

                # Verify SQLite file never contains plaintext token
                db_path = Path(data_dir) / "gateway.db"
                assert support_token.encode("utf-8") not in db_path.read_bytes()
                conn = sqlite3.connect(str(db_path))
                assert conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0] == 1
                conn.close()

                # Phase 2: fresh gateway process reusing same DATA_DIR
                async with serve(create_gateway(config=cfg)) as gw_url2, httpx.AsyncClient(headers={"X-Admin-Key": "test-admin"}) as http2:
                    auth_st = (await http2.get(gw_url2 + "/auth/status")).raise_for_status().json()
                    assert auth_st["persistence_enabled"] is True

                    pol = (await http2.get(gw_url2 + "/policy")).raise_for_status().json()
                    assert pol == {"enabled": True, "amount_threshold": 5000}

                    # Existing support token still authenticates and sees support scope
                    async with Client(gw_url2 + "/mcp", auth=support_token) as support_mcp:
                        listed = await call(support_mcp, "search", {})
                        assert all(t["method"] in {"GET", "POST", "ACTION"} for t in listed["result"])

                    # Queued HITL approval survived restart and executes cleanly
                    approved = (await http2.post(gw_url2 + f"/approvals/{approval_id}/approve")).raise_for_status().json()
                    assert approved["approval"]["status"] == "executed"

                    # Webhook log & metrics survived restart
                    wh_log = (await http2.get(gw_url2 + "/webhooks/log")).raise_for_status().json()
                    assert len(wh_log["deliveries"]) == 1
                    metrics = (await http2.get(gw_url2 + "/metrics")).raise_for_status().json()
                    assert metrics["totals"]["execute_calls"] >= 1
                    assert len(metrics["events"]) >= 2

    asyncio.run(check())


def test_admin_auth_webhook_security_rate_limit_and_headers():
    async def check():
        demo = create_demo_api()
        async with serve(demo) as api_url:
            cfg = GatewayConfig(
                openapi_source=api_url + "/openapi.json",
                rest_base_url=api_url,
                poll_interval_secs=0,
                admin_api_key="adm-secret-999",
                webhook_secret="wh-secret-42",
                webhook_allowed_cidrs="yookassa",
                trust_proxy_headers=True,
                rate_limit_rpm=5,
            )
            async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient() as http:
                # Public health/ready/ui work without admin key and carry security headers
                ready = await http.get(gw_url + "/ready")
                assert ready.status_code == 200
                assert ready.headers["x-content-type-options"] == "nosniff"
                assert ready.headers["x-frame-options"] == "DENY"
                assert ready.headers["x-request-id"]

                # Management endpoints require X-Admin-Key
                assert (await http.get(gw_url + "/agents")).status_code == 401
                assert (await http.post(gw_url + "/policy", json={"enabled": True})).status_code == 401
                assert (await http.post(gw_url + "/reload")).status_code == 401
                assert (await http.post(gw_url + "/api/execute", json={"steps": [], "return": []})).status_code == 401

                adm_hdrs = {"X-Admin-Key": "adm-secret-999", "X-Forwarded-For": "10.1.1.1"}
                (await http.post(gw_url + "/packs/shop_starter/install", headers=adm_hdrs)).raise_for_status()
                (
                    await http.post(
                        gw_url + "/webhooks/rules",
                        headers=adm_hdrs,
                        json={
                            "event": "payment.waiting_for_capture",
                            "action_name": "capture_if_pending",
                            "argument_mapping": {"payment_id": "object.id"},
                        },
                    )
                ).raise_for_status()

                wh_body = {"type": "notification", "event": "payment.waiting_for_capture", "object": {"id": "demo-3"}}
                # Blocked when secret wrong
                r_bad_sec = await http.post(
                    gw_url + "/webhooks/yookassa",
                    headers={"X-Webhook-Secret": "wrong", "X-Forwarded-For": "185.71.76.10"},
                    json=wh_body,
                )
                assert r_bad_sec.status_code == 403

                # Blocked when IP is outside YooKassa CIDRs
                r_bad_ip = await http.post(
                    gw_url + "/webhooks/yookassa",
                    headers={"X-Webhook-Secret": "wh-secret-42", "X-Forwarded-For": "1.2.3.4"},
                    json=wh_body,
                )
                assert r_bad_ip.status_code == 403

                # Allowed from official YooKassa CIDR with secret
                r_ok = await http.post(
                    gw_url + "/webhooks/yookassa?secret=wh-secret-42",
                    headers={"X-Forwarded-For": "185.71.76.10"},
                    json=wh_body,
                )
                assert r_ok.status_code == 200
                assert r_ok.json()["matched_rules"] == 1

                # Rate limiting on /api/search for a clean client IP (rpm=5)
                rl_hdrs = {"X-Admin-Key": "adm-secret-999", "X-Forwarded-For": "203.0.113.39"}
                for _ in range(5):
                    assert (await http.post(gw_url + "/api/search", headers=rl_hdrs, json={})).status_code == 200
                limited = await http.post(gw_url + "/api/search", headers=rl_hdrs, json={})
                assert limited.status_code == 429
                assert int(limited.headers["retry-after"]) >= 1

    asyncio.run(check())


def test_actionable_errors_duplicate_guard_get_retry_and_response_truncation():
    spec = {
        "openapi": "3.0.2",
        "paths": {
            "/payments/{id}": {
                "get": {
                    "operationId": "get_payment",
                    "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/payments": {
                "post": {
                    "operationId": "create_payment",
                    "parameters": [
                        {"name": "Idempotence-Key", "in": "header", "required": True, "schema": {"type": "string"}}
                    ],
                    "requestBody": {"required": True, "content": {"application/json": {"schema": {"type": "object"}}}},
                    "responses": {"200": {"description": "OK"}},
                }
            },
            "/huge": {
                "get": {"operationId": "list_huge", "responses": {"200": {"description": "OK"}}}
            },
        },
    }

    counts = {"get_flaky": 0, "post": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/payments/flaky":
            counts["get_flaky"] += 1
            if counts["get_flaky"] <= 2:
                return httpx.Response(503, json={"description": "Temporary outage"})
            return httpx.Response(200, json={"id": "flaky", "status": "succeeded"})
        if request.url.path == "/huge":
            return httpx.Response(200, json=[{"id": f"item-{i}", "payload": "x" * 120} for i in range(800)])
        if request.url.path == "/payments" and request.method == "POST":
            counts["post"] += 1
            body = json.loads(request.content.decode("utf-8"))
            amt = body.get("amount")
            if amt == 111:
                return httpx.Response(503, json={"description": "Downstream error"})
            if amt == 400:
                return httpx.Response(400, json={"code": "invalid_request", "parameter": "amount", "description": "Bad amount"})
            if amt == 401:
                return httpx.Response(401, json={"description": "Unauthorized"})
            if amt == 404:
                return httpx.Response(404, json={"description": "Not found"})
            return httpx.Response(201, json={"id": f"pay-{counts['post']}", "amount": amt})
        return httpx.Response(404, json={"detail": "unknown"})

    async def check():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            registry = ToolRegistry(
                "http://api.test",
                http,
                dedup_window_secs=30.0,
                max_response_bytes=8192,
            )
            registry.replace(compile_openapi(spec).tools)

            # Safe GET automatically retries transient 503 x2 -> 200
            ok_get = await registry.call("get_payment", {"id": "flaky"})
            assert ok_get["id"] == "flaky"
            assert counts["get_flaky"] == 3

            # Non-idempotent POST does NOT retry on 503
            with pytest.raises(ValueError, match="Временная ошибка внешнего API"):
                await registry.call("create_payment", {"body": {"amount": 111}})
            assert counts["post"] == 1

            # Actionable hints on 400 / 401 / 404
            with pytest.raises(ValueError, match=r"\[parameter=amount\].*search\(names="):
                await registry.call("create_payment", {"body": {"amount": 400}})
            with pytest.raises(ValueError, match="учётные данные"):
                await registry.call("create_payment", {"body": {"amount": 401}})
            with pytest.raises(ValueError, match="GET/list"):
                await registry.call("create_payment", {"body": {"amount": 404}})

            # Large list response truncated safely under budget
            huge = await registry.call("list_huge", {})
            assert huge["_truncated"] is True
            assert huge["raw_bytes"] == registry.max_response_bytes + 1
            assert huge["preview"].startswith('[{"id":"item-0"')

            # Duplicate mutation guard blocks accidental identical retry without explicit Idempotence-Key
            first = await registry.call("create_payment", {"body": {"amount": 2500}})
            assert first["id"].startswith("pay-")
            with pytest.raises(ValueError, match="повторный изменяющий вызов"):
                await registry.call("create_payment", {"body": {"amount": 2500}})

            # Explicit Idempotence-Key bypasses DuplicateGuard cleanly
            explicit = await registry.call(
                "create_payment",
                {"Idempotence-Key": "manual-key-2", "body": {"amount": 2500}},
            )
            assert explicit["id"].startswith("pay-")

    asyncio.run(check())


def test_custom_roles_per_key_scopes_and_account_isolation():
    async def check():
        demo = create_demo_api()
        with tempfile.TemporaryDirectory() as tmpdir:
            async with serve(demo) as api_url:
                cfg = GatewayConfig(
                    openapi_source=api_url + "/openapi.json",
                    rest_base_url=api_url,
                    poll_interval_secs=0,
                    data_dir=tmpdir,
                    admin_api_key="test-admin",
                )
                async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient(headers={"X-Admin-Key": "test-admin"}) as http:
                    # 1. Create custom role `cashier`
                    role_res = (
                        await http.post(
                            gw_url + "/roles",
                            json={
                                "name": "cashier",
                                "label": "Кассир",
                                "description": "Только платежи до 5000 коп.",
                                "allowed_methods": ["GET", "POST"],
                                "allowed_tools": ["list_payments", "create_payment", "get_payment"],
                                "denied_tools": ["create_refund"],
                                "can_save_actions": False,
                                "max_amount_minor": 5000,
                            },
                        )
                    ).raise_for_status().json()
                    assert role_res["role"]["name"] == "cashier"
                    assert role_res["role"]["builtin"] is False

                    # 2. Save isolated custom actions for shop_1551443 vs shop_2049102
                    (
                        await http.post(
                            gw_url + "/api/actions",
                            json={
                                "name": "shop1_action",
                                "description": "Action for shop 1",
                                "account_id": "shop_1551443",
                                "input_schema": {"type": "object", "properties": {}},
                                "plan": {"steps": [{"id": "l", "tool": "list_payments", "arguments": {}}], "return": ["l"]},
                            },
                        )
                    ).raise_for_status()
                    (
                        await http.post(
                            gw_url + "/api/actions",
                            json={
                                "name": "shop2_action",
                                "description": "Action for shop 2",
                                "account_id": "shop_2049102",
                                "input_schema": {"type": "object", "properties": {}},
                                "plan": {"steps": [{"id": "l", "tool": "list_payments", "arguments": {}}], "return": ["l"]},
                            },
                        )
                    ).raise_for_status()

                    # 3. Issue key for `cashier` on shop_1551443 with extra per-key deny on `get_payment`
                    cashier = (
                        await http.post(
                            gw_url + "/agents",
                            json={
                                "name": "Касса-1",
                                "role": "cashier",
                                "account_id": "shop_1551443",
                                "denied_tools": ["get_payment"],
                            },
                        )
                    ).raise_for_status().json()
                    cashier_tok = cashier["token"]

                    async with Client(gw_url + "/mcp", auth=cashier_tok) as cmcp:
                        res = await call(cmcp, "search", {})
                        names = {t["name"] for t in res["result"]}
                        assert names == {"list_payments", "create_payment", "shop1_action"}
                        assert "get_payment" not in names
                        assert "create_refund" not in names
                        assert "shop2_action" not in names

                        # Under limit succeeds
                        ok_pay = await call(
                            cmcp,
                            "execute",
                            {"plan": {"steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 3000, "description": "Coffee"}}}], "return": ["p"]}},
                        )
                        assert ok_pay["p"]["amount"] == 3000

                        # Over limit rejected
                        with pytest.raises(Exception, match="превышает лимит"):
                            await call(
                                cmcp,
                                "execute",
                                {"plan": {"steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 6000, "description": "Too big"}}}], "return": ["p"]}},
                            )

                        # Cross-account action blocked
                        with pytest.raises(Exception, match="Unknown tool"):
                            await call(
                                cmcp,
                                "execute",
                                {"plan": {"steps": [{"id": "s2", "tool": "shop2_action", "arguments": {}}], "return": ["s2"]}},
                            )

                    # 4. Admin agent bound to shop_2049102 sees ONLY shop2_action among Custom tools
                    adm2 = (
                        await http.post(
                            gw_url + "/agents",
                            json={"name": "Кофейня-бот", "role": "admin", "account_id": "shop_2049102"},
                        )
                    ).raise_for_status().json()
                    async with Client(gw_url + "/mcp", auth=adm2["token"]) as a2mcp:
                        custom2 = [t["name"] for t in (await call(a2mcp, "search", {"tag": "Custom"}))["result"]]
                        assert custom2 == ["shop2_action"]

    asyncio.run(check())


def test_dynamic_openapi_overlay_and_full_admin_reset():
    async def check():
        demo = create_demo_api()
        with tempfile.TemporaryDirectory() as tmpdir:
            async with serve(demo) as api_url:
                cfg = GatewayConfig(
                    openapi_source=api_url + "/openapi.json",
                    rest_base_url=api_url,
                    poll_interval_secs=0,
                    data_dir=tmpdir,
                    admin_api_key="test-admin",
                    agent_tokens="test-admin-agent=admin",
                )
                async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient(headers={"X-Admin-Key": "test-admin"}) as http, Client(gw_url + "/mcp", auth="test-admin-agent") as mcp:
                    # 1. Dynamically add an OpenAPI operation through overlay
                    ov = (
                        await http.post(
                            gw_url + "/openapi/custom",
                            json={
                                "method": "POST",
                                "path": "/promo/apply",
                                "operation_id": "promo_apply",
                                "summary": "Применить промокод к заказу",
                                "tag": "Promo",
                                "body_fields": [{"name": "code", "type": "string", "required": True}],
                            },
                        )
                    ).raise_for_status().json()
                    assert ov["entry"]["operation_id"] == "promo_apply"

                    mapping = (await http.get(gw_url + "/mapping")).raise_for_status().json()
                    promo_item = next(i for i in mapping["items"] if i["name"] == "promo_apply")
                    assert promo_item["is_new"] is True
                    assert promo_item["is_overlay"] is True

                    found = await call(mcp, "search", {"query": "promo_apply"})
                    assert [t["name"] for t in found["result"]] == ["promo_apply"]

                    # 2. Add role, agent, custom action, webhook rule, HITL approval & metrics events
                    (await http.post(gw_url + "/roles", json={"name": "temp_role", "label": "Temp", "allowed_methods": ["GET"]})).raise_for_status()
                    (await http.post(gw_url + "/agents", json={"name": "temp-bot", "role": "temp_role"})).raise_for_status()
                    (await http.post(gw_url + "/packs/shop_starter/install")).raise_for_status()
                    (await http.post(gw_url + "/webhooks/rules", json={"event": "payment.waiting_for_capture", "action_name": "capture_if_pending", "argument_mapping": {"payment_id": "object.id"}})).raise_for_status()
                    (await http.post(gw_url + "/policy", json={"enabled": True, "amount_threshold": 5000})).raise_for_status()
                    await call(mcp, "execute", {"plan": {"steps": [{"id": "r", "tool": "create_refund", "arguments": {"body": {"payment_id": "demo-1", "reason": "x"}}}], "return": ["r"]}})

                    # 3. Full factory reset
                    reset_res = (await http.post(gw_url + "/admin/reset")).raise_for_status().json()
                    assert reset_res["reset"] is True
                    assert reset_res["openapi_tools"] == 7

                    assert (await http.get(gw_url + "/openapi/custom")).raise_for_status().json()["items"] == []
                    assert (await http.get(gw_url + "/actions")).raise_for_status().json()["count"] == 0
                    assert [agent["id"] for agent in (await http.get(gw_url + "/agents")).json()["agents"]] == ["env_1"]
                    assert [r["name"] for r in (await http.get(gw_url + "/roles")).raise_for_status().json()["roles"]] == ["admin", "support", "analyst"]
                    assert (await http.get(gw_url + "/webhooks/rules")).raise_for_status().json()["rules"] == []
                    assert (await http.get(gw_url + "/approvals")).raise_for_status().json()["approvals"] == []
                    assert (await http.get(gw_url + "/metrics")).raise_for_status().json()["totals"]["total_mcp_calls"] == 0

                # 4. Restart gateway on same DATA_DIR -> confirm reset persisted in SQLite & disk
                async with serve(create_gateway(config=cfg)) as gw_url2, httpx.AsyncClient(headers={"X-Admin-Key": "test-admin"}) as http2:
                    assert (await http2.get(gw_url2 + "/openapi/custom")).raise_for_status().json()["items"] == []
                    assert (await http2.get(gw_url2 + "/actions")).raise_for_status().json()["count"] == 0
                    assert [agent["id"] for agent in (await http2.get(gw_url2 + "/agents")).json()["agents"]] == ["env_1"]
                    assert len((await http2.get(gw_url2 + "/roles")).raise_for_status().json()["roles"]) == 3

    asyncio.run(check())


def test_passwordless_accounts_isolated_metrics_same_name_actions_and_admin_panel():
    async def check():
        demo = create_demo_api()
        with tempfile.TemporaryDirectory() as tmpdir:
            async with serve(demo) as api_url:
                async with httpx.AsyncClient() as spec_http:
                    demo_spec = (await spec_http.get(api_url + "/openapi.json")).raise_for_status().json()
                large = _build_large_openapi_spec(120)
                demo_spec["paths"].update(large["paths"])
                demo_spec.setdefault("components", {}).setdefault("schemas", {}).update(large["components"]["schemas"])
                spec_path = Path(tmpdir) / "merged_openapi.json"
                spec_path.write_text(json.dumps(demo_spec), encoding="utf-8")

                cfg = GatewayConfig(
                    openapi_source=str(spec_path),
                    rest_base_url=api_url,
                    poll_interval_secs=0,
                    data_dir=tmpdir,
                    admin_api_key="adm-secret-acc",
                )
                adm_hdrs = {"X-Admin-Key": "adm-secret-acc"}

                async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient() as http:
                    # 1. Passwordless login by nickname (no admin key needed!)
                    r_alice = await http.post(gw_url + "/accounts/login", json={"nickname": "@Alice_Shop", "label": "Алиса"})
                    assert r_alice.status_code == 201
                    assert r_alice.json()["account"]["id"] == "alice_shop"

                    r_alice_again = await http.post(gw_url + "/accounts/login", json={"nickname": "alice_shop"})
                    assert r_alice_again.status_code == 200
                    assert r_alice_again.json()["created"] is False

                    r_bob = await http.post(gw_url + "/accounts/login", json={"nickname": "bob", "label": "Боб"})
                    assert r_bob.status_code == 201

                    # 2. Both Alice and Bob save a custom action with the SAME name without collision!
                    for acc_id, marker_desc in (("alice_shop", "Алисин сценарий"), ("bob", "Бобов сценарий")):
                        save_res = (
                            await http.post(
                                gw_url + "/api/actions",
                                headers={**adm_hdrs, "X-Account-Id": acc_id},
                                json={
                                    "name": "shared_macro",
                                    "description": marker_desc,
                                    "tags": ["Custom"],
                                    "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
                                    "plan": {"steps": [{"id": "l", "tool": "list_payments", "arguments": {}}], "return": ["l"]},
                                },
                            )
                        ).raise_for_status().json()
                        assert save_res["account_id"] == acc_id

                    alice_actions = (await http.get(gw_url + "/actions?account_id=alice_shop")).raise_for_status().json()["actions"]
                    bob_actions = (await http.get(gw_url + "/actions?account_id=bob")).raise_for_status().json()["actions"]
                    assert len(alice_actions) == 1 and alice_actions[0]["description"] == "Алисин сценарий"
                    assert len(bob_actions) == 1 and bob_actions[0]["description"] == "Бобов сценарий"

                    # 3. Issue MCP keys for Alice and Bob and execute tool calls -> metrics stay strictly isolated
                    tok_alice = (
                        await http.post(
                            gw_url + "/agents",
                            headers=adm_hdrs,
                            json={"name": "alice-bot", "role": "admin", "account_id": "alice_shop"},
                        )
                    ).raise_for_status().json()["token"]
                    tok_bob = (
                        await http.post(
                            gw_url + "/agents",
                            headers=adm_hdrs,
                            json={"name": "bob-bot", "role": "admin", "account_id": "bob"},
                        )
                    ).raise_for_status().json()["token"]

                    async with Client(gw_url + "/mcp", auth=tok_alice) as a_mcp:
                        res = await call(a_mcp, "search", {"names": ["shared_macro"], "include_schemas": False})
                        assert res["result"][0]["description"] == "Алисин сценарий"
                        await call(a_mcp, "execute", {"plan": {"steps": [{"id": "p", "tool": "get_payment", "arguments": {"payment_id": "demo-1"}}, {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}}], "return": ["p", "r"]}})

                    m_alice = (await http.get(gw_url + "/metrics?account_id=alice_shop")).raise_for_status().json()
                    m_bob = (await http.get(gw_url + "/metrics?account_id=bob")).raise_for_status().json()
                    assert m_alice["totals"]["execute_calls"] == 1
                    assert m_alice["totals"]["total_rest_calls"] == 2
                    assert m_alice["totals"]["net_tokens_saved"] > 0
                    assert len(m_alice["events"]) >= 2

                    assert m_bob["totals"]["execute_calls"] == 0
                    assert m_bob["totals"]["total_rest_calls"] == 0
                    assert m_bob["totals"]["net_tokens_saved"] == 0
                    # Only Bob's save_action event
                    assert all(ev["account_id"] == "bob" for ev in m_bob["events"])

                    # 4. Admin panel account endpoints (protected by X-Admin-Key)
                    assert (await http.get(gw_url + "/admin/accounts")).status_code == 401
                    adm_list = (await http.get(gw_url + "/admin/accounts", headers=adm_hdrs)).raise_for_status().json()["accounts"]
                    by_id = {a["id"]: a for a in adm_list}
                    assert {"shop_1551443", "alice_shop", "bob"} <= set(by_id)
                    assert by_id["alice_shop"]["actions_count"] == 1
                    assert by_id["alice_shop"]["agents_count"] == 1
                    assert by_id["alice_shop"]["net_tokens_saved"] > 0

                    # Delete Bob via admin -> Bob's actions, keys, metrics removed; Alice untouched
                    del_bob = (await http.delete(gw_url + "/admin/accounts/bob", headers=adm_hdrs)).raise_for_status().json()
                    assert del_bob["deleted"] == "bob"
                    assert del_bob["removed_actions"] == 1
                    assert del_bob["removed_agents"] == 1
                    assert (await http.get(gw_url + "/actions?account_id=bob")).raise_for_status().json()["count"] == 0
                    assert (await http.get(gw_url + "/actions?account_id=alice_shop")).raise_for_status().json()["count"] == 1

                # 5. Restart gateway on same SQLite DATA_DIR -> verify Alice's account, actions, and metrics persisted and Bob stayed deleted
                async with serve(create_gateway(config=cfg)) as gw_url2, httpx.AsyncClient() as http2:
                    accs2 = {a["id"] for a in (await http2.get(gw_url2 + "/accounts")).raise_for_status().json()["accounts"]}
                    assert "alice_shop" in accs2 and "bob" not in accs2

                    m_alice2 = (await http2.get(gw_url2 + "/metrics?account_id=alice_shop")).raise_for_status().json()
                    assert m_alice2["totals"]["execute_calls"] == 1
                    assert m_alice2["totals"]["total_rest_calls"] == 2
                    assert m_alice2["totals"]["net_tokens_saved"] > 0

                    alice_actions2 = (await http2.get(gw_url2 + "/actions?account_id=alice_shop")).raise_for_status().json()["actions"]
                    assert len(alice_actions2) == 1 and alice_actions2[0]["name"] == "shared_macro"

    asyncio.run(check())
