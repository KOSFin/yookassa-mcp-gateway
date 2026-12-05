"""Comprehensive v2 edge-case regression suite (compact_schema, overlays, multi-account webhooks, sandbox, HITL, reset)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import yaml

from gateway.actions import DEFAULT_ACCOUNT_ID
from gateway.codemode import MAX_RESULT_BYTES, compact_schema, filter_catalog
from gateway.compiler import compile_openapi
from gateway.config import GatewayConfig
from gateway.main import create_gateway
from gateway.registry import ToolRegistry
from mock_api.main import create_demo_api
from tests.test_gateway import serve

YOO_SPEC = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"


def test_compact_schema_post_payments_has_no_dangling_refs_and_fits_limit():
    async def check():
        doc = yaml.safe_load(YOO_SPEC.read_text(encoding="utf-8"))
        async with httpx.AsyncClient() as http:
            reg = ToolRegistry("https://api.yookassa.ru/v3", http)
            reg.replace(compile_openapi(doc).tools)

            post_pay = reg.get("post_payments")
            comp = compact_schema(post_pay.input_schema)
            encoded = json.dumps(comp, ensure_ascii=False)
            assert '"$ref"' not in encoded
            assert "receipt" in comp["properties"]["body"]["properties"]
            assert "customer" in comp["properties"]["body"]["properties"]["receipt"]["properties"]
            assert "items" in comp["properties"]["body"]["properties"]["receipt"]["properties"]

            filtered = filter_catalog(reg, names=["post_payments"], include_schemas=True, compact=True)
            assert len(filtered) == 1
            assert len(json.dumps(filtered, ensure_ascii=False).encode("utf-8")) < MAX_RESULT_BYTES

    asyncio.run(check())


def test_overlay_presets_dashboard_and_validation(tmp_path):
    async def check():
        adm = {"X-Admin-Key": "qa-admin-secret"}
        cfg = GatewayConfig(
            openapi_source=str(YOO_SPEC),
            rest_base_url="https://api.yookassa.ru/v3",
            poll_interval_secs=0,
            data_dir=str(tmp_path),
            custom_actions_dir=str(tmp_path / "custom_actions"),
            admin_api_key="qa-admin-secret",
            demo_mode=True,
        )
        async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient(base_url=gw_url, timeout=15.0) as c:
            presets = [
                {"method": "GET", "path": "/invoices", "operation_id": "get_invoices", "summary": "Список счетов"},
                {"method": "POST", "path": "/invoices/{invoice_id}/cancel", "operation_id": "post_invoices_cancel", "summary": "Отменить счёт"},
                {"method": "GET", "path": "/webhooks/{webhook_id}", "operation_id": "get_webhooks_webhook_id", "summary": "Детали вебхука"},
            ]
            for p in presets:
                r = await c.post("/openapi/custom", headers=adm, json=p)
                assert r.status_code == 201, f"Preset failed: {p} -> {r.text}"

            # Colliding built-in route and invalid paths must be rejected with 422
            assert (await c.post("/openapi/custom", headers=adm, json={
                "method": "GET", "path": "/me", "operation_id": "get_me_collision", "summary": "dup",
            })).status_code == 422
            assert (await c.post("/openapi/custom", headers=adm, json={
                "method": "GET", "path": "//evil", "operation_id": "bad_path_1", "summary": "bad",
            })).status_code == 422
            assert (await c.post("/openapi/custom", headers=adm, json={
                "method": "GET", "path": "/foo?bar=1", "operation_id": "bad_path_2", "summary": "bad",
            })).status_code == 422

            # Dashboard returns overlay_ops immediately and search discovers all 3
            dash = (await c.get("/api/dashboard", headers=adm)).json()
            ov_ids = {op["operation_id"] for op in dash["overlay_ops"]}
            assert {"get_invoices", "post_invoices_cancel", "get_webhooks_webhook_id"} <= ov_ids

            search_r = await c.post("/api/search", headers=adm, json={"names": ["post_invoices_cancel"], "include_schemas": True})
            assert search_r.status_code == 200
            item = search_r.json()["result"][0]
            assert item["required_args"] == ["invoice_id"]

            # Delete overlays and confirm dashboard reflects removal
            for p in presets:
                assert (await c.delete(f"/openapi/custom/{p['operation_id']}", headers=adm)).status_code == 200
            dash2 = (await c.get("/api/dashboard", headers=adm)).json()
            assert dash2["overlay_ops"] == []

    asyncio.run(check())


def test_multi_account_dashboard_webhooks_and_reset(tmp_path):
    async def check():
        adm = {"X-Admin-Key": "qa-admin-secret"}
        cfg = GatewayConfig(
            openapi_source=str(YOO_SPEC),
            rest_base_url="https://api.yookassa.ru/v3",
            poll_interval_secs=0,
            data_dir=str(tmp_path),
            custom_actions_dir=str(tmp_path / "custom_actions"),
            admin_api_key="qa-admin-secret",
            demo_mode=True,
        )
        async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient(base_url=gw_url, timeout=15.0) as c:
            # Create second account
            assert (await c.post("/accounts/login", json={"nickname": "shop_2", "label": "Second Shop"})).status_code == 201

            # Public /admin/accounts hides other accounts; admin /admin/accounts lists all accounts
            pub_accs = (await c.get("/admin/accounts")).json()["accounts"]
            assert pub_accs == []
            adm_accs = (await c.get("/admin/accounts", headers=adm)).json()["accounts"]
            assert {a["id"] for a in adm_accs} == {DEFAULT_ACCOUNT_ID, "shop_2"}

            # Install yookassa_pro ONLY on shop_2
            assert (await c.post("/packs/yookassa_pro/install", headers=adm, json={"account_id": "shop_2"})).status_code == 200

            # Creating webhook rule for shop_2's custom action succeeds with account_id=shop_2
            wh_r = await c.post(
                "/webhooks/rules",
                headers={**adm, "X-Account-Id": "shop_2"},
                json={
                    "event": "payment.succeeded",
                    "action_name": "yoo_waiting_payments",
                    "argument_mapping": {},
                    "dry_run": True,
                    "account_id": "shop_2",
                },
            )
            assert wh_r.status_code == 201, wh_r.text
            rule = wh_r.json()["rule"]
            assert rule["account_id"] == "shop_2"

            # shop_2 dashboard sees its rule; default account dashboard does NOT see shop_2's rule
            dash_s2 = (await c.get("/api/dashboard?account_id=shop_2", headers=adm)).json()
            assert len(dash_s2["webhooks_rules"]) == 1
            assert dash_s2["webhooks_rules"][0]["id"] == rule["id"]

            dash_def = (await c.get(f"/api/dashboard?account_id={DEFAULT_ACCOUNT_ID}", headers=adm)).json()
            assert dash_def["webhooks_rules"] == []

            # Simulate webhook scoped to shop_2 executes rule in dry_run and records delivery on shop_2
            sim = await c.post(
                "/webhooks/simulate",
                headers={**adm, "X-Account-Id": "shop_2"},
                json={
                    "type": "notification",
                    "event": "payment.succeeded",
                    "object": {"id": "pay-123", "status": "succeeded"},
                },
            )
            assert sim.status_code == 200, sim.text
            assert sim.json()["matched_rules"] == 1
            assert sim.json()["executions"][0]["account_id"] == "shop_2"
            assert sim.json()["executions"][0]["dry_run"] is True

            dash_s2_after = (await c.get("/api/dashboard?account_id=shop_2", headers=adm)).json()
            assert len(dash_s2_after["webhooks_events"]) == 1

            # Full reset restores baseline
            rst = await c.post("/admin/reset", headers=adm)
            assert rst.status_code == 200
            adm_accs_after = (await c.get("/admin/accounts", headers=adm)).json()["accounts"]
            assert [a["id"] for a in adm_accs_after] == [DEFAULT_ACCOUNT_ID]
            dash_reset = (await c.get("/api/dashboard", headers=adm)).json()
            assert dash_reset["webhooks_rules"] == []
            assert dash_reset["overlay_ops"] == []
            assert dash_reset["health"]["openapi_tools"] == 36

    asyncio.run(check())


def test_sandbox_demo_scenarios_hitl_double_approve_and_dedup(tmp_path):
    async def check():
        adm = {"X-Admin-Key": "qa-admin-secret"}
        demo_app = create_demo_api()
        async with serve(demo_app) as mock_url:
            cfg = GatewayConfig(
                openapi_source=f"{mock_url}/openapi.json",
                rest_base_url=mock_url,
                poll_interval_secs=0,
                data_dir=str(tmp_path),
                custom_actions_dir=str(tmp_path / "custom_actions"),
                admin_api_key="qa-admin-secret",
                demo_mode=True,
                require_approval=True,
                approval_amount_threshold=1000,
                dedup_window_secs=30.0,
            )
            async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient(base_url=gw_url, timeout=15.0) as c:
                # Sandbox search filter + Monty code mode + syntax error handling
                assert (await c.post("/api/search", json={"query": "payment"})).status_code == 200
                code_ok = await c.post("/api/search", json={"code": '[t["name"] for t in tools if t["method"] == "GET"]'})
                assert code_ok.status_code == 200 and len(code_ok.json()["result"]) >= 1
                code_bad = await c.post("/api/search", json={"code": "def broken(:"})
                assert code_bad.status_code == 422

                # Trigger HITL on high-amount payment creation
                plan = {
                    "steps": [{
                        "id": "p",
                        "tool": "create_payment",
                        "arguments": {"body": {"amount": 5000, "description": "Edge HITL test"}},
                    }],
                    "return": ["p"],
                }
                r1 = await c.post("/api/execute", headers=adm, json={"plan": plan})
                assert r1.status_code == 200
                apr1 = r1.json()["approval_id"]

                # Approve once -> 200 executed; approve second time -> 409 conflict
                ap1 = await c.post(f"/approvals/{apr1}/approve", headers=adm)
                assert ap1.status_code == 200
                assert ap1.json()["approval"]["status"] == "executed"
                ap1_dup = await c.post(f"/approvals/{apr1}/approve", headers=adm)
                assert ap1_dup.status_code == 409

                # Trigger second HITL, reject -> 200, then approve -> 409
                plan2 = {
                    "steps": [{
                        "id": "p2",
                        "tool": "create_payment",
                        "arguments": {"body": {"amount": 6000, "description": "Edge Reject test"}},
                    }],
                    "return": ["p2"],
                }
                r2 = await c.post("/api/execute", headers=adm, json={"plan": plan2})
                apr2 = r2.json()["approval_id"]
                assert (await c.post(f"/approvals/{apr2}/reject", headers=adm)).status_code == 200
                assert (await c.post(f"/approvals/{apr2}/approve", headers=adm)).status_code == 409

                # Duplicate guard blocks identical non-HITL mutation within dedup window
                low_plan = {
                    "steps": [{
                        "id": "low",
                        "tool": "create_payment",
                        "arguments": {"body": {"amount": 500, "description": "Dedup check"}},
                    }],
                    "return": ["low"],
                }
                first_low = await c.post("/api/execute", headers=adm, json={"plan": low_plan})
                assert first_low.status_code == 200
                second_low = await c.post("/api/execute", headers=adm, json={"plan": low_plan})
                assert second_low.status_code == 422
                assert "повторн" in second_low.text.lower() or "дубл" in second_low.text.lower()

    asyncio.run(check())


def test_all_four_public_and_admin_demo_scenarios_on_yookassa_spec(tmp_path):
    async def check():
        adm = {"X-Admin-Key": "qa-admin-secret"}
        cfg = GatewayConfig(
            openapi_source=str(YOO_SPEC),
            rest_base_url="https://api.yookassa.ru/v3",
            poll_interval_secs=0,
            data_dir=str(tmp_path),
            custom_actions_dir=str(tmp_path / "custom_actions"),
            admin_api_key="qa-admin-secret",
            demo_mode=True,
            require_approval=True,
            approval_amount_threshold=10000,
        )
        async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient(base_url=gw_url, timeout=15.0) as c:
            for scenario in ("catalog_search", "refund_hitl_preview", "payment_54fz_autopay", "hybrid_batch_audit"):
                r_pub = await c.post("/api/demo/run", json={"scenario": scenario})
                assert r_pub.status_code == 200, f"Public demo {scenario} failed: {r_pub.text}"
                assert r_pub.json()["ok"] is True
                r_adm = await c.post("/api/demo/run", headers=adm, json={"scenario": scenario})
                assert r_adm.status_code == 200, f"Admin demo {scenario} failed: {r_adm.text}"
                assert r_adm.json()["ok"] is True

    asyncio.run(check())
