"""Self-contained live demonstration of the programmable REST -> MCP gateway (no LLM key needed)."""

import asyncio
import json
import socket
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
    async with (
        _serve(demo_api) as api_url,
        _serve(create_gateway(f"{api_url}/openapi.json", api_url, poll_interval_secs=0.25)) as gw_url,
        Client(f"{gw_url}/mcp") as mcp,
        httpx.AsyncClient() as http,
    ):
        # 1. MCP tools/list vs /catalog
        _banner("1. MCP tools/list и интроспекция /catalog")
        mcp_tools = [t.name for t in await mcp.list_tools()]
        catalog = (await http.get(f"{gw_url}/catalog")).raise_for_status().json()
        print("Внешние MCP-инструменты:", mcp_tools)
        print(f"Операций во внутреннем каталоге (/catalog): {catalog['count']}")
        assert mcp_tools == ["search", "execute"]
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

    print("\nВсе 6 сценариев демонстрации выполнены успешно.")


if __name__ == "__main__":
    asyncio.run(run_demo())
