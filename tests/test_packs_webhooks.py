import asyncio
from pathlib import Path

import httpx
from fastmcp import Client

from gateway.config import GatewayConfig
from gateway.main import create_gateway
from mock_api.main import create_demo_api
from tests.test_gateway import call, serve

YOO_SPEC = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"


def test_packs_compatibility_and_one_click_install():
    async def check():
        demo = create_demo_api()
        async with (
            serve(demo) as api_url,
            serve(create_gateway(api_url + "/openapi.json", api_url, poll_interval_secs=0, custom_actions_dir="")) as gw_url,
        ):
            async with Client(gw_url + "/mcp") as client, httpx.AsyncClient() as http:
                packs = (await http.get(gw_url + "/packs")).raise_for_status().json()["packs"]
                by_id = {p["id"]: p for p in packs}
                assert by_id["shop_starter"]["compatible"] is True
                assert by_id["yookassa_pro"]["compatible"] is False

                inst = (await http.post(gw_url + "/packs/shop_starter/install")).raise_for_status().json()
                assert inst["count"] == 4

                # Incompatible pack returns 422
                bad = await http.post(gw_url + "/packs/yookassa_pro/install")
                assert bad.status_code == 422

                # Execute all 4 installed actions
                res1 = await call(
                    client,
                    "execute",
                    {"plan": {"steps": [{"id": "a", "tool": "payment_with_receipt", "arguments": {"payment_id": "demo-1"}}], "return": ["a"]}},
                )
                assert res1["a"]["r"]["id"] == "receipt-1"

                res2 = await call(
                    client,
                    "execute",
                    {"plan": {"steps": [{"id": "a", "tool": "all_succeeded_receipts", "arguments": {}}], "return": ["a"]}},
                )
                assert [r["id"] for r in res2["a"]["receipts"]] == ["receipt-1", "receipt-2"]

                res3 = await call(
                    client,
                    "execute",
                    {"plan": {"steps": [{"id": "a", "tool": "capture_if_pending", "arguments": {"payment_id": "demo-3"}}], "return": ["a"]}},
                )
                assert res3["a"]["captured"]["status"] == "succeeded"

                res4 = await call(
                    client,
                    "execute",
                    {"plan": {"steps": [{"id": "a", "tool": "refund_with_receipt_reason", "arguments": {"payment_id": "demo-2"}}], "return": ["a"]}},
                )
                assert "receipt-2" in res4["a"]["refund"]["reason"]

        # Verify yookassa_pro is compatible on specs/yookassa.yaml
        async with serve(demo) as api_url:
            async with serve(create_gateway(str(YOO_SPEC), api_url, poll_interval_secs=0, custom_actions_dir="")) as yoo_gw:
                async with httpx.AsyncClient() as http:
                    packs = (await http.get(yoo_gw + "/packs")).raise_for_status().json()["packs"]
                    by_id = {p["id"]: p for p in packs}
                    assert by_id["yookassa_pro"]["compatible"] is True

    asyncio.run(check())


def test_yookassa_webhooks_trigger_actions_hitl_and_dry_run(tmp_path):
    actions_dir = str(tmp_path / "actions")

    async def check():
        demo = create_demo_api()
        async with serve(demo) as api_url:
            cfg = GatewayConfig(
                openapi_source=api_url + "/openapi.json",
                rest_base_url=api_url,
                poll_interval_secs=0,
                custom_actions_dir=actions_dir,
                require_approval=True,
                approval_amount_threshold=10000,
            )
            async with serve(create_gateway(config=cfg)) as gw_url:
                async with httpx.AsyncClient() as http:
                    (await http.post(gw_url + "/packs/shop_starter/install")).raise_for_status()

                    # Rule 1: auto-capture pending payment on payment.waiting_for_capture
                    rule1 = (
                        await http.post(
                            gw_url + "/webhooks/rules",
                            json={
                                "event": "payment.waiting_for_capture",
                                "action_name": "capture_if_pending",
                                "argument_mapping": {"payment_id": "object.id"},
                                "dry_run": False,
                            },
                        )
                    ).raise_for_status().json()["rule"]

                    # Rule 2: dry_run audit when payment.succeeded arrives
                    rule2 = (
                        await http.post(
                            gw_url + "/webhooks/rules",
                            json={
                                "event": "payment.succeeded",
                                "action_name": "refund_with_receipt_reason",
                                "argument_mapping": {"payment_id": "object.id"},
                                "dry_run": True,
                            },
                        )
                    ).raise_for_status().json()["rule"]

                    # Rule 3: live refund on refund_requested -> stopped by HITL!
                    (
                        await http.post(
                            gw_url + "/webhooks/rules",
                            json={
                                "event": "custom.refund_requested",
                                "action_name": "refund_with_receipt_reason",
                                "argument_mapping": {"payment_id": "object.id"},
                                "dry_run": False,
                            },
                        )
                    ).raise_for_status()

                    # Fire payment.waiting_for_capture on demo-3 -> captures demo-3!
                    wh1 = (
                        await http.post(
                            gw_url + "/webhooks/yookassa",
                            json={
                                "type": "notification",
                                "event": "payment.waiting_for_capture",
                                "object": {"id": "demo-3", "status": "waiting_for_capture"},
                            },
                        )
                    ).raise_for_status().json()
                    assert wh1["matched_rules"] == 1
                    assert wh1["executions"][0]["status"] == "ok"
                    assert (await http.get(api_url + "/payments/demo-3")).json()["status"] == "succeeded"

                    # Fire payment.succeeded (dry_run=True) on demo-1 -> no refund created!
                    wh2 = (
                        await http.post(
                            gw_url + "/webhooks/yookassa",
                            json={
                                "type": "notification",
                                "event": "payment.succeeded",
                                "object": {"id": "demo-1", "status": "succeeded"},
                            },
                        )
                    ).raise_for_status().json()
                    assert wh2["executions"][0]["status"] == "dry_run"
                    assert wh2["executions"][0]["result"]["dry_run"] is True
                    assert (await http.get(api_url + "/payments/demo-1")).json()["status"] == "succeeded"

                    # Fire custom.refund_requested -> hits HITL approval queue!
                    wh3 = (
                        await http.post(
                            gw_url + "/webhooks/yookassa",
                            json={
                                "type": "notification",
                                "event": "custom.refund_requested",
                                "object": {"id": "demo-2"},
                            },
                        )
                    ).raise_for_status().json()
                    assert wh3["executions"][0]["status"] == "approval_required"
                    assert (await http.get(gw_url + "/approvals")).json()["pending_count"] == 1

                    # Delete rule2 and check /webhooks/log
                    (await http.delete(f"{gw_url}/webhooks/rules/{rule2['id']}")).raise_for_status()
                    assert len((await http.get(gw_url + "/webhooks/log")).json()["deliveries"]) == 3

            # Restart gateway with same custom_actions_dir -> rule1 persists on disk!
            async with serve(create_gateway(config=cfg)) as gw_url2:
                async with httpx.AsyncClient() as http:
                    rules = (await http.get(gw_url2 + "/webhooks/rules")).raise_for_status().json()["rules"]
                    assert any(r["id"] == rule1["id"] for r in rules)

    asyncio.run(check())


