"""Curated one-click starter action packs for merchants."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from gateway.actions import DEFAULT_ACCOUNT_ID, ActionStore, CustomAction

if TYPE_CHECKING:
    from gateway.registry import ToolRegistry


@dataclass(frozen=True)
class ActionPack:
    id: str
    title: str
    description: str
    target: str
    actions: tuple[CustomAction, ...]


HACKATHON_REFUND_ACTION = "yk_refund_with_receipt"


def _hackathon_action(
    name: str, description: str, properties: dict[str, Any], steps: list[dict[str, Any]],
) -> CustomAction:
    return CustomAction(
        name=name,
        description=description,
        tags=("Official MCP", "Custom"),
        input_schema={
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        },
        plan={"steps": steps, "return": [step["id"] for step in steps]},
    )


_AMOUNT = {
    "type": "object",
    "properties": {"value": {"type": "string"}, "currency": {"type": "string"}},
    "required": ["value", "currency"],
}
_RECEIPT = {"type": "object", "description": "Чек 54-ФЗ с данными покупателя и позициями продажи или возврата"}
_STRING = {"type": "string", "minLength": 1}

PACKS: tuple[ActionPack, ...] = (
    ActionPack(
        id="shop_starter",
        title="Стартовый пакет магазина (Demo API)",
        description="4 готовых бизнес-действия: чек по платежу, выгрузка всех чеков, автоподтверждение pending-платежа и возврат с причиной из чека.",
        target="Demo Payments API",
        actions=(
            CustomAction(
                name="payment_with_receipt",
                description="Получить платёж и его фискальный чек по payment_id за один вызов",
                tags=("Payments", "Receipts", "Custom"),
                input_schema={
                    "type": "object",
                    "properties": {"payment_id": {"type": "string", "description": "ID платежа"}},
                    "required": ["payment_id"],
                    "additionalProperties": False,
                },
                plan={
                    "steps": [
                        {"id": "p", "tool": "get_payment", "arguments": {"payment_id": {"$input": "payment_id"}}},
                        {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}},
                    ],
                    "return": ["p", "r"],
                },
            ),
            CustomAction(
                name="all_succeeded_receipts",
                description="Получить фискальные чеки по всем успешным платежам (status=succeeded) одной пачкой",
                tags=("Payments", "Receipts", "Custom"),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                plan={
                    "steps": [
                        {"id": "paid", "tool": "list_payments", "arguments": {"status": "succeeded"}},
                        {
                            "id": "receipts",
                            "tool": "get_receipt",
                            "for_each": {"$ref": "paid"},
                            "arguments": {"receipt_id": {"$item": "receipt_id"}},
                        },
                    ],
                    "return": ["receipts"],
                },
            ),
            CustomAction(
                name="capture_if_pending",
                description="Проверить статус платежа и подтвердить его (capture), только если он в статусе pending",
                tags=("Payments", "Custom"),
                input_schema={
                    "type": "object",
                    "properties": {"payment_id": {"type": "string", "description": "ID платежа"}},
                    "required": ["payment_id"],
                    "additionalProperties": False,
                },
                plan={
                    "steps": [
                        {"id": "p", "tool": "get_payment", "arguments": {"payment_id": {"$input": "payment_id"}}},
                        {
                            "id": "captured",
                            "tool": "capture_payment",
                            "when": {"ref": "p.status", "eq": "pending"},
                            "arguments": {"payment_id": {"$ref": "p.id"}},
                        },
                    ],
                    "return": ["p", "captured"],
                },
            ),
            CustomAction(
                name="refund_with_receipt_reason",
                description="Оформить возврат по платежу с автоматическим указанием номера чека и суммы в причине",
                tags=("Payments", "Refunds", "Custom"),
                input_schema={
                    "type": "object",
                    "properties": {"payment_id": {"type": "string", "description": "ID платежа"}},
                    "required": ["payment_id"],
                    "additionalProperties": False,
                },
                plan={
                    "steps": [
                        {"id": "p", "tool": "get_payment", "arguments": {"payment_id": {"$input": "payment_id"}}},
                        {"id": "r", "tool": "get_receipt", "arguments": {"receipt_id": {"$ref": "p.receipt_id"}}},
                        {
                            "id": "refund",
                            "tool": "create_refund",
                            "arguments": {
                                "body": {
                                    "payment_id": {"$ref": "p.id"},
                                    "reason": {"$template": "Возврат по чеку {r.id} на {r.amount} коп."},
                                }
                            },
                        },
                    ],
                    "return": ["r", "refund"],
                },
            ),
        ),
    ),
    ActionPack(
        id="yookassa_pro",
        title="ЮKassa Про — аудит и контроль (OpenAPI ЮKassa)",
        description="Сценарии для официальной спецификации ЮKassa: полная карточка аудита платежа (платёж + чеки + возвраты) и список зависших waiting_for_capture.",
        target="YooKassa API v3 (specs/yookassa.yaml)",
        actions=(
            CustomAction(
                name="yoo_payment_audit",
                description="Полный аудит платежа ЮKassa: детали платежа, связанные чеки и возвраты по payment_id",
                tags=("Payments", "Receipts", "Refunds", "Custom"),
                input_schema={
                    "type": "object",
                    "properties": {"payment_id": {"type": "string", "description": "ID платежа ЮKassa"}},
                    "required": ["payment_id"],
                    "additionalProperties": False,
                },
                plan={
                    "steps": [
                        {"id": "payment", "tool": "get_payments_payment_id", "arguments": {"payment_id": {"$input": "payment_id"}}},
                        {"id": "receipts", "tool": "get_receipts", "arguments": {"payment_id": {"$input": "payment_id"}}},
                        {"id": "refunds", "tool": "get_refunds", "arguments": {"payment_id": {"$input": "payment_id"}}},
                    ],
                    "return": ["payment", "receipts", "refunds"],
                },
            ),
            CustomAction(
                name="yoo_waiting_payments",
                description="Найти платежи ЮKassa, ожидающие подтверждения (status=waiting_for_capture)",
                tags=("Payments", "Custom"),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                plan={
                    "steps": [
                        {
                            "id": "waiting",
                            "tool": "get_payments",
                            "arguments": {"status": "waiting_for_capture", "limit": 20},
                        }
                    ],
                    "return": ["waiting"],
                },
            ),
        ),
    ),
    ActionPack(
        id="yookassa_sandbox_mcp",
        title="ЮKassa Песочница (Official MCP)",
        description="Сценарии поверх официального MCP ЮKassa (yk_*): выставление счёта с корзиной и проверкой статуса за 1 вызов и сводка платежей/возвратов.",
        target="Official YooKassa MCP (https://mcp.yookassa.ru/hackathon)",
        actions=(
            CustomAction(
                name="yk_create_and_inspect_invoice",
                description="Выставить счёт на оплату в ЮKassa через yk_create_invoice и сразу прочитать его статус и ссылку через yk_get_invoice",
                tags=("Invoices", "Official MCP", "Custom"),
                input_schema={
                    "type": "object",
                    "properties": {
                        "amount_value": {"type": "string", "description": "Сумма, например '10.00'"},
                        "currency": {"type": "string", "default": "RUB", "description": "Код валюты"},
                        "item_name": {"type": "string", "description": "Название товара/услуги в корзине"},
                        "description": {"type": "string", "description": "Описание счёта"},
                        "expires_at": {"type": "string", "description": "ISO 8601 UTC дата истечения, например '2026-12-10T12:00:00Z'"},
                    },
                    "required": ["amount_value", "item_name", "expires_at"],
                    "additionalProperties": False,
                },
                plan={
                    "steps": [
                        {
                            "id": "created",
                            "tool": "yk_create_invoice",
                            "arguments": {
                                "amount": {
                                    "value": {"$input": "amount_value"},
                                    "currency": {"$input": "currency", "default": "RUB"},
                                },
                                "cart": [
                                    {
                                        "description": {"$input": "item_name"},
                                        "price": {
                                            "value": {"$input": "amount_value"},
                                            "currency": {"$input": "currency", "default": "RUB"},
                                        },
                                        "quantity": 1,
                                    }
                                ],
                                "description": {"$input": "description", "default": "Счёт через MCP-шлюз"},
                                "expires_at": {"$input": "expires_at"},
                            },
                        },
                        {
                            "id": "invoice",
                            "tool": "yk_get_invoice",
                            "arguments": {"id": {"$ref": "created.id"}},
                        },
                    ],
                    "return": ["created", "invoice"],
                },
            ),
            CustomAction(
                name="yk_sandbox_overview",
                description="Получить сводку платежей и возвратов из песочницы ЮKassa (Official MCP) за один запрос",
                tags=("Payments", "Refunds", "Official MCP", "Custom"),
                input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                plan={
                    "steps": [
                        {"id": "payments", "tool": "yk_get_payments_list", "arguments": {}},
                        {"id": "refunds", "tool": "yk_get_refunds_list", "on_error": "continue", "arguments": {}},
                    ],
                    "on_error": "continue",
                    "return": ["payments", "refunds"],
                },
            ),
        ),
    ),
    ActionPack(
        id="yookassa_hackathon_pro",
        title="ЮKassa Hackathon Pro",
        description="Платёж с чеком, автоплатёж, аудит, возврат с подтверждением и гибридный capture.",
        target="Official YooKassa MCP (https://mcp.yookassa.ru/hackathon) + YooKassa API v3",
        actions=(
            _hackathon_action(
                "yk_payment_with_saved_method",
                "Создать платёж с чеком 54-ФЗ и запросить сохранение способа оплаты.",
                {"amount": _AMOUNT, "receipt": _RECEIPT},
                [{"id": "payment", "tool": "yk_create_payment", "arguments": {
                    "amount": {"$input": "amount"}, "receipt": {"$input": "receipt"},
                    "save_payment_method": True,
                }}],
            ),
            _hackathon_action(
                "yk_repeat_payment",
                "Повторить платёж с чеком по ранее сохранённому payment_method_id.",
                {"amount": _AMOUNT, "receipt": _RECEIPT, "payment_method_id": _STRING},
                [{"id": "payment", "tool": "yk_create_payment", "arguments": {
                    "amount": {"$input": "amount"}, "receipt": {"$input": "receipt"},
                    "payment_method_id": {"$input": "payment_method_id"},
                }}],
            ),
            _hackathon_action(
                "yk_payment_audit",
                "Получить детали платежа, связанные чеки и список возвратов.",
                {"payment_id": _STRING},
                [
                    {"id": "payment", "tool": "yk_get_payment", "arguments": {"id": {"$input": "payment_id"}}},
                    {"id": "receipts", "tool": "yk_get_receipts", "arguments": {"payment_id": {"$input": "payment_id"}}},
                    {"id": "refunds", "tool": "yk_get_refunds_list", "arguments": {"payment_id": {"$input": "payment_id"}}},
                ],
            ),
            _hackathon_action(
                HACKATHON_REFUND_ACTION,
                "Проверьте возврат с чеком через dry_run. Выполнение требует подтверждения оператором.",
                {"payment_id": _STRING, "amount": _AMOUNT, "receipt": _RECEIPT},
                [{"id": "refund", "tool": "yk_create_refund", "arguments": {
                    "payment_id": {"$input": "payment_id"}, "amount": {"$input": "amount"},
                    "receipt": {"$input": "receipt"},
                }}],
            ),
            _hackathon_action(
                "yk_capture_waiting_payment",
                "Найти ожидающий платёж через MCP и подтвердить его на найденную сумму через REST API v3.",
                {},
                [
                    {"id": "waiting", "tool": "yk_get_payments_list", "arguments": {
                        "status": "waiting_for_capture", "limit": 1,
                    }},
                    {"id": "capture", "tool": "post_payments_payment_id_capture",
                     "when": {"ref": "waiting.items.0.status", "eq": "waiting_for_capture"},
                     "arguments": {
                         "payment_id": {"$ref": "waiting.items.0.id"},
                         "body": {"amount": {"$ref": "waiting.items.0.amount"}},
                     }},
                ],
            ),
        ),
    ),
)

PACKS_BY_ID: dict[str, ActionPack] = {pack.id: pack for pack in PACKS}


def _resolve_pack(pack: ActionPack, registry: ToolRegistry) -> tuple[list[CustomAction], list[str]]:
    available = {tool.name for tool in registry.list()}
    missing: set[str] = set()
    resolved: list[CustomAction] = []
    for action in pack.actions:
        steps = []
        for raw_step in action.plan["steps"]:
            step = dict(raw_step)
            name = step["tool"]
            if name.startswith("yk_"):
                upstream_name = registry.upstream_tool_name(name.removeprefix("yk_"))
                if upstream_name is None:
                    missing.add(name)
                else:
                    step["tool"] = upstream_name
                    properties = registry.get(upstream_name).input_schema.get("properties", {})
                    if name == "yk_get_payment" and "id" not in properties and "payment_id" in properties:
                        step["arguments"] = {"payment_id": step["arguments"]["id"]}
                    if pack.id == "yookassa_hackathon_pro":
                        for argument in step["arguments"]:
                            if argument not in properties:
                                missing.add(f"{upstream_name}.{argument}")
            elif name not in available:
                missing.add(name)
            steps.append(step)
        resolved.append(replace(action, plan={**action.plan, "steps": steps}))
    return resolved, sorted(missing)


def list_packs(registry: ToolRegistry, account_id: str | None = None) -> list[dict[str, Any]]:
    installed_custom = {
        a.name
        for a in registry.list_actions(account_id=account_id)
    }
    out: list[dict[str, Any]] = []
    for pack in PACKS:
        _, missing = _resolve_pack(pack, registry)
        out.append(
            {
                "id": pack.id,
                "title": pack.title,
                "description": pack.description,
                "target": pack.target,
                "compatible": len(missing) == 0,
                "missing_tools": missing,
                "installed_count": sum(1 for a in pack.actions if a.name in installed_custom),
                "total_count": len(pack.actions),
                "actions": [
                    {
                        "name": a.name,
                        "description": a.description,
                        "tags": list(a.tags),
                        "installed": a.name in installed_custom,
                    }
                    for a in pack.actions
                ],
            }
        )
    return out


def install_pack(
    pack_id: str,
    registry: ToolRegistry,
    store: ActionStore | None = None,
    *,
    account_id: str = DEFAULT_ACCOUNT_ID,
    preserve_existing: bool = False,
) -> dict[str, Any]:
    pack = PACKS_BY_ID.get(pack_id)
    if pack is None:
        raise ValueError(f"Неизвестный пакет действий: {pack_id}")

    actions, missing = _resolve_pack(pack, registry)
    if missing:
        raise ValueError(
            f"Пакет '{pack_id}' несовместим с текущим OpenAPI. Отсутствуют операции: {', '.join(missing)}"
        )

    clean_acc = str(account_id or DEFAULT_ACCOUNT_ID).strip() or DEFAULT_ACCOUNT_ID
    installed: list[str] = []
    existing = {action.name for action in registry.list_actions(clean_acc)} if preserve_existing else set()
    for raw_action in actions:
        if raw_action.name in existing:
            continue
        action = replace(raw_action, account_id=clean_acc)
        registry.register_action(action)
        if store is not None:
            store.save(action)
        installed.append(action.name)

    return {"pack_id": pack_id, "account_id": clean_acc, "installed": installed, "count": len(installed)}
