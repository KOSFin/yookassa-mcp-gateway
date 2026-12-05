import asyncio
import sqlite3

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from starlette.requests import Request

import gateway.metrics as metrics_module
import gateway.watcher as watcher
from gateway.actions import DEFAULT_ACCOUNT_ID, CustomAction
from gateway.compiler import Tool
from gateway.config import GatewayConfig
from gateway.executor import Plan, execute_plan_with_stats
from gateway.main import create_gateway
from gateway.policy import ApprovalPolicy, ApprovalStore, _extract_amount_minor_units
from gateway.registry import ToolRegistry
from gateway.scopes import ROLES, check_amount_scope
from gateway.security import extract_client_ip, parse_allowed_cidrs
from gateway.storage import GatewayStorage
from mock_api.main import create_demo_api
from tests.test_gateway import call, serve


def test_proxy_ip_uses_socket_peer_or_rightmost_untrusted_hop():
    def address(peer, headers, trusted=(), enabled=True):
        request = Request({
            "type": "http",
            "client": (peer, 1234),
            "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
        })
        return extract_client_ip(request, enabled, trusted)

    spoofed = {"x-forwarded-for": "185.71.76.10, 203.0.113.31, 10.1.2.3",
               "cf-connecting-ip": "185.71.76.10"}
    assert address("198.51.100.2", spoofed) == "198.51.100.2"
    assert address("192.168.10.2", spoofed) == "203.0.113.31"
    assert address("::1", {"cf-connecting-ip": "185.71.76.10"}) == "185.71.76.10"
    assert address("127.0.0.1", spoofed, enabled=False) == "127.0.0.1"
    explicit = parse_allowed_cidrs("198.51.100.2")
    assert address("198.51.100.2", {"x-forwarded-for": "203.0.113.31"}, explicit, enabled=False) == "203.0.113.31"
    assert address("100.64.0.1", spoofed) == "100.64.0.1"


def _mcp_tool(name, properties=None):
    return Tool(
        name, name, "MCP", "http://127.0.0.1/hackathon", (), False,
        {"type": "object", "properties": properties or {}}, None, source="upstream_mcp",
    )


def test_minor_units_and_runtime_checks_cover_resolved_dynamic_amounts():
    assert _extract_amount_minor_units({"amount": "50000.00"}) == 5_000_000
    assert _extract_amount_minor_units({"body": {"amount": "500"}}) == 50_000
    assert _extract_amount_minor_units({"amount": {"value": "0.29"}}) == 29
    assert _extract_amount_minor_units({"amount": "501.00", "body": {"amount": 1}}) == 50_100

    class Bridge:
        writes = 0

        async def call_tool(self, name, arguments):
            if name == "get_quote":
                return {"price": "501.00", "items": [{"price": "502.00"}]}
            self.writes += 1
            return {"ok": True}

    async def check():
        async with httpx.AsyncClient() as http:
            bridge = Bridge()
            registry = ToolRegistry("http://mock", http)
            registry.replace_upstream((_mcp_tool("get_quote"), _mcp_tool("create_payment")), {}, bridge)
            registry.register_action(CustomAction(
                name="pay_quote", description="Pay quote", tags=(),
                input_schema={"type": "object", "properties": {"price": {"type": "string"}}},
                plan={"steps": [
                    {"id": "p", "tool": "create_payment", "arguments": {"amount": {"$input": "price"}}},
                ], "return": ["p"]},
            ))
            plan = Plan.model_validate({"steps": [
                {"id": "quote", "tool": "get_quote"},
                {"id": "ref", "tool": "create_payment", "arguments": {"amount": {"$ref": "quote.price"}}},
                {"id": "item", "tool": "create_payment", "for_each": {"$ref": "quote.items"},
                 "arguments": {"amount": {"$item": "price"}}},
                {"id": "tpl", "tool": "create_payment", "arguments": {"amount": {"$template": "{quote.price}"}}},
                {"id": "inp", "tool": "pay_quote", "arguments": {"price": "503.00"}},
            ], "return": ["ref", "item", "tpl", "inp"], "on_error": "continue"})
            policy = ApprovalPolicy(enabled=True, amount_threshold=50_000)
            assert {finding.step_id for finding in policy.inspect_plan(plan, registry)} == {"ref", "item", "tpl", "inp.p"}

            def hitl(tool, args):
                policy.check_runtime_amount(tool, args, approved=False)

            result, _ = await execute_plan_with_stats(plan, registry, _before_call=hitl)
            assert "подтверждения" in result["item"][0]["error"]
            assert all("подтверждения" in result[key]["error"] for key in ("ref", "tpl", "inp"))

            def rbac(tool, args):
                policy.check_runtime_amount(tool, args, approved=True)
                check_amount_scope(tool, args, ROLES["support"])

            result, _ = await execute_plan_with_stats(plan, registry, _before_call=rbac)
            assert "превышает лимит" in result["item"][0]["error"]
            assert all("превышает лимит" in result[key]["error"] for key in ("ref", "tpl", "inp"))
            assert bridge.writes == 0

    asyncio.run(check())


