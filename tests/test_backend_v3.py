import asyncio
from dataclasses import replace

import httpx
import pytest

from gateway.config import GatewayConfig
from gateway.main import create_gateway
from gateway.policy import format_rub
from gateway.registry import ToolRegistry
from tests.test_demo import SPEC
from tests.test_gateway import serve


def test_execute_role_simulation_is_offline_and_cannot_authorize_execution(monkeypatch, tmp_path):
    config = GatewayConfig(
        openapi_source=str(SPEC), rest_base_url="http://127.0.0.1:1",
        poll_interval_secs=0, custom_actions_dir=str(tmp_path), demo_mode=True,
        admin_api_key="test-admin", agent_tokens="test-analyst=analyst",
        require_approval=True, approval_amount_threshold=100000,
    )
    plan = {
        "steps": [
            {"id": "read", "tool": "get_payments", "arguments": {}},
            {"id": "refund", "tool": "post_refunds", "arguments": {"body": {
                "payment_id": "00000000-0000-4000-8000-000000000000",
                "amount": {"value": "2500.00", "currency": "RUB"},
            }}},
        ],
        "return": ["read", "refund"],
    }
    bearer = {"Authorization": "Bearer test-analyst", "X-Agent-Role": "admin"}

    async def unexpected_tool_call(*args, **kwargs):
        pytest.fail("Role simulation must not call a tool")

    monkeypatch.setattr(ToolRegistry, "call", unexpected_tool_call)

    async def check():
        async with serve(create_gateway(config=config)) as url, httpx.AsyncClient(base_url=url) as http:
            for role, limit, message in (
                ("analyst", 0, "Метод POST"),
                ("support", 50000, "сумма 2 500 ₽ превышает лимит роли (500 ₽)"),
            ):
                response = await http.post("/api/execute", headers=bearer, json={
                    "plan": plan, "dry_run": True, "simulate_role": role,
                })
                assert response.status_code == 403
                payload = response.json()
                assert payload["ok"] is False and payload["blocked_by_rbac"] is True
                assert payload["effective_role"] == payload["simulated_role"] == role
                assert payload["rbac_decision"] == {
                    "allowed": False, "reason": payload["error"], "role_limit_minor": limit,
                }
                assert message in payload["error"]

            headers = {"X-Agent-Role": "admin"}
            response = await http.post("/api/execute", headers=headers, json={**plan, "dry_run": True})
            preview = response.raise_for_status().json()
            assert preview["effective_role"] == preview["simulated_role"] == "admin"
            assert preview["rbac_decision"] == {"allowed": True, "role_limit_minor": None}
            assert preview["summary"]["would_require_approval"] is True
            assert preview["summary"]["read_calls_executed"] == 0
            assert preview["step_trace"][0]["action"] == "skipped_offline_read"
            assert preview["read_results"] == {}
            assert any("2 500 ₽ ≥ порога 1 000 ₽" in reason
                       for reason in preview["planned_mutations"][0]["risk_reasons"])

            for role in ("unknown", 42):
                response = await http.post("/api/execute", json={
                    "plan": plan, "dry_run": True, "simulate_role": role,
                })
                assert response.status_code == 400
            invalid_token = await http.post("/api/execute", headers={"Authorization": "Bearer invalid"}, json={
                "plan": plan, "dry_run": True, "simulate_role": "admin",
            })
            assert invalid_token.status_code == 422
            assert "Bearer" in invalid_token.json()["error"]

            custom = await http.post("/roles", headers={"X-Admin-Key": "test-admin"}, json={
                "name": "reviewer", "allowed_methods": ["GET", "POST"],
                "denied_tools": ["post_refunds"],
            })
            custom.raise_for_status()
            response = await http.post("/api/execute", headers={"X-Agent-Role": "reviewer"}, json={
                "plan": plan, "dry_run": True,
            })
            assert response.status_code == 403
            assert response.json()["simulated_role"] == "reviewer"
            assert "post_refunds" in response.json()["rbac_decision"]["reason"]

            admin = {"X-Admin-Key": "test-admin"}
            refund = plan["steps"][1]
            dynamic_refund = {
                **refund,
                "arguments": {"body": {
                    **refund["arguments"]["body"],
                    "amount": {"currency": "RUB", "value": {"$input": "value"}},
                }},
            }
            action = await http.post("/api/actions", headers=admin, json={
                "name": "refund_with_amount", "description": "Refund a supplied amount",
                "input_schema": {"type": "object", "properties": {"value": {"type": "string"}}},
                "plan": {"steps": [dynamic_refund], "return": ["refund"], "on_error": "continue"},
            })
            action.raise_for_status()
            response = await http.post("/api/execute", json={
                "plan": {
                    "steps": [{"id": "a", "tool": "refund_with_amount", "arguments": {"value": "2500.00"}}],
                    "return": ["a"], "on_error": "continue",
                },
                "dry_run": True,
                "simulate_role": "support",
            })
            assert response.status_code == 403
            assert "превышает лимит" in response.json()["rbac_decision"]["reason"]

            for auth_headers in (headers, bearer):
                response = await http.post("/api/execute", headers=auth_headers, json={
                    **plan, "dry_run": False, "simulate_role": "unknown",
                })
                assert response.status_code == 422
                assert "'analyst'" in response.json()["error"]
                assert "simulated_role" not in response.json()

            live = await http.post("/api/execute", headers={"X-Admin-Key": "test-admin", "X-Agent-Role": "analyst"},
                                   json={"plan": plan, "dry_run": False, "simulate_role": "analyst"})
            approval = live.raise_for_status().json()
            assert approval["status"] == "approval_required"
            assert any("2 500 ₽ ≥ порога 1 000 ₽" in step["reason"] for step in approval["risky_steps"])

    asyncio.run(check())


