"""Self-contained live demonstration of the programmable REST -> MCP gateway (no LLM key needed)."""

import asyncio
import json
import socket
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import uvicorn
from fastmcp import Client
from pydantic_monty import AsyncMonty

from gateway.codemode import search_catalog
from gateway.compiler import compile_openapi, load_openapi
from gateway.main import create_gateway
from gateway.registry import ToolRegistry
from mock_api.main import create_demo_api

YOO_SPEC = Path(__file__).resolve().parents[1] / "specs" / "yookassa.yaml"


@asynccontextmanager
async def _serve(app):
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


def _banner(title: str) -> None:
    print(f"\n=== {title} ===")


async def run_demo() -> None:
    demo_api = create_demo_api()
    with tempfile.TemporaryDirectory() as tmp_actions:
        async with (
            _serve(demo_api) as api_url,
            _serve(
                create_gateway(
                    f"{api_url}/openapi.json",
                    api_url,
                    poll_interval_secs=0.25,
                    custom_actions_dir=tmp_actions,
                )
            ) as gw_url,
            Client(f"{gw_url}/mcp") as mcp,
            httpx.AsyncClient() as http,
        ):
            # 1. MCP tools/list vs /catalog
            _banner("1. MCP tools/list и интроспекция /catalog")
            mcp_tools = [t.name for t in await mcp.list_tools()]
            catalog = (await http.get(f"{gw_url}/catalog")).raise_for_status().json()
            print("Внешние MCP-инструменты:", mcp_tools)
            print(f"Операций во внутреннем каталоге (/catalog): {catalog['count']}")
            assert mcp_tools == ["search", "execute", "save_action"]
            assert catalog["count"] == 7

            # 2. Code Mode search in Monty
            _banner("2. Code Mode: поиск инструментов и схем в песочнице Monty")
            by_tag = (
                await mcp.call_tool(
                    "search",
                    {
                        "code": '[{"name": t["name"], "method": t["method"], "path": t["path"]} '
                        'for t in tools if "Payments" in t["tags"]]'
                    },
                )
            ).structured_content["result"]
            print("Операции с тегом Payments:", json.dumps(by_tag, ensure_ascii=False))
            assert len(by_tag) == 4

            create_schema = (
                await mcp.call_tool(
                    "search",
                    {"code": '[t["input_schema"] for t in tools if t["name"] == "create_payment"][0]'},
                )
            ).structured_content["result"]
            print("Обязательные аргументы create_payment:", create_schema["required"])
            assert create_schema["required"] == ["body"]

            # 3. Multi-action chain ($ref + $template)
            _banner("3. Цепочка вызовов execute: create_payment -> get_receipt -> create_refund ($ref + $template)")
            chain_plan = {
                "steps": [
                    {
                        "id": "p",
                        "tool": "create_payment",
                        "arguments": {"body": {"amount": 4200, "description": "Демо заказ"}},
                    },
                    {
                        "id": "r",
                        "tool": "get_receipt",
                        "arguments": {"receipt_id": {"$ref": "p.receipt_id"}},
                    },
                    {
                        "id": "ref",
                        "tool": "create_refund",
                        "arguments": {
                            "body": {
                                "payment_id": {"$ref": "p.id"},
                                "reason": {"$template": "Автовозврат по чеку {r.id} на {r.amount} коп."},
                            }
                        },
                    },
                ],
                "return": ["r", "ref"],
            }
            chain_out = (await mcp.call_tool("execute", {"plan": chain_plan})).structured_content
            print("Результат цепочки:", json.dumps(chain_out, ensure_ascii=False))
            assert chain_out["r"]["amount"] == 4200
            assert chain_out["ref"]["reason"].startswith("Автовозврат по чеку ")

            # 4. Batch for_each + $item + when
            _banner("4. Пакетный и условный план: for_each + $item + when")
            batch_plan = {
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
                        "id": "captured_p3",
                        "tool": "capture_payment",
                        "when": {"ref": "p3.status", "eq": "pending"},
                        "arguments": {"payment_id": {"$ref": "p3.id"}},
                    },
                ],
                "return": ["receipts", "captured_p3"],
            }
            batch_out = (await mcp.call_tool("execute", {"plan": batch_plan})).structured_content
            print("Чеки успешных платежей:", [r["id"] for r in batch_out["receipts"]])
            print("Статус demo-3 после capture_payment:", batch_out["captured_p3"]["status"])
            assert [r["id"] for r in batch_out["receipts"]] == ["receipt-1", "receipt-2"]
            assert batch_out["captured_p3"]["status"] == "succeeded"

            # 5. Live automatic OpenAPI expansion (no /reload!)
            _banner("5. Автоматическое обновление каталога при изменении OpenAPI (без POST /reload)")
            (await http.post(f"{api_url}/_demo/enable-extra-routes")).raise_for_status()
            async with asyncio.timeout(3):
                while True:
                    found = (
                        await mcp.call_tool(
                            "search",
                            {"code": '[t["name"] for t in tools if t["name"] == "get_payment_summary"]'},
                        )
                    ).structured_content["result"]
                    if found == ["get_payment_summary"]:
                        break
                    await asyncio.sleep(0.05)
            health = (await http.get(f"{gw_url}/health")).raise_for_status().json()
            summary = (
                await mcp.call_tool(
                    "execute",
                    {"plan": {"steps": [{"id": "s", "tool": "get_payment_summary"}], "return": ["s"]}},
                )
            ).structured_content["s"]
            print(f"Каталог обновлён автоматически (tools={health['tools']}, reload_count={health['reload_count']})")
            print("Результат нового инструмента get_payment_summary:", json.dumps(summary, ensure_ascii=False))
            assert health["tools"] == 9
            assert summary["succeeded_count"] == 3

            # 6. Full real YooKassa OpenAPI (36/36)
            _banner("6. Компиляция полной спецификации ЮKassa (specs/yookassa.yaml)")
            async with AsyncMonty(max_processes=1, request_timeout=2) as monty:
                yoo_doc = await load_openapi(str(YOO_SPEC), http)
                yoo_comp = compile_openapi(yoo_doc)
                yoo_reg = ToolRegistry("https://api.yookassa.ru/v3", http)
                yoo_reg.replace(yoo_comp.tools)
                tags = await search_catalog("sorted(list({tag for t in tools for tag in t['tags']}))", yoo_reg, monty)
                post_payments = await search_catalog(
                    '[{"name": t["name"], "required": t["input_schema"]["required"], '
                    '"params": list(t["input_schema"]["properties"].keys())} '
                    'for t in tools if t["name"] == "post_payments"][0]',
                    yoo_reg,
                    monty,
                )
                print(f"Скомпилировано операций: {len(yoo_comp.tools)} (пропущено: {len(yoo_comp.skipped)})")
                print("Теги ЮKassa:", tags)
                print(
                    "Сводка post_payments (Idempotence-Key автогенерируется):",
                    json.dumps(post_payments, ensure_ascii=False),
                )
                assert len(yoo_comp.tools) == 36
                assert yoo_comp.skipped == {}

            # 7. Cross-agent custom merchant action (save_action -> search -> execute) & downloadable skill
            _banner("7. Кастомное действие продавца (save_action -> search -> execute) и /skill")
            saved_action = (
                await mcp.call_tool(
                    "save_action",
                    {
                        "name": "payment_with_receipt",
                        "description": "Получить платёж и его чек по payment_id за один вызов",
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
            ).structured_content
            print("Агент #1 сохранил действие:", json.dumps(saved_action, ensure_ascii=False))

            discovered_custom = (
                await mcp.call_tool("search", {"tag": "Custom"})
            ).structured_content["result"]
            print("Агент #2 нашёл в пуле:", [t["name"] for t in discovered_custom])
            assert [t["name"] for t in discovered_custom] == ["payment_with_receipt"]

            custom_out = (
                await mcp.call_tool(
                    "execute",
                    {
                        "plan": {
                            "steps": [
                                {
                                    "id": "res",
                                    "tool": "payment_with_receipt",
                                    "arguments": {"payment_id": "demo-2"},
                                }
                            ],
                            "return": ["res"],
                        }
                    },
                )
            ).structured_content["res"]
            print("Результат вызова payment_with_receipt(demo-2):", json.dumps(custom_out, ensure_ascii=False))
            assert custom_out["r"]["id"] == "receipt-2"

            skill_md = (await http.get(f"{gw_url}/skill")).raise_for_status().text
            assert "yookassa-mcp-gateway" in skill_md
            print(f"Скачиваемый Skill (/skill): {len(skill_md)} байт")

            # 8. Human-in-the-Loop (HITL) approval + live /metrics token savings
            _banner("8. Контур безопасности (HITL) и телеметрия экономии токенов (/metrics)")
            (await http.post(f"{gw_url}/policy", json={"enabled": True, "amount_threshold": 10000})).raise_for_status()
            blocked = (
                await mcp.call_tool(
                    "execute",
                    {
                        "plan": {
                            "steps": [
                                {
                                    "id": "ref",
                                    "tool": "create_refund",
                                    "arguments": {"body": {"payment_id": "demo-1", "reason": "HITL demo"}},
                                }
                            ],
                            "return": ["ref"],
                        }
                    },
                )
            ).structured_content
            print("Запрос возврата остановлен политикой HITL:", json.dumps(blocked, ensure_ascii=False))
            assert blocked["status"] == "approval_required"

            approved = (
                await http.post(f"{gw_url}/approvals/{blocked['approval_id']}/approve")
            ).raise_for_status().json()
            print("После подтверждения человеком:", json.dumps(approved["result"], ensure_ascii=False))
            assert approved["approval"]["status"] == "executed"

            metrics = (await http.get(f"{gw_url}/metrics")).raise_for_status().json()
            print(
                "Телеметрия /metrics:",
                json.dumps(
                    {
                        "totals": metrics["totals"],
                        "comparison": metrics["comparison"],
                    },
                    ensure_ascii=False,
                ),
            )
            assert metrics["totals"]["llm_roundtrips_saved"] >= 1

            # 9. Dry-run impact analysis, multi-agent roles/scopes, starter pack & YooKassa webhooks
            _banner("9. Режим Dry-Run, роли агентов, бизнес-пак и вебхуки ЮKassa")
            # Сбросим состояние mock API, чтобы продемонстрировать чистый dry-run и вебхук для demo-3
            (await http.post(f"{api_url}/_demo/reset")).raise_for_status()

            dry_report = (
                await mcp.call_tool(
                    "execute",
                    {
                        "dry_run": True,
                        "plan": {
                            "steps": [
                                {"id": "paid", "tool": "list_payments", "arguments": {"status": "succeeded"}},
                                {
                                    "id": "refunds",
                                    "tool": "create_refund",
                                    "for_each": {"$ref": "paid"},
                                    "arguments": {
                                        "body": {"payment_id": {"$item": "id"}, "reason": "Демо dry-run"}
                                    },
                                },
                            ],
                            "return": ["paid", "refunds"],
                        },
                    },
                )
            ).structured_content
            print("Сводка Dry-Run:", json.dumps(dry_report["summary"], ensure_ascii=False))
            assert dry_report["dry_run"] is True
            assert dry_report["summary"]["read_calls_executed"] == 1
            assert dry_report["summary"]["mutations_planned"] == 2
            assert dry_report["summary"]["affected_ids"] == ["demo-1", "demo-2"]
            assert dry_report["summary"]["would_require_approval"] is True
            assert (await http.get(f"{api_url}/refunds")).json() == []

            # Выпуск токена для агента с ролью analyst (только чтение)
            analyst_created = (
                await http.post(
                    f"{gw_url}/agents",
                    json={"name": "bi-analyst", "role": "analyst"},
                )
            ).raise_for_status().json()
            analyst_token = analyst_created["token"]
            async with Client(f"{gw_url}/mcp", auth=analyst_token) as analyst_mcp:
                analyst_tools = (await analyst_mcp.call_tool("search", {})).structured_content["result"]
                print(
                    "Инструменты роли analyst:",
                    [t["name"] for t in analyst_tools],
                )
                assert all(t["method"] in {"GET", "ACTION"} for t in analyst_tools)

            # Установка готового стартового пакета в 1 клик + авто-запуск по вебхуку ЮKassa
            pack_res = (
                await http.post(f"{gw_url}/packs/shop_starter/install")
            ).raise_for_status().json()
            print("Установлен пакет shop_starter:", pack_res["installed"])
            assert "capture_if_pending" in pack_res["installed"]

            # Отключим HITL для демонстрации автоматического срабатывания вебхука capture_if_pending
            (await http.post(f"{gw_url}/policy", json={"enabled": False, "amount_threshold": 10000})).raise_for_status()
            (
                await http.post(
                    f"{gw_url}/webhooks/rules",
                    json={
                        "event": "payment.waiting_for_capture",
                        "action_name": "capture_if_pending",
                        "argument_mapping": {"payment_id": "object.id"},
                        "dry_run": False,
                    },
                )
            ).raise_for_status()
            wh_res = (
                await http.post(
                    f"{gw_url}/webhooks/yookassa",
                    json={
                        "type": "notification",
                        "event": "payment.waiting_for_capture",
                        "object": {"id": "demo-3", "status": "waiting_for_capture"},
                    },
                )
            ).raise_for_status().json()
            print("Обработка вебхука payment.waiting_for_capture:", json.dumps(wh_res, ensure_ascii=False))
            assert wh_res["matched_rules"] == 1
            assert wh_res["executions"][0]["status"] == "ok"
            p3_after = (await http.get(f"{api_url}/payments/demo-3")).raise_for_status().json()
            assert p3_after["status"] == "succeeded"

    print("\nВсе 9 сценариев демонстрации выполнены успешно.")


if __name__ == "__main__":
    asyncio.run(run_demo())