def test_approval_account_migration_and_compare_and_set(tmp_path):
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as conn:
        conn.execute("""CREATE TABLE approvals (
            id TEXT PRIMARY KEY, plan_hash TEXT NOT NULL, plan_json TEXT NOT NULL, risky_steps_json TEXT NOT NULL,
            status TEXT NOT NULL, created_at TEXT NOT NULL, resolved_at TEXT, result_json TEXT, error TEXT
        )""")
        conn.execute("INSERT INTO approvals VALUES ('legacy', 'hash', '{}', '[]', 'pending', 'old', NULL, NULL, NULL)")

    first = GatewayStorage(db)
    second = GatewayStorage(db)
    try:
        approvals = ApprovalStore(storage=first)
        assert approvals.get("legacy").account_id == DEFAULT_ACCOUNT_ID
        item = approvals.create({"steps": []}, [], "alice", 5000)
        approvals.approve(item.id)
        other_store = ApprovalStore(storage=second)
        assert other_store.get(item.id).max_amount_minor == 5000
        with pytest.raises(ValueError, match="Unknown approval"):
            approvals.consume_for_plan(item.id, item.plan, "bob")
        assert approvals.consume_for_plan(item.id, item.plan, "alice").status == "executing"
        with pytest.raises(ValueError, match="already changed"):
            other_store.consume_for_plan(item.id, item.plan, "alice")
    finally:
        first.close()
        second.close()


def test_upstream_reserves_mutation_before_await_and_truncates_reads_and_writes():
    class Bridge:
        def __init__(self):
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.mutations = 0

        async def call_tool(self, name, arguments):
            if name == "create_payment":
                self.mutations += 1
                self.entered.set()
                await self.release.wait()
            return {"items": [{"id": "x", "content": "Я" * 10000}]}

    async def check():
        async with httpx.AsyncClient() as http:
            bridge = Bridge()
            registry = ToolRegistry("http://mock", http, dedup_window_secs=20, max_response_bytes=4096)
            registry.replace_upstream((_mcp_tool("create_payment"), _mcp_tool("get_payment")), {}, bridge)
            first = asyncio.create_task(registry.call("create_payment", {}))
            await asyncio.wait_for(bridge.entered.wait(), 2)
            try:
                with pytest.raises(ValueError, match="повторный изменяющий вызов"):
                    await registry.snapshot().call("create_payment", {})
            finally:
                bridge.release.set()
            assert (await first)["_truncated"]
            with pytest.raises(ValueError, match="повторный изменяющий вызов"):
                await registry.call("create_payment", {})
            for _ in range(2):
                result = await registry.call("get_payment", {})
                assert result["_truncated"] and result["items"] == []
            assert bridge.mutations == 1

    asyncio.run(check())


