import asyncio
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
import yaml

from gateway.actions import DEFAULT_ACCOUNT_ID
from gateway.compiler import compile_openapi
from gateway.config import GatewayConfig
from gateway.demo import build_demo_plan
from gateway.main import create_gateway
from gateway.packs import install_pack, list_packs
from gateway.registry import ToolRegistry
from gateway.upstream import UpstreamMCPBridge
from scripts.benchmark_tokens import OFFICIAL_YOOKASSA_MCP_TOOLS
from tests.test_gateway import serve

SPEC = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"

OFFICIAL_OPERATIONS = {
    ("POST", "/payments"): "create_payment",
    ("GET", "/payments"): "get_payments",
    ("GET", "/payments/{payment_id}"): "get_payment",
    ("POST", "/refunds"): "create_refund",
    ("GET", "/refunds"): "get_refunds",
    ("GET", "/refunds/{refund_id}"): "get_refund",
    ("GET", "/receipts"): "get_receipts",
    ("POST", "/invoices"): "create_invoice",
    ("GET", "/invoices/{invoice_id}"): "get_invoice",
}


@pytest.mark.parametrize(("enabled", "expected"), [("", True), ("  ", True), ("false", False)])
def test_approval_enabled_falls_back_only_when_blank(monkeypatch, enabled, expected):
    monkeypatch.setenv("REQUIRE_APPROVAL", "true")
    monkeypatch.setenv("APPROVAL_ENABLED", enabled)
    assert GatewayConfig.from_env().require_approval is expected


def test_demo_plan_rejects_unknown_scenario_and_ignores_invalid_properties():
    openapi = compile_openapi(yaml.safe_load(SPEC.read_text())).tools
    upstream = replace(
        openapi[0], name="create_payment", method="MCP", source="upstream_mcp",
        input_schema={"type": "object", "properties": None},
    )
    async def check():
        async with httpx.AsyncClient() as http:
            registry = ToolRegistry("http://unused.invalid", http)
            registry.replace_upstream((upstream,), {"create_payment": "create_payment"}, None)
            with pytest.raises(ValueError, match="unknown"):
                build_demo_plan("unknown", registry)
            plan = build_demo_plan("payment_54fz_autopay", registry)
            assert plan["steps"][0]["tool"] == "post_payments"

    asyncio.run(check())


def test_refund_demo_prefers_official_mcp_when_its_schema_omits_receipt():
    openapi = compile_openapi(yaml.safe_load(SPEC.read_text())).tools
    official = next(tool for tool in OFFICIAL_YOOKASSA_MCP_TOOLS if tool["name"] == "create_refund")
    schema = {
        **official["inputSchema"],
        "properties": {
            name: official["inputSchema"]["properties"][name] for name in ("payment_id", "amount")
        },
        "additionalProperties": False,
    }
    refund = replace(
        openapi[0], name="yk_create_refund", method="MCP", source="upstream_mcp", input_schema=schema,
    )

    async def check():
        async with httpx.AsyncClient() as http:
            registry = ToolRegistry("http://unused.invalid", http)
            registry.replace(openapi)
            registry.replace_upstream((refund,), {"yk_create_refund": "create_refund"}, None)
            assert build_demo_plan("refund_hitl_preview", registry)["steps"] == [{
                "id": "refund", "tool": "yk_create_refund",
                "arguments": {
                    "amount": {"value": "2500.00", "currency": "RUB"},
                    "payment_id": "00000000-0000-4000-8000-000000000000",
                },
            }]

    asyncio.run(check())


def test_demo_uses_default_account_or_bearer_binding(tmp_path):
    config = GatewayConfig(
        openapi_source=str(SPEC), rest_base_url="http://127.0.0.1:1", demo_mode=True,
        admin_api_key="test-admin", poll_interval_secs=0, custom_actions_dir=str(tmp_path),
    )

    async def check():
        app = create_gateway(config=config)
        async with (
            serve(app) as url,
            httpx.AsyncClient(base_url=url, transport=httpx.ASGITransport(app=app)) as http,
        ):
            agent = (await http.post(
                url + "/agents", headers={"X-Admin-Key": "test-admin"},
                json={"name": "jury", "role": "analyst", "account_id": "jury"},
            )).raise_for_status().json()
            endpoint = url + "/api/demo/run"
            body = {"scenario": "catalog_search"}
            blank = {"X-Account-Id": ""}
            spaces = {"X-Account-Id": "  "}
            bearer = {"Authorization": f"Bearer {agent['token']}"}
            for headers, account in ((blank, DEFAULT_ACCOUNT_ID), (spaces, DEFAULT_ACCOUNT_ID),
                                     (bearer, "jury"), (bearer | spaces, "jury")):
                assert (await http.post(endpoint, json=body, headers=headers)).raise_for_status().json()["ok"]
                dashboard = (await http.get(url + "/api/dashboard", headers=headers)).raise_for_status().json()
                assert dashboard["metrics"]["events"][-1]["account_id"] == account
            assert (await http.post(endpoint, json=body, headers=bearer | {"X-Account-Id": "other"})).status_code == 403
            assert (await http.post(endpoint, json=body, headers={"Authorization": "Bearer invalid"})).status_code == 401
            # ADMIN_API_KEY sent as Bearer is accepted as admin, not parsed as an agent token.
            admin_bearer = {"Authorization": "Bearer test-admin", "X-Account-Id": "jury"}
            admin_run = await http.post(endpoint, json=body, headers=admin_bearer)
            assert admin_run.status_code == 200 and admin_run.json()["ok"]

    asyncio.run(check())


