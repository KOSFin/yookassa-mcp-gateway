import asyncio
from pathlib import Path

import httpx
from fastmcp import Client

from gateway.compiler import compile_openapi, load_openapi
from gateway.main import create_gateway
from gateway.metrics import GatewayMetrics, estimate_tokens
from gateway.registry import ToolRegistry
from mock_api.main import create_demo_api
from tests.test_gateway import call, serve

YOO_SPEC = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"


def test_estimate_tokens_and_yookassa_savings():
    b_small, t_small = estimate_tokens({"a": 1})
    b_big, t_big = estimate_tokens({"a": "x" * 200, "items": [1, 2, 3, 4, 5]})
    assert b_small > 0 and t_small > 0
    assert b_big > b_small and t_big > t_small
    assert estimate_tokens({"a": 1}) == (b_small, t_small)

    async def check():
        async with httpx.AsyncClient() as http:
            yoo_reg = ToolRegistry("https://api.yookassa.ru/v3", http)
            yoo_reg.replace(compile_openapi(await load_openapi(str(YOO_SPEC), http)).tools)
            metrics = GatewayMetrics()
            stub_gateway_schema = [
                {"name": "search", "description": "Search", "inputSchema": {"type": "object"}},
                {"name": "execute", "description": "Execute", "inputSchema": {"type": "object"}},
                {"name": "save_action", "description": "Save", "inputSchema": {"type": "object"}},
            ]
            comp = metrics.catalog_comparison(yoo_reg, stub_gateway_schema)
            assert comp["catalog_tools_count"] == 36
            assert comp["naive_tokens"] > 10_000
            assert comp["per_round_saved_pct"] > 90.0

    asyncio.run(check())


def test_live_metrics_and_mapping_endpoints():
    async def check():
        demo = create_demo_api()
        async with (
            serve(demo) as api_url,
            serve(create_gateway(api_url + "/openapi.json", api_url, poll_interval_secs=0, custom_actions_dir="")) as gw_url,
        ):
            async with Client(gw_url + "/mcp") as client, httpx.AsyncClient() as http:
                await call(client, "search", {"query": "payment|receipt"})
                await call(
                    client,
                    "execute",
                    {
                        "plan": {
                            "steps": [
                                {"id": "p", "tool": "get_payment", "arguments": {"payment_id": "demo-1"}},
                                {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}},
                            ],
                            "return": ["r"],
                        }
                    },
                )
                await call(
                    client,
                    "save_action",
                    {
                        "name": "quick_receipt",
                        "description": "Payment and receipt",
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

                m = (await http.get(gw_url + "/metrics")).raise_for_status().json()
                assert m["totals"]["search_filter_calls"] == 1
                assert m["totals"]["execute_calls"] == 1
                assert m["totals"]["save_action_calls"] == 1
                assert m["totals"]["total_rest_calls"] == 2
                assert m["totals"]["llm_roundtrips_saved"] == 1
                assert m["totals"]["naive_session_tokens"] == 2 * m["comparison"]["naive_tokens"]
                expected_gw = (
                    (m["totals"]["search_filter_calls"] + m["totals"]["search_code_calls"] + m["totals"]["execute_calls"])
                    * m["comparison"]["gateway_tokens"]
                    + m["totals"]["actual_search_tokens_spent"]
                )
                assert m["totals"]["gateway_session_tokens"] == expected_gw
                assert m["totals"]["net_tokens_saved"] == max(0, m["totals"]["naive_session_tokens"] - expected_gw)
                assert len(m["events"]) == 3

                mapping = (await http.get(gw_url + "/mapping")).raise_for_status().json()
                assert mapping["count"] == 8
                custom_items = [item for item in mapping["items"] if item["source"] == "custom"]
                assert [item["name"] for item in custom_items] == ["quick_receipt"]
                assert "plan" in custom_items[0]

                # Trigger new route on mock API and reload -> check is_new flag
                (await http.post(api_url + "/_demo/enable-extra-routes")).raise_for_status()
                (await http.post(gw_url + "/reload")).raise_for_status()
                mapping2 = (await http.get(gw_url + "/mapping")).raise_for_status().json()
                new_names = sorted(item["name"] for item in mapping2["items"] if item["is_new"])
                assert new_names == ["get_payment_summary", "list_currencies"]

    asyncio.run(check())