def test_demo_dashboard_and_account_header_do_not_grant_mutation_access(tmp_path):
    async def check():
        async with serve(create_demo_api()) as api_url:
            cfg = GatewayConfig(
                openapi_source=api_url + "/openapi.json", rest_base_url=api_url, poll_interval_secs=0,
                data_dir=str(tmp_path), admin_api_key="test-admin", demo_mode=True, strict_agent_auth=True,
                cors_allow_origins="https://ui.example.test",
            )
            async with serve(create_gateway(config=cfg)) as url, httpx.AsyncClient() as http:
                account = {"X-Account-Id": "alice", "X-Agent-Role": "admin"}
                admin = {**account, "X-Admin-Key": "test-admin"}
                assert (await http.get(url + "/")).status_code == 200
                assert (await http.get(url + "/health")).json()["demo_mode"] is True
                assert (await http.post(url + "/accounts/login", json={"nickname": "alice"})).status_code == 201
                assert (await http.post(url + "/api/search", headers=account, json={})).status_code == 200
                assert (await http.post(url + "/packs/shop_starter/install", headers=account)).json()["count"] == 4
                for route in ("/agents", "/policy", "/approvals", "/webhooks/rules", "/webhooks/log", "/admin/accounts"):
                    assert (await http.get(url + route, headers=account)).status_code == 200

                plan = {"steps": [{"id": "p", "tool": "create_payment", "arguments": {"body": {"amount": 100}}}],
                        "return": ["p"]}
                preview = await http.post(url + "/api/execute", headers=account, json={"plan": plan, "dry_run": True})
                assert preview.json()["summary"]["mutations_planned"] == 1
                assert (await http.post(url + "/api/execute", headers=account, json={"plan": plan})).status_code == 422
                assert (await http.delete(url + "/actions/payment_with_receipt", headers=account)).status_code == 401
                assert (await http.post(url + "/api/actions", headers=account, json={})).status_code == 401
                assert (await http.post(url + "/admin/reset", headers=account)).status_code == 401
                assert (await http.delete(url + "/admin/accounts/alice", headers=account)).status_code == 401
                assert (await http.post(url + "/openapi/custom", headers=account, json={})).status_code == 401

                token = (await http.post(url + "/agents", headers=admin, json={
                    "name": "alice-analyst", "role": "analyst", "account_id": "alice",
                })).raise_for_status().json()["token"]
                async with Client(StreamableHttpTransport(url + "/mcp", headers=account)) as mcp:
                    names = {tool["name"] for tool in (await call(mcp, "search", {}))["result"]}
                    assert "get_payment" in names and "create_payment" not in names
                    assert "запрещён" in await call(mcp, "execute", {"plan": plan}, error=True)

                origin = {"Origin": "https://ui.example.test"}
                response = (await http.get(url + "/api/dashboard", headers={**admin, **origin})).raise_for_status()
                dashboard = response.json()
                assert dashboard.keys() >= {
                    "health", "status", "demo_mode", "metrics", "mapping_summary", "packs", "actions", "approvals",
                    "policy", "roles", "agents", "webhooks_rules", "webhooks_events", "accounts", "events",
                }
                assert dashboard["demo_mode"] is True
                assert dashboard["health"]["status"] == dashboard["status"]
                assert dashboard["admin_auth_enabled"] and dashboard["admin_unlocked"]
                public = (await http.get(url + "/api/dashboard", headers=account)).raise_for_status().json()
                assert public["admin_auth_enabled"] and not public["admin_unlocked"] and public["agents"] == []
                assert dashboard["events"] == dashboard["metrics"]["events"]
                mapping = dashboard["mapping_summary"]
                assert mapping["count"] == len(mapping["tools"])
                assert all({"name", "path", "summary"} <= tool.keys() for tool in mapping["tools"])
                assert dashboard["account_id"] == dashboard["metrics"]["account_id"] == "alice"
                assert all(item["account_id"] == "alice" for item in dashboard["events"])
                assert {item["id"] for item in dashboard["accounts"]} == {"alice"}
                assert dashboard["agents"][0]["name"] == "alice-analyst"
                assert "token_preview" not in response.text and "token_hash" not in response.text
                assert token not in response.text
                assert dashboard["actions"] and "_token" not in str(dashboard["actions"])
                assert response.headers["access-control-allow-origin"] == origin["Origin"]
                assert "Mcp-Session-Id" in response.headers["access-control-expose-headers"]
                other = await http.get(url + "/api/dashboard", headers={
                    "Authorization": f"Bearer {token}", "X-Account-Id": "other",
                })
                assert other.status_code == 403
    asyncio.run(check())