def official_tools(openapi, prefix, old_names=False):
    upstream = []
    remote_names = {}
    for schema in OFFICIAL_YOOKASSA_MCP_TOOLS:
        name = schema["name"]
        if old_names and name in {"get_payments", "get_refunds"}:
            name += "_list"
        local = prefix + name
        upstream.append(replace(
            openapi[0], name=local, method="MCP", source="upstream_mcp",
            input_schema=schema["inputSchema"],
        ))
        remote_names[local] = name

    return tuple(upstream), remote_names


@pytest.mark.parametrize("old_names", [False, True])
@pytest.mark.parametrize("prefix", ["", "yk_"])
def test_official_pack_aliases_and_coverage(old_names, prefix):
    openapi = compile_openapi(yaml.safe_load(SPEC.read_text())).tools
    assert len(openapi) == 36
    upstream, remote_names = official_tools(openapi, prefix, old_names)

    async def check():
        async with httpx.AsyncClient() as http:
            registry = ToolRegistry("http://unused.invalid", http)
            registry.replace(openapi)
            registry.replace_upstream(upstream, remote_names, None)
            packs = {pack["id"]: pack for pack in list_packs(registry)}
            assert packs["shop_starter"]["target"] == "mock_api"
            for pack_id in ("yookassa_pro", "yookassa_sandbox_mcp", "yookassa_hackathon_pro"):
                assert packs[pack_id]["compatible"], packs[pack_id]["missing_tools"]
                assert install_pack(pack_id, registry)["count"] == packs[pack_id]["total_count"]

            covered = {
                (tool["method"], tool["path"]): tool["official_mcp_tool"]
                for tool in registry.catalog_summary() if tool.get("covered_by_official_mcp")
            }
            assert covered.keys() == OFFICIAL_OPERATIONS.keys()
            for operation, name in OFFICIAL_OPERATIONS.items():
                if old_names and name in {"get_payments", "get_refunds"}:
                    name += "_list"
                assert covered[operation] == registry.upstream_tool_name(prefix + name)
                assert registry.get(covered[operation]).upstream_name == name

    asyncio.run(check())