def test_webhook_simulator_forces_dry_run_and_requires_admin(tmp_path):
    """POST /webhooks/simulate never mutates, never bypasses the CIDR gate, and needs admin access."""

    async def check():
        demo = create_demo_api()
        async with serve(demo) as api_url:
            cfg = GatewayConfig(
                openapi_source=api_url + "/openapi.json",
                rest_base_url=api_url,
                poll_interval_secs=0,
                custom_actions_dir=str(tmp_path / "actions"),
                demo_mode=True,
                admin_api_key="adm-sim-key",
                webhook_allowed_cidrs="yookassa",
                require_approval=True,
                approval_amount_threshold=10000,
            )
            async with serve(create_gateway(config=cfg)) as gw_url, httpx.AsyncClient() as http:
                admin = {"X-Admin-Key": "adm-sim-key"}
                (await http.post(gw_url + "/packs/shop_starter/install", headers=admin)).raise_for_status()
                for event, action in (
                    ("payment.waiting_for_capture", "capture_if_pending"),
                    ("custom.refund_requested", "refund_with_receipt_reason"),
                ):
                    (await http.post(
                        gw_url + "/webhooks/rules", headers=admin,
                        json={"event": event, "action_name": action,
                              "argument_mapping": {"payment_id": "object.id"}, "dry_run": False},
                    )).raise_for_status()

                capture = {"type": "notification", "event": "payment.waiting_for_capture", "object": {"id": "demo-3"}}
                status_before = (await http.get(api_url + "/payments/demo-3")).json()["status"]
                assert status_before != "succeeded"
                # The real endpoint stays CIDR-gated (localhost is not a YooKassa address).
                assert (await http.post(gw_url + "/webhooks/yookassa", json=capture, headers=admin)).status_code == 403
                # The simulator requires admin access.
                assert (await http.post(gw_url + "/webhooks/simulate", json=capture)).status_code == 401

                sim = (await http.post(gw_url + "/webhooks/simulate", json=capture, headers=admin)).raise_for_status().json()
                assert sim["simulated"] is True and sim["dry_run"] is True
                assert sim["matched_rules"] == 1
                execution = sim["executions"][0]
                assert execution["status"] == "dry_run"
                assert execution["dry_run"] is True and execution["simulated"] is True
                assert execution["result"]["dry_run"] is True
                # Live rule (dry_run=false) was forced into a rehearsal: no capture happened.
                assert (await http.get(api_url + "/payments/demo-3")).json()["status"] == status_before

                refund = {"type": "notification", "event": "custom.refund_requested", "object": {"id": "demo-2"}}
                sim2 = (await http.post(gw_url + "/webhooks/simulate", json=refund, headers=admin)).raise_for_status().json()
                assert sim2["executions"][0]["status"] == "dry_run"
                # No HITL approval is queued by a simulation.
                assert (await http.get(gw_url + "/approvals", headers=admin)).json()["pending_count"] == 0

                assert (await http.post(
                    gw_url + "/webhooks/simulate", json={"event": "x"}, headers=admin,
                )).status_code == 422
                log = (await http.get(gw_url + "/webhooks/log", headers=admin)).json()["deliveries"]
                assert len(log) == 2 and all(item["simulated"] and item["dry_run"] for item in log)

    asyncio.run(check())