@pytest.mark.parametrize(("amount", "formatted"), [(250000, "2 500 ₽"), (99950, "999,50 ₽"), (5, "0,05 ₽")])
def test_format_rub(amount, formatted):
    assert format_rub(amount) == formatted


def test_rest_auth_status_uses_only_a_boolean(tmp_path):
    user, password = "test-shop-user", "test-placeholder-password"
    config = GatewayConfig(
        openapi_source=str(SPEC), rest_base_url="http://127.0.0.1:1",
        poll_interval_secs=0, custom_actions_dir=str(tmp_path), auth_basic_user=user,
    )

    async def check():
        for configured in (False, True):
            cfg = replace(config, auth_basic_password=password if configured else "")
            app = create_gateway(config=cfg)
            async with serve(app) as url, httpx.AsyncClient(base_url=url) as http:
                for route in ("/health", "/api/dashboard"):
                    response = (await http.get(route)).raise_for_status()
                    payload = response.json()
                    assert payload["rest_auth_configured"] is configured
                    if route == "/api/dashboard":
                        assert payload["health"]["rest_auth_configured"] is configured
                    assert password not in response.text and user not in response.text

    asyncio.run(check())


def test_execute_preserves_local_role_restrictions_on_live_requests(monkeypatch, tmp_path):
    config = GatewayConfig(
        openapi_source=str(SPEC), rest_base_url="http://127.0.0.1:1",
        poll_interval_secs=0, custom_actions_dir=str(tmp_path), strict_agent_auth=False,
        demo_mode=False, admin_api_key="",
    )

    async def unexpected_tool_call(*args, **kwargs):
        pytest.fail("A restricted role must not call a tool")

    monkeypatch.setattr(ToolRegistry, "call", unexpected_tool_call)

    async def check():
        async with serve(create_gateway(config=config)) as url, httpx.AsyncClient(base_url=url) as http:
            response = await http.post("/api/execute", headers={"X-Agent-Role": "analyst"}, json={
                "steps": [{"id": "refund", "tool": "post_refunds", "arguments": {"body": {}}}],
                "return": ["refund"],
                "dry_run": False,
                "simulate_role": "admin",
            })
            assert response.status_code == 422
            assert "'analyst'" in response.json()["error"]
            assert "simulated_role" not in response.json()

    asyncio.run(check())