def test_dynamic_tokens_enable_auth_and_sqlite_restores_it(tmp_path):
    async def check():
        async with serve(create_demo_api()) as api_url:
            cfg = GatewayConfig(
                openapi_source=api_url + "/openapi.json", rest_base_url=api_url, poll_interval_secs=0,
                data_dir=str(tmp_path), admin_api_key="test-admin",
            )
            for create in (True, False):
                async with serve(create_gateway(config=cfg)) as url, httpx.AsyncClient() as http:
                    if create:
                        (await http.post(url + "/agents", headers={"X-Admin-Key": "test-admin"},
                                         json={"name": "viewer", "role": "analyst"})).raise_for_status()
                    assert (await http.get(url + "/auth/status")).json()["strict_agent_auth"]
                    transport = StreamableHttpTransport(url + "/mcp", headers={"X-Agent-Role": "admin"})
                    async with Client(transport) as mcp:
                        assert "Требуется заголовок Authorization" in await call(mcp, "search", {}, error=True)
    asyncio.run(check())


def test_token_counts_are_cached_and_invalidate_on_catalog_changes(monkeypatch):
    sizes = 0
    original = metrics_module.estimate_tokens

    def counted(data):
        nonlocal sizes
        sizes += 1
        return original(data)

    monkeypatch.setattr(metrics_module, "estimate_tokens", counted)

    async def check():
        async with httpx.AsyncClient() as http:
            registry = ToolRegistry("http://mock", http)
            gateway_schema = [{"name": "search"}]
            metrics = metrics_module.GatewayMetrics()
            registry.replace((), spec_hash="initial")
            metrics.catalog_comparison(registry, gateway_schema)
            metrics.catalog_comparison(registry.for_account("alice"), gateway_schema)
            assert sizes == 2

            tool = _mcp_tool("get_payment")
            registry.replace_upstream((tool,), {}, None)
            assert metrics.catalog_comparison(registry, gateway_schema)["catalog_tools_count"] == 1
            metrics.catalog_comparison(registry, gateway_schema)
            assert sizes == 4
            metrics.tool_schema_size(registry, tool)
            metrics.tool_schema_size(registry.snapshot(), tool)
            assert sizes == 5

            registry.replace((), spec_hash="overlay")
            metrics.catalog_comparison(registry, gateway_schema)
            metrics.tool_schema_size(registry, tool)
            assert sizes == 8

    asyncio.run(check())


def test_upstream_resync_recovers_without_openapi_polling(monkeypatch):
    class FlakyBridge:
        url = "http://127.0.0.1/hackathon"
        calls = 0

        async def sync_tools(self):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("offline")
            return (_mcp_tool("get_payment"),), {}

    async def check():
        monkeypatch.setattr(watcher, "UPSTREAM_RETRY_SECS", 0.01)
        async with httpx.AsyncClient() as http:
            registry = ToolRegistry("http://mock", http)
            bridge = FlakyBridge()
            manager = watcher.CatalogManager("unused", registry, http, poll_interval_secs=0, upstream_bridge=bridge)
            await manager.sync_upstream()
            assert manager.upstream_error
            task = asyncio.create_task(manager.watch_loop())
            try:
                async with asyncio.timeout(2):
                    while not registry.list_upstream():
                        await asyncio.sleep(0.01)
                assert manager.upstream_error is None and bridge.calls == 2
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task

    asyncio.run(check())


def test_upstream_reuses_session_and_reconnects_without_replaying_mutation(monkeypatch):
    from types import SimpleNamespace

    import gateway.upstream as upstream

    sessions = []
    calls = []

    class MockClient:
        def __init__(self, transport, timeout):
            self.closed = False
            sessions.append(self)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            self.closed = True

        async def list_tools(self):
            return []

        async def call_tool(self, name, arguments, *, raise_on_error):
            calls.append(name)
            if name == "create_payment":
                raise OSError("test disconnect")
            return SimpleNamespace(content=[], is_error=False, structured_content={"ok": True})

    async def check():
        monkeypatch.setattr(upstream, "Client", MockClient)
        bridge = upstream.UpstreamMCPBridge("http://127.0.0.1/hackathon")
        try:
            assert await bridge.sync_tools() == ((), {})
            assert await bridge.call_tool("get_payment", {}) == {"ok": True}
            assert len(sessions) == 1
            with pytest.raises(ValueError, match="OSError"):
                await bridge.call_tool("create_payment", {})
            assert sessions[0].closed and len(sessions) == 1
            assert await bridge.call_tool("get_payment", {}) == {"ok": True}
            assert len(sessions) == 2
            assert calls == ["get_payment", "create_payment", "get_payment"]
        finally:
            await bridge.close()
        assert all(session.closed for session in sessions)

    asyncio.run(check())
