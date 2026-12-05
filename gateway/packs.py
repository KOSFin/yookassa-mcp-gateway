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

    def required_tools(self) -> set[str]:
        needed: set[str] = set()
        for act in self.actions:
            for step in act.plan.get("steps", []):
                if isinstance(step, dict) and isinstance(step.get("tool"), str):
                    needed.add(step["tool"])
        return needed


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
        target="Official YooKassa MCP (https://mcp.yookassa.ru)",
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
                        {"id": "payments", "tool": "yk_get_payments", "arguments": {}},
                        {"id": "refunds", "tool": "yk_get_refunds", "on_error": "continue", "arguments": {}},
                    ],
                    "on_error": "continue",
                    "return": ["payments", "refunds"],
                },
            ),
        ),
    ),
)

PACKS_BY_ID: dict[str, ActionPack] = {pack.id: pack for pack in PACKS}


def list_packs(registry: ToolRegistry, account_id: str | None = None) -> list[dict[str, Any]]:
    available = {t.name for t in registry.list()}
    installed_custom = {
        a.name
        for a in registry.list_actions()
        if account_id is None or a.account_id == account_id
    }
    out: list[dict[str, Any]] = []
    for pack in PACKS:
        missing = sorted(pack.required_tools() - available)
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
) -> dict[str, Any]:
    pack = PACKS_BY_ID.get(pack_id)
    if pack is None:
        raise ValueError(f"Неизвестный пакет действий: {pack_id}")

    available = {t.name for t in registry.list()}
    missing = sorted(pack.required_tools() - available)
    if missing:
        raise ValueError(
            f"Пакет '{pack_id}' несовместим с текущим OpenAPI. Отсутствуют операции: {', '.join(missing)}"
        )

    clean_acc = str(account_id or DEFAULT_ACCOUNT_ID).strip() or DEFAULT_ACCOUNT_ID
    installed: list[str] = []
    for raw_action in pack.actions:
        action = replace(raw_action, account_id=clean_acc)
        registry.register_action(action)
        if store is not None:
            store.save(action)
        installed.append(action.name)

    return {"pack_id": pack_id, "account_id": clean_acc, "installed": installed, "count": len(installed)}