@pytest.mark.parametrize("with_upstream", [False, True])
def test_demo_previews_use_real_engine_and_require_admin_outside_demo(monkeypatch, tmp_path, with_upstream):
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.setenv("APPROVAL_ENABLED", "true")
    monkeypatch.setenv("APPROVAL_AMOUNT_THRESHOLD", "100000")
    config = replace(
        GatewayConfig.from_env(), openapi_source=str(SPEC), rest_base_url="http://127.0.0.1:1",
        poll_interval_secs=0, custom_actions_dir=str(tmp_path), data_dir="", upstream_mcp_url="",
    )
    if with_upstream:
        openapi = compile_openapi(yaml.safe_load(SPEC.read_text())).tools

        async def sync_tools(self):
            return official_tools(openapi, prefix="yk_")

        monkeypatch.setattr(UpstreamMCPBridge, "sync_tools", sync_tools)
        config = replace(config, upstream_mcp_url="http://unused.invalid/hackathon")

    async def unexpected_tool_call(*args, **kwargs):
        pytest.fail("The demo must never make a tool call")

    monkeypatch.setattr(ToolRegistry, "call", unexpected_tool_call)
    headers = {"X-Account-Id": "jury"}
    expected_amounts = {
        "catalog_search": 0, "refund_hitl_preview": 250000,
        "payment_54fz_autopay": 199000, "hybrid_batch_audit": 0,
    }

    async def check():
        async with serve(create_gateway(config=config)) as url, httpx.AsyncClient(headers=headers) as http:
            for scenario, amount in expected_amounts.items():
                response = await http.post(url + "/api/demo/run", json={"scenario": scenario})
                result = response.raise_for_status().json()
                assert result["ok"], result["raw"]
                assert result["scenario"] == scenario
                assert result["summary"]["amount_minor"] == amount
                assert result["summary"]["round_saved_tokens"] > 0
                assert result["summary"]["steps_count"] == len(result["steps"])
                if scenario == "catalog_search":
                    assert result["mode"] == "search"
                    assert result["raw"]["source_counts"]["openapi"] > 0
                    assert (result["raw"]["source_counts"]["official_mcp"] > 0) == with_upstream
                    assert result["raw"]["payload_bytes"] > 0
                    assert result["raw"]["tokens_saved_round"] == result["summary"]["round_saved_tokens"]
                    continue
                assert result["mode"] == "dry_run"
                assert result["raw"]["summary"]["read_calls_executed"] == 0
                assert result["raw"]["plan"]["return"]
                assert result["steps"][-1]["status"] == "planned_mutation"
                if amount:
                    assert result["summary"]["requires_approval"]
                    assert result["summary"]["risk_flags"]
                    mutation = result["raw"]["planned_mutations"][0]
                    if with_upstream:
                        assert mutation["tool"].startswith("yk_create_")
                        arguments = mutation["arguments"]
                    else:
                        assert mutation["tool"].startswith("post_")
                        arguments = mutation["arguments"]["body"]
                    assert arguments["receipt"]["items"][0]["amount"] == arguments["amount"]
                    if scenario == "payment_54fz_autopay":
                        assert arguments["save_payment_method"]
                else:
                    assert result["steps"][0]["status"] == "skipped_offline_read"
                    assert result["steps"][0]["tool"] == ("yk_get_payments" if with_upstream else "get_payments")
                    assert result["raw"]["plan"]["steps"][1]["arguments"]["payment_id"]["$ref"] == "payments.items.0.id"
            bad = await http.post(url + "/api/demo/run", json={"scenario": "unknown"})
            assert bad.status_code == 400
            assert set(bad.json()["available_scenarios"]) == set(expected_amounts)
            dashboard = (await http.get(url + "/api/dashboard")).raise_for_status().json()
            assert dashboard["policy"] == {"enabled": True, "amount_threshold": 100000}
            assert dashboard["metrics"]["totals"]["search_filter_calls"] == 1
            assert dashboard["metrics"]["totals"]["execute_calls"] == 3
            assert dashboard["metrics"]["totals"]["total_rest_calls"] == 0
            assert dashboard["metrics"]["events"][-1]["account_id"] == "jury"

        production = replace(config, demo_mode=False, admin_api_key="test-admin", rate_limit_rpm=2)
        async with serve(create_gateway(config=production)) as url, httpx.AsyncClient() as http:
            endpoint = url + "/api/demo/run"
            request = {"scenario": "catalog_search"}
            assert (await http.post(endpoint, json=request)).status_code == 401
            assert (await http.post(endpoint, json=request, headers={"X-Admin-Key": "test-admin"})).json()["ok"]
            assert (await http.post(endpoint, json=request)).status_code == 429

    asyncio.run(check())


def test_assets_are_constrained_to_public_ui_files(monkeypatch, tmp_path):
    ui = tmp_path / "ui"
    ui.mkdir()
    (ui / "styles.css").write_text("body {}")
    (ui / "logo.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    (ui / "secret.py").touch()
    (ui / ".hidden.css").touch()
    (ui / "directory.css").mkdir()
    media = ui / "media"
    media.mkdir()
    media_types = {"gif": "image/gif", "webp": "image/webp", "webm": "video/webm", "mp4": "video/mp4"}
    for extension in media_types:
        (media / f"clip.{extension}").write_bytes(b"test media")
    (media / "linked.gif").symlink_to(media / "clip.gif")
    (ui / "linked-media").symlink_to(media, target_is_directory=True)
    (tmp_path / "outside.css").touch()
    (ui / "external.css").symlink_to(tmp_path / "outside.css")
    (ui / "hidden.css").symlink_to(ui / ".hidden.css")
    monkeypatch.setattr("gateway.main.UI_PATH", ui / "index.html")
    config = GatewayConfig(
        openapi_source=str(SPEC), rest_base_url="http://127.0.0.1:1",
        poll_interval_secs=0, custom_actions_dir=str(tmp_path / "actions"),
    )

    async def check():
        async with serve(create_gateway(config=config)) as url, httpx.AsyncClient() as http:
            css = (await http.get(url + "/assets/styles.css")).raise_for_status()
            assert css.text == "body {}"
            assert css.headers["content-type"] == "text/css; charset=utf-8"
            assert css.headers["cache-control"] == "public, max-age=60"
            assert css.headers["x-content-type-options"] == "nosniff"
            svg = (await http.get(url + "/assets/logo.svg")).raise_for_status()
            assert svg.headers["content-type"].split(";", 1)[0] == "image/svg+xml"
            assert svg.headers["content-security-policy"] == "default-src 'none'; style-src 'unsafe-inline'; sandbox"
            for extension, media_type in media_types.items():
                response = (await http.get(url + f"/assets/media/clip.{extension}")).raise_for_status()
                assert response.content == b"test media"
                assert response.headers["content-type"] == media_type
                assert response.headers["x-content-type-options"] == "nosniff"
            for path in (
                "media/%2e%2e/styles.css", "media/linked.gif", "linked-media/clip.gif",
                "../main.py", "..%2fconfig.py", "secret.py", ".hidden.css",
                "directory.css", "external.css", "hidden.css",
            ):
                assert (await http.get(url + f"/assets/{path}")).status_code == 404

    asyncio.run(check())
