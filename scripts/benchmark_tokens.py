#!/usr/bin/env python3
"""Reproducible token-overhead benchmark for YooGate MCP vs naive MCP tool catalogs.

Uses only the Python standard library and PyYAML. Network access is opt-in.
Token counting mirrors the deterministic BPE heuristic in `gateway/metrics.py`
(explicitly an analytical heuristic, not `tiktoken`).

Usage:
    python3 scripts/benchmark_tokens.py
    python3 scripts/benchmark_tokens.py --json
    python3 scripts/benchmark_tokens.py --rounds 15 --spec specs/yookassa.yaml
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen

import yaml

# --- Deterministic BPE heuristic (mirrors gateway/metrics.py) ---

_LATIN_OR_NUM = re.compile(r"^[A-Za-z0-9_]+$")
_CYRILLIC = re.compile(r"^[А-Яа-яёЁ]+$")
_TOKEN_CHUNK = re.compile(r"[A-Za-z0-9_]+|[А-Яа-яёЁ]+|[^\s\w]{1,3}")


def estimate_tokens(data: Any) -> tuple[int, int]:
    """Return (utf8_bytes, estimated_tokens) for a JSON-serializable payload.

    Heuristic from gateway/metrics.py:
    - ~4 Latin/digit/underscore chars per token
    - ~2 Cyrillic chars per token
    - grouped JSON punctuation (1..3 chars, e.g. `":{"`) = 1 token
    """
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    utf8_bytes = len(text.encode("utf-8"))
    tokens = 0
    for tok in _TOKEN_CHUNK.findall(text):
        if _LATIN_OR_NUM.match(tok):
            tokens += max(1, (len(tok) + 3) // 4)
        elif _CYRILLIC.match(tok):
            tokens += max(1, (len(tok) + 1) // 2)
        else:
            tokens += 1
    return utf8_bytes, tokens


# --- Standalone OpenAPI 3.0/3.1 compiler (mirrors gateway/compiler.py) ---

_METHODS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "trace"})
_BLOCKED_HEADERS = frozenset(
    {
        "host",
        "authorization",
        "proxy-authorization",
        "cookie",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
    }
)


class _OpenAPILoader(yaml.SafeLoader):
    """Preserve YAML timestamps as strings."""


_OpenAPILoader.add_constructor("tag:yaml.org,2002:timestamp", _OpenAPILoader.construct_scalar)


def _pointer(document: dict[str, Any], ref: str) -> Any:
    if not ref.startswith("#/"):
        raise ValueError(f"Only local JSON pointers are supported: {ref}")
    target: Any = document
    for token in unquote(ref[2:]).split("/"):
        key = token.replace("~1", "/").replace("~0", "~")
        target = target[int(key)] if isinstance(target, list) else target[key]
    return target


def _resolve(document: dict[str, Any], value: dict[str, Any]) -> dict[str, Any]:
    seen: set[str] = set()
    while "$ref" in value:
        ref = value["$ref"]
        if ref in seen:
            raise ValueError(f"Circular OpenAPI reference: {ref}")
        seen.add(ref)
        value = _pointer(document, ref)
    return value


class _SchemaExpander:
    """Collect reachable $ref definitions into local $defs, matching gateway/compiler.py."""

    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document
        self.openapi_30 = str(document.get("openapi", "")).startswith("3.0.")
        self.definitions: dict[str, Any] = {}
        self.names: dict[str, str] = {}
        self.discriminator_constraints = self._collect_discriminators()

    def _collect_discriminators(self) -> dict[str, dict[str, list[str]]]:
        constraints: dict[str, dict[str, set[str]]] = {}
        schemas = self.document.get("components", {}).get("schemas", {})
        if not isinstance(schemas, dict):
            return {}
        for sobj in schemas.values():
            if not isinstance(sobj, dict):
                continue
            disc = sobj.get("discriminator")
            if not isinstance(disc, dict):
                continue
            prop = disc.get("propertyName")
            mapping = disc.get("mapping")
            if isinstance(prop, str) and prop and isinstance(mapping, dict):
                for val, ref in mapping.items():
                    if isinstance(val, str) and isinstance(ref, str):
                        constraints.setdefault(ref, {}).setdefault(prop, set()).add(val)
        return {ref: {p: sorted(vs) for p, vs in props.items()} for ref, props in constraints.items()}

    def convert(self, schema: dict[str, Any] | bool) -> dict[str, Any] | bool:
        if isinstance(schema, bool):
            return schema
        result = dict(schema)
        if "$ref" in result:
            ref = result["$ref"]
            if ref not in self.names:
                key = re.sub(r"[^a-zA-Z0-9_-]", "_", unquote(ref.rsplit("/", 1)[-1]))
                if key in self.names.values():
                    key = f"{key}_{len(self.names)}"
                    while key in self.names.values():
                        key += "_"
                self.names[ref] = key
                converted = self.convert(_pointer(self.document, ref))
                disc_props = self.discriminator_constraints.get(ref)
                if disc_props and isinstance(converted, dict):
                    constraint_schema = {
                        "type": "object",
                        "properties": {
                            prop: ({"const": vals[0]} if len(vals) == 1 else {"enum": vals})
                            for prop, vals in disc_props.items()
                        },
                    }
                    converted = {"allOf": [converted, constraint_schema]}
                self.definitions[key] = converted
            key = self.names[ref].replace("~", "~0").replace("/", "~1")
            if self.openapi_30:
                nullable = bool(result.pop("nullable", False))
                ref_schema = {"$ref": f"#/$defs/{key}"}
                if nullable:
                    return {"anyOf": [ref_schema, {"type": "null"}]}
                return ref_schema
            result["$ref"] = f"#/$defs/{key}"
        for key in ("properties", "patternProperties", "dependentSchemas", "$defs"):
            val = result.get(key)
            if isinstance(val, dict):
                result[key] = {name: self.convert(item) for name, item in val.items()}
        for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
            val = result.get(key)
            if isinstance(val, list):
                result[key] = [self.convert(item) for item in val]
        for key in (
            "items",
            "additionalProperties",
            "not",
            "contains",
            "if",
            "then",
            "else",
            "propertyNames",
            "unevaluatedProperties",
            "unevaluatedItems",
        ):
            if key in result and isinstance(result[key], (dict, bool)):
                result[key] = self.convert(result[key])
        if "pattern" in result and isinstance(result["pattern"], str):
            try:
                re.compile(result["pattern"])
            except re.error:
                result["x-original-pattern"] = result.pop("pattern")
        if self.openapi_30:
            if result.pop("nullable", False):
                if isinstance(result.get("type"), str):
                    result["type"] = [result["type"], "null"]
                else:
                    for key in ("oneOf", "anyOf"):
                        if key in result and isinstance(result[key], list):
                            if {"type": "null"} not in result[key]:
                                result[key] = [*result[key], {"type": "null"}]
            for limit, exclusive in (("minimum", "exclusiveMinimum"), ("maximum", "exclusiveMaximum")):
                if result.pop(exclusive, False) and limit in result:
                    result[exclusive] = result.pop(limit)
        return result

    def finish(self, schema: dict[str, Any]) -> dict[str, Any]:
        if self.definitions:
            return {**schema, "$defs": {**schema.get("$defs", {}), **self.definitions}}
        return schema


def _pick_json_media(content: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(content, dict):
        return None
    if isinstance(content.get("application/json"), dict):
        return content["application/json"]
    for media_type, entry in content.items():
        if not isinstance(media_type, str) or not isinstance(entry, dict):
            continue
        mime = media_type.split(";", 1)[0].strip().lower()
        if mime == "application/json" or (mime.startswith("application/") and mime.endswith("+json")):
            return entry
    return None


def compile_openapi_tools(spec_path: Path) -> list[dict[str, Any]]:
    """Compile OpenAPI YAML/JSON into MCP `tools/list` payload entries with expanded `$defs`."""
    document = yaml.load(spec_path.read_bytes(), Loader=_OpenAPILoader)
    if not isinstance(document, dict) or not isinstance(document.get("paths"), dict):
        raise ValueError(f"Invalid OpenAPI document: {spec_path}")

    tools: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for path, raw_item in document["paths"].items():
        if not isinstance(raw_item, dict):
            continue
        item = _resolve(document, raw_item)
        item_params = item.get("parameters") if isinstance(item.get("parameters"), list) else []
        for method, operation in item.items():
            if not isinstance(method, str) or method.lower() not in _METHODS or not isinstance(operation, dict):
                continue
            method_lc = method.lower()
            fallback_name = re.sub(r"[^a-zA-Z0-9]+", "_", f"{method_lc}{path}").strip("_").lower()
            raw_op_id = operation.get("operationId")
            name = (
                re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_op_id).strip("_")
                if isinstance(raw_op_id, str) and raw_op_id.strip()
                else fallback_name
            ) or fallback_name
            if name in seen_names:
                suffix = 2
                while f"{fallback_name}_{suffix}" in seen_names:
                    suffix += 1
                name = f"{fallback_name}_{suffix}"
            seen_names.add(name)

            description = (
                str(operation.get("summary") or "")
                or str(operation.get("description") or "")
                or f"{method_lc.upper()} {path}"
            )
            expander = _SchemaExpander(document)
            properties: dict[str, Any] = {}
            required: list[str] = []

            body = operation.get("requestBody")
            if isinstance(body, dict):
                body = _resolve(document, body)
                media = _pick_json_media(body.get("content"))
                if media is not None:
                    properties["body"] = expander.convert(media.get("schema", {}))
                    if body.get("required"):
                        required.append("body")

            merged: dict[tuple[str, str], dict[str, Any]] = {}
            op_params = operation.get("parameters") if isinstance(operation.get("parameters"), list) else []
            for entry in [*item_params, *op_params]:
                if isinstance(entry, dict):
                    param = _resolve(document, entry)
                    merged[(param["in"], param["name"])] = param

            for (location, key), param in merged.items():
                if location not in {"path", "query", "header"}:
                    continue
                if location == "header" and key.lower() in _BLOCKED_HEADERS:
                    continue
                argument = key
                while argument in properties:
                    argument = f"{location}_{argument}"
                auto_idempotence = location == "header" and key.lower() == "idempotence-key"
                converted = expander.convert(param.get("schema", {}))
                if isinstance(converted, dict):
                    desc = param.get("description") or converted.get("description") or ""
                    if auto_idempotence:
                        suffix = "Auto-generated UUID if omitted."
                        desc = f"{desc} ({suffix})" if desc else suffix
                    if desc:
                        converted = {**converted, "description": desc}
                properties[argument] = converted
                if location == "path" or (bool(param.get("required")) and not auto_idempotence):
                    required.append(argument)

            input_schema = expander.finish(
                {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                }
            )
            tools.append(
                {
                    "name": name,
                    "description": description,
                    "inputSchema": input_schema,
                }
            )
    return tools


# --- Realistic schemas for the 9 Official YooKassa Hackathon MCP tools ---
# Endpoint: https://mcp.yookassa.ru/hackathon

_AMOUNT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Сумма операции с кодом валюты ISO-4217.",
    "properties": {
        "value": {"type": "string", "description": "Сумма в виде строки с двумя знаками после точки, например '1490.00'"},
        "currency": {"type": "string", "default": "RUB", "description": "Код валюты (RUB)"},
    },
    "required": ["value", "currency"],
}

_RECEIPT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": "Данные для формирования фискального чека по 54-ФЗ.",
    "properties": {
        "customer": {
            "type": "object",
            "description": "Данные покупателя (email и/или телефон для отправки чека).",
            "properties": {
                "full_name": {"type": "string", "description": "ФИО или наименование покупателя"},
                "email": {"type": "string", "format": "email", "description": "Электронная почта для отправки чека"},
                "phone": {"type": "string", "description": "Телефон в формате ITU-T E.164, например '79000000000'"},
                "inn": {"type": "string", "description": "ИНН покупателя (10 или 12 цифр)"},
            },
        },
        "items": {
            "type": "array",
            "description": "Позиции товаров/услуг в чеке (от 1 до 100).",
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string", "description": "Наименование товара или услуги (до 128 символов)"},
                    "amount": _AMOUNT_SCHEMA,
                    "vat_code": {"type": "integer", "minimum": 1, "maximum": 12, "description": "Код ставки НДС (1 — без НДС, 4 — 20%)"},
                    "quantity": {"type": "string", "description": "Количество, например '1.00'"},
                    "payment_mode": {
                        "type": "string",
                        "enum": ["full_prepayment", "partial_prepayment", "advance", "full_payment", "partial_payment", "credit", "credit_payment"],
                        "description": "Признак способа расчёта",
                    },
                    "payment_subject": {
                        "type": "string",
                        "enum": ["commodity", "excise", "job", "service", "payment", "another"],
                        "description": "Признак предмета расчёта",
                    },
                },
                "required": ["description", "amount", "vat_code", "quantity"],
            },
        },
        "tax_system_code": {"type": "integer", "minimum": 1, "maximum": 6, "description": "Система налогообложения магазина"},
    },
    "required": ["items"],
}

# The live /hackathon catalog uses get_payments/get_refunds despite the *_list names in the docs.
OFFICIAL_YOOKASSA_MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "create_payment",
        "description": "Создать платёж в ЮKassa с поддержкой подтверждения (redirect), фискального чека 54-ФЗ, двухстадийной оплаты (capture) и сохранения способа оплаты / автоплатежа (save_payment_method, payment_method_id).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "amount": _AMOUNT_SCHEMA,
                "description": {"type": "string", "maxLength": 128, "description": "Описание транзакции для пользователя и личного кабинета"},
                "capture": {"type": "boolean", "default": True, "description": "Автоматический приём поступившего платежа (false — двухстадийный hold)"},
                "confirmation": {
                    "type": "object",
                    "description": "Сценарий подтверждения платежа пользователем.",
                    "properties": {
                        "type": {"type": "string", "enum": ["redirect", "embedded", "qr", "mobile_application"]},
                        "return_url": {"type": "string", "format": "uri", "description": "URL возврата после оплаты"},
                        "locale": {"type": "string", "enum": ["ru_RU", "en_US"]},
                    },
                    "required": ["type"],
                },
                "save_payment_method": {"type": "boolean", "description": "Сохранить платёжные данные для последующих автоплатежей"},
                "payment_method_id": {"type": "string", "description": "ID ранее сохранённого способа оплаты для безакцептного автоплатежа"},
                "payment_method_data": {
                    "type": "object",
                    "description": "Данные для конкретного способа оплаты (bank_card, sbp, yoo_money и т. д.).",
                    "properties": {"type": {"type": "string"}},
                    "required": ["type"],
                },
                "receipt": _RECEIPT_SCHEMA,
                "metadata": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Произвольные метаданные (до 16 ключей)"},
            },
            "required": ["amount"],
        },
    },
    {
        "name": "get_payment",
        "description": "Получить актуальную информацию о платеже ЮKassa по его идентификатору payment_id (статус, сумма, способ оплаты, чек, возвращённая сумма).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "payment_id": {"type": "string", "description": "Идентификатор платежа в ЮKassa (UUID)"},
            },
            "required": ["payment_id"],
        },
    },
    {
        "name": "get_payments",
        "description": "Получить список платежей магазина с фильтрацией по статусу, периоду создания/подтверждения, способу оплаты и курсорной пагинацией.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["pending", "waiting_for_capture", "succeeded", "canceled"]},
                "created_at_gte": {"type": "string", "format": "date-time", "description": "Созданы не ранее (ISO 8601 UTC)"},
                "created_at_gt": {"type": "string", "format": "date-time"},
                "created_at_lte": {"type": "string", "format": "date-time", "description": "Созданы не позднее (ISO 8601 UTC)"},
                "created_at_lt": {"type": "string", "format": "date-time"},
                "captured_at_gte": {"type": "string", "format": "date-time"},
                "captured_at_lte": {"type": "string", "format": "date-time"},
                "payment_method": {"type": "string", "description": "Код способа оплаты (bank_card, sbp, yoo_money и др.)"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
                "cursor": {"type": "string", "description": "Курсор следующей страницы из next_cursor"},
            },
        },
    },
    {
        "name": "create_invoice",
        "description": "Выставить счёт на оплату в ЮKassa с товарной корзиной (cart), параметрами платежа, фискальным чеком 54-ФЗ и сроком действия expires_at.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "payment_data": {
                    "type": "object",
                    "description": "Данные для проведения платежа по счёту.",
                    "properties": {
                        "amount": _AMOUNT_SCHEMA,
                        "capture": {"type": "boolean", "default": True},
                        "description": {"type": "string", "maxLength": 128},
                        "save_payment_method": {"type": "boolean"},
                        "receipt": _RECEIPT_SCHEMA,
                        "metadata": {"type": "object", "additionalProperties": {"type": "string"}},
                    },
                    "required": ["amount"],
                },
                "cart": {
                    "type": "array",
                    "description": "Корзина товаров/услуг, отображаемая пользователю на странице счёта.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "description": {"type": "string", "maxLength": 128},
                            "price": _AMOUNT_SCHEMA,
                            "discount_price": _AMOUNT_SCHEMA,
                            "quantity": {"type": "number", "minimum": 0.001},
                        },
                        "required": ["description", "price", "quantity"],
                    },
                },
                "delivery_method_data": {
                    "type": "object",
                    "properties": {"type": {"type": "string", "enum": ["self"]}},
                    "required": ["type"],
                },
                "expires_at": {"type": "string", "format": "date-time", "description": "Срок действия счёта в ISO 8601 UTC"},
                "locale": {"type": "string", "enum": ["ru_RU", "en_US"]},
                "description": {"type": "string", "maxLength": 128},
                "metadata": {"type": "object", "additionalProperties": {"type": "string"}},
            },
            "required": ["payment_data", "cart", "expires_at"],
        },
    },
    {
        "name": "get_invoice",
        "description": "Получить статус и детали выставленного счёта ЮKassa (включая ссылку на оплату и связанный payment_id).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "invoice_id": {"type": "string", "description": "Идентификатор счёта в ЮKassa"},
            },
            "required": ["invoice_id"],
        },
    },
    {
        "name": "create_refund",
        "description": "Оформить полный или частичный возврат средств по успешному платежу с поддержкой чека возврата по 54-ФЗ.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "payment_id": {"type": "string", "description": "Идентификатор исходного платежа"},
                "amount": _AMOUNT_SCHEMA,
                "description": {"type": "string", "maxLength": 250, "description": "Причина возврата"},
                "receipt": _RECEIPT_SCHEMA,
                "sources": {
                    "type": "array",
                    "description": "Распределение возврата между магазинами (для сплитования).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "account_id": {"type": "string"},
                            "amount": _AMOUNT_SCHEMA,
                            "platform_fee_amount": _AMOUNT_SCHEMA,
                        },
                        "required": ["account_id", "amount"],
                    },
                },
            },
            "required": ["payment_id", "amount"],
        },
    },
    {
        "name": "get_refund",
        "description": "Получить статус и параметры возврата ЮKassa по идентификатору refund_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refund_id": {"type": "string", "description": "Идентификатор возврата в ЮKassa"},
            },
            "required": ["refund_id"],
        },
    },
    {
        "name": "get_refunds",
        "description": "Получить список возвратов с фильтрацией по payment_id, статусу и дате создания.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "payment_id": {"type": "string", "description": "Фильтр по идентификатору платежа"},
                "status": {"type": "string", "enum": ["pending", "succeeded", "canceled"]},
                "created_at_gte": {"type": "string", "format": "date-time"},
                "created_at_gt": {"type": "string", "format": "date-time"},
                "created_at_lte": {"type": "string", "format": "date-time"},
                "created_at_lt": {"type": "string", "format": "date-time"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
                "cursor": {"type": "string"},
            },
        },
    },
    {
        "name": "get_receipts",
        "description": "Получить список фискальных чеков 54-ФЗ с фильтрацией по payment_id, refund_id, статусу и периоду создания.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "payment_id": {"type": "string", "description": "Фильтр по ID платежа"},
                "refund_id": {"type": "string", "description": "Фильтр по ID возврата"},
                "status": {"type": "string", "enum": ["pending", "succeeded", "canceled"]},
                "created_at_gte": {"type": "string", "format": "date-time"},
                "created_at_gt": {"type": "string", "format": "date-time"},
                "created_at_lte": {"type": "string", "format": "date-time"},
                "created_at_lt": {"type": "string", "format": "date-time"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10},
                "cursor": {"type": "string"},
            },
        },
    },
]


# --- Exact YooGate MCP 3 meta-tools schema (mirrors gateway/main.py + Plan DSL) ---

YOOGATE_META_TOOLS: list[dict[str, Any]] = [
    {
        "name": "search",
        "description": (
            "Discover REST operations and saved custom actions in the catalog. Two modes (do not combine both):\n"
            "1. Structured/regex filter (recommended for fast lookup):\n"
            '   - search(query="payment|receipt") — regex search over name, path, tags, description (or search() to list all)\n'
            '   - search(tag="Payments", method="GET") or search(tag="Custom") — filter by tag or HTTP method\n'
            '   - search(names=["get_payment", "get_receipt"], include_schemas=True) — get parameter schemas\n'
            "   - Add `compact=True` with `include_schemas=True` for large schemas like `post_payments` (keeps structure compact under 16 KiB)\n"
            "2. Code Mode (Python in Monty sandbox over `tools` list):\n"
            '   - search(code=\'[t["name"] for t in tools if "Payments" in t["tags"]]\')\n'
            "   Use Code Mode when you need custom field projection across many tools."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                "names": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}], "default": None},
                "tag": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                "method": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                "include_schemas": {"type": "boolean", "default": False},
                "compact": {"type": "boolean", "default": False},
                "include_response_schema": {"type": "boolean", "default": False},
                "code": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
            },
        },
    },
    {
        "name": "execute",
        "description": (
            "Run a declarative REST action plan:\n"
            '{"steps":[{"id":"p","tool":"discovered_name","arguments":{}}],"return":["p"]}.\n'
            "Works with both OpenAPI REST tools and saved custom actions. Supports:\n"
            '- {"$ref":"step.field"} (optional "default") to reference earlier step results\n'
            '- {"$template":"text {step.field}"} or "{@item.field}" for string formatting\n'
            "- Batch loop (`for_each` is a property on the step, NEVER a tool name):\n"
            '  {"id":"r","tool":"get_receipt","for_each":{"$ref":"payments"},"arguments":{"receipt_id":{"$item":"receipt_id"}}}\n'
            '- "when":{"ref":"step.status","eq":"pending"} (eq, neq, in, exists)\n'
            '- "on_error":"stop" (default) or "continue" on the plan or individual step.\n'
            "Pass `dry_run=true` before risky or batch operations to execute read-only GET steps,\n"
            "simulate mutations without changing state, and receive a full impact summary\n"
            "(affected IDs, planned mutations, total amount, and risk flags).\n"
            "If Human-in-the-Loop approval is enabled and the plan is risky, returns\n"
            '{"status":"approval_required","approval_id":...} until approved.'
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "plan": {
                    "type": "object",
                    "properties": {
                        "steps": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string", "pattern": r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$"},
                                    "tool": {"type": "string"},
                                    "arguments": {"type": "object"},
                                    "for_each": {"anyOf": [{"type": "object", "properties": {"$ref": {"type": "string"}}, "required": ["$ref"]}, {"type": "null"}]},
                                    "when": {
                                        "anyOf": [
                                            {
                                                "type": "object",
                                                "properties": {
                                                    "ref": {"type": "string"},
                                                    "eq": {},
                                                    "neq": {},
                                                    "in": {"type": "array"},
                                                    "exists": {"type": "boolean"},
                                                },
                                                "required": ["ref"],
                                            },
                                            {"type": "null"},
                                        ]
                                    },
                                    "on_error": {"anyOf": [{"type": "string", "enum": ["stop", "continue"]}, {"type": "null"}]},
                                },
                                "required": ["id", "tool"],
                            },
                        },
                        "return": {"type": "array", "items": {"type": "string"}},
                        "on_error": {"type": "string", "enum": ["stop", "continue"], "default": "stop"},
                    },
                    "required": ["steps", "return"],
                },
                "approval_id": {"anyOf": [{"type": "string"}, {"type": "null"}], "default": None},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["plan"],
        },
    },
    {
        "name": "save_action",
        "description": (
            "Create and persist a reusable custom merchant action composed of existing tools.\n"
            "Once saved, any connected agent can discover it via search() and run it via execute().\n"
            'Inside `plan` arguments, use {"$input":"param"} or {"$template":"{@input.param}"}\n'
            "to inject parameters defined in `input_schema.properties`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "description": {"type": "string"},
                "input_schema": {"type": "object"},
                "plan": {"type": "object"},
                "tags": {"anyOf": [{"type": "array", "items": {"type": "string"}}, {"type": "null"}], "default": None},
            },
            "required": ["name", "description", "input_schema", "plan"],
        },
    },
]


def _build_sample_search_response(openapi_tools: list[dict[str, Any]], official_tools: list[dict[str, Any]]) -> dict[str, Any]:
    """Realistic compact search response (metadata list + 2 selected schemas) spent once per workflow."""
    compact_list = [
        {
            "name": t["name"],
            "description": t["description"][:100],
            "required_args": t["inputSchema"].get("required", []),
        }
        for t in [*official_tools, *openapi_tools]
    ]
    selected_schemas = [t for t in official_tools if t["name"] in {"create_payment", "get_payments"}]
    return {"catalog_listing": compact_list, "fetched_schemas": selected_schemas}


def run_benchmark(spec_path: Path, session_rounds: int = 15) -> dict[str, Any]:
    openapi_tools = compile_openapi_tools(spec_path)
    official_tools = OFFICIAL_YOOKASSA_MCP_TOOLS
    combined_tools = [*official_tools, *openapi_tools]
    yoogate_tools = YOOGATE_META_TOOLS

    official_bytes, official_tokens = estimate_tokens(official_tools)
    openapi_bytes, openapi_tokens = estimate_tokens(openapi_tools)
    combined_bytes, combined_tokens = estimate_tokens(combined_tools)
    yoogate_bytes, yoogate_tokens = estimate_tokens(yoogate_tools)

    # Top-5 heaviest OpenAPI tools for transparency
    per_tool_sizes = sorted(
        ((t["name"], *estimate_tokens(t)) for t in openapi_tools),
        key=lambda x: x[2],
        reverse=True,
    )

    # Per-round savings (tools/list payload sent on every LLM turn)
    saved_vs_openapi_round = max(0, openapi_tokens - yoogate_tokens)
    saved_vs_openapi_pct = round(saved_vs_openapi_round / openapi_tokens * 100, 1) if openapi_tokens else 0.0

    saved_vs_combined_round = max(0, combined_tokens - yoogate_tokens)
    saved_vs_combined_pct = round(saved_vs_combined_round / combined_tokens * 100, 1) if combined_tokens else 0.0

    saved_vs_official_round = max(0, official_tokens - yoogate_tokens)
    saved_vs_official_pct = round(saved_vs_official_round / official_tokens * 100, 1) if official_tokens else 0.0

    # 15-step session modeling:
    # - Naive MCP: each of `session_rounds` API calls takes 1 LLM turn -> session_rounds * tools/list tokens
    # - YooGate (schema-only, 1:1 turns): session_rounds * yoogate_tokens
    # - YooGate (realistic Plan DSL session: 2 search calls + ceil(session_rounds/3) execute plans + search payload)
    sample_search_bytes, sample_search_tokens = estimate_tokens(
        _build_sample_search_response(openapi_tools, official_tools)
    )
    execute_turns = max(1, (session_rounds + 2) // 3)
    yoogate_plan_turns = 2 + execute_turns

    naive_openapi_session = session_rounds * openapi_tokens
    naive_combined_session = session_rounds * combined_tokens
    naive_official_session = session_rounds * official_tokens

    yoogate_same_turns_session = session_rounds * yoogate_tokens + sample_search_tokens
    yoogate_plan_session = yoogate_plan_turns * yoogate_tokens + sample_search_tokens

    net_saved_same_turns_combined = max(0, naive_combined_session - yoogate_same_turns_session)
    net_saved_same_turns_combined_pct = (
        round(net_saved_same_turns_combined / naive_combined_session * 100, 1) if naive_combined_session else 0.0
    )

    net_saved_plan_combined = max(0, naive_combined_session - yoogate_plan_session)
    net_saved_plan_combined_pct = (
        round(net_saved_plan_combined / naive_combined_session * 100, 1) if naive_combined_session else 0.0
    )

    net_saved_plan_openapi = max(0, naive_openapi_session - yoogate_plan_session)
    net_saved_plan_openapi_pct = (
        round(net_saved_plan_openapi / naive_openapi_session * 100, 1) if naive_openapi_session else 0.0
    )

    repo_root = Path(__file__).resolve().parents[1]
    try:
        display_spec_path = str(spec_path.resolve().relative_to(repo_root))
    except ValueError:
        display_spec_path = spec_path.name

    return {
        "methodology": (
            "Детерминированная BPE-эвристика из gateway/metrics.py (НЕ tiktoken): "
            "~4 латинских/цифровых символа или ~2 кириллических символа на токен, "
            "групповая пунктуация JSON (1..3 символа) = 1 токен; OpenAPI $ref развёрнуты в $defs."
        ),
        "spec_path": display_spec_path,
        "session_rounds": session_rounds,
        "catalogs": {
            "official_mcp": {
                "tools": len(official_tools),
                "bytes": official_bytes,
                "tokens": official_tokens,
            },
            "openapi_rest_v3": {
                "tools": len(openapi_tools),
                "bytes": openapi_bytes,
                "tokens": openapi_tokens,
            },
            "combined_naive": {
                "tools": len(combined_tools),
                "bytes": combined_bytes,
                "tokens": combined_tokens,
            },
            "yoogate_mcp": {
                "tools": len(yoogate_tools),
                "bytes": yoogate_bytes,
                "tokens": yoogate_tokens,
            },
        },
        "per_round_savings": {
            "vs_official_mcp": {
                "tokens": saved_vs_official_round,
                "pct": saved_vs_official_pct,
                "ratio": round(official_tokens / yoogate_tokens, 2) if yoogate_tokens else 0.0,
            },
            "vs_openapi_rest_v3": {
                "tokens": saved_vs_openapi_round,
                "pct": saved_vs_openapi_pct,
                "ratio": round(openapi_tokens / yoogate_tokens, 2) if yoogate_tokens else 0.0,
            },
            "vs_combined_45": {
                "tokens": saved_vs_combined_round,
                "pct": saved_vs_combined_pct,
                "ratio": round(combined_tokens / yoogate_tokens, 2) if yoogate_tokens else 0.0,
            },
        },
        "session_comparison": {
            "rounds": session_rounds,
            "sample_search_bytes": sample_search_bytes,
            "sample_search_tokens": sample_search_tokens,
            "yoogate_plan_turns": yoogate_plan_turns,
            "naive_official_tokens": naive_official_session,
            "naive_openapi_tokens": naive_openapi_session,
            "naive_combined_tokens": naive_combined_session,
            "yoogate_same_turns_tokens": yoogate_same_turns_session,
            "yoogate_plan_tokens": yoogate_plan_session,
            "net_saved_same_turns_vs_combined": net_saved_same_turns_combined,
            "net_saved_same_turns_vs_combined_pct": net_saved_same_turns_combined_pct,
            "net_saved_plan_vs_combined": net_saved_plan_combined,
            "net_saved_plan_vs_combined_pct": net_saved_plan_combined_pct,
            "net_saved_plan_vs_openapi": net_saved_plan_openapi,
            "net_saved_plan_vs_openapi_pct": net_saved_plan_openapi_pct,
        },
        "top_heaviest_openapi_tools": [
            {"name": name, "bytes": b, "tokens": t} for name, b, t in per_tool_sizes[:5]
        ],
    }


def _fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def render_markdown(report: dict[str, Any]) -> str:
    c = report["catalogs"]
    pr = report["per_round_savings"]
    sc = report["session_comparison"]
    rounds = report["session_rounds"]

    lines = [
        "### Воспроизводимый бенчмарк накладных расходов `tools/list` (YooGate MCP)",
        "",
        f"> **Методика:** {report['methodology']}",
        "",
        "#### 1. Размер `tools/list` на 1 LLM-раунд",
        "",
        "| Вариант каталога | Инструментов | UTF-8 байт | Токенов / раунд | Экономия YooGate / раунд |",
        "| --- | ---: | ---: | ---: | ---: |",
        (
            f"| Официальный MCP ЮKassa (`/hackathon`) | {c['official_mcp']['tools']} | "
            f"{_fmt(c['official_mcp']['bytes'])} | {_fmt(c['official_mcp']['tokens'])} | "
            f"−{_fmt(pr['vs_official_mcp']['tokens'])} (−{pr['vs_official_mcp']['pct']}%, {pr['vs_official_mcp']['ratio']}×) |"
        ),
        (
            f"| REST API v3 ЮKassa (`specs/yookassa.yaml`, `$ref`→`$defs`) | {c['openapi_rest_v3']['tools']} | "
            f"{_fmt(c['openapi_rest_v3']['bytes'])} | {_fmt(c['openapi_rest_v3']['tokens'])} | "
            f"−{_fmt(pr['vs_openapi_rest_v3']['tokens'])} (−{pr['vs_openapi_rest_v3']['pct']}%, {pr['vs_openapi_rest_v3']['ratio']}×) |"
        ),
        (
            f"| **Полный объединённый каталог (MCP + REST v3)** | **{c['combined_naive']['tools']}** | "
            f"**{_fmt(c['combined_naive']['bytes'])}** | **{_fmt(c['combined_naive']['tokens'])}** | "
            f"**−{_fmt(pr['vs_combined_45']['tokens'])} (−{pr['vs_combined_45']['pct']}%, {pr['vs_combined_45']['ratio']}×)** |"
        ),
        (
            f"| **YooGate MCP (`search`, `execute`, `save_action`)** | **{c['yoogate_mcp']['tools']}** | "
            f"**{_fmt(c['yoogate_mcp']['bytes'])}** | **{_fmt(c['yoogate_mcp']['tokens'])}** | базовый уровень |"
        ),
        "",
        f"#### 2. Сессия из {rounds} шагов API (с учётом накладных расходов ответов `search`: +{_fmt(sc['sample_search_tokens'])} токенов)",
        "",
        "| Сценарий | LLM-раундов | Токенов на схемы + `search` | Чистая экономия vs 45 инструментов |",
        "| --- | ---: | ---: | ---: |",
        f"| Наивный MCP (45 инструментов, 1 вызов = 1 раунд) | {rounds} | {_fmt(sc['naive_combined_tokens'])} | 0 (0%) |",
        f"| Наивный OpenAPI MCP (36 инструментов, 1 вызов = 1 раунд) | {rounds} | {_fmt(sc['naive_openapi_tokens'])} | — |",
        (
            f"| YooGate MCP (без объединения в Plan DSL, {rounds} раундов + `search`) | {rounds} | "
            f"{_fmt(sc['yoogate_same_turns_tokens'])} | "
            f"−{_fmt(sc['net_saved_same_turns_vs_combined'])} (−{sc['net_saved_same_turns_vs_combined_pct']}%) |"
        ),
        (
            f"| **YooGate MCP + Plan DSL (2 `search` + {sc['yoogate_plan_turns'] - 2} пакетных `execute`)** | "
            f"**{sc['yoogate_plan_turns']}** | **{_fmt(sc['yoogate_plan_tokens'])}** | "
            f"**−{_fmt(sc['net_saved_plan_vs_combined'])} (−{sc['net_saved_plan_vs_combined_pct']}%)** |"
        ),
        "",
        "#### 3. Топ-5 самых тяжёлых OpenAPI-операций ЮKassa (после раскрытия `$ref`)",
        "",
        "| Операция | UTF-8 байт | Токенов |",
        "| --- | ---: | ---: |",
    ]
    for item in report["top_heaviest_openapi_tools"]:
        lines.append(f"| `{item['name']}` | {_fmt(item['bytes'])} | {_fmt(item['tokens'])} |")
    return "\n".join(lines)


def live_comparison(url: str, report: dict[str, Any]) -> dict[str, Any]:
    address = urlsplit(url)
    if address.scheme not in {"http", "https"} or not address.hostname or address.username is not None:
        raise ValueError("--live-url must be an HTTP(S) gateway base URL without credentials")
    if address.query or address.fragment:
        raise ValueError("--live-url must be a base URL without a query or fragment")
    with urlopen(f"{url.rstrip('/')}/api/dashboard", timeout=5) as response:
        comparison = json.load(response)["metrics"]["comparison"]
    local = report["catalogs"]
    return {
        "local_naive_tokens": local["combined_naive"]["tokens"],
        "live_naive_tokens": comparison["naive_tokens"],
        "local_gateway_tokens": local["yoogate_mcp"]["tokens"],
        "live_gateway_tokens": comparison["gateway_tokens"],
        "live_catalog_tools": comparison["catalog_tools_count"],
        "live_saved_tokens_per_round": comparison["per_round_saved_tokens"],
    }


def main(argv: list[str] | None = None) -> int:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Benchmark MCP tools/list token overhead for YooGate MCP.")
    parser.add_argument(
        "--spec",
        type=Path,
        default=repo_root / "specs" / "yookassa.yaml",
        help="Path to OpenAPI YAML/JSON spec (default: specs/yookassa.yaml)",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=15,
        help="Number of API steps in the simulated agent session (default: 15)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output machine-readable JSON instead of Markdown",
    )
    parser.add_argument("--live-url", help="Compare against /api/dashboard at this gateway base URL")
    args = parser.parse_args(argv)

    if not args.spec.exists():
        print(f"Error: spec file not found: {args.spec}", file=sys.stderr)
        return 1

    report = run_benchmark(args.spec, session_rounds=max(1, args.rounds))
    if args.live_url:
        try:
            report["live_comparison"] = live_comparison(args.live_url, report)
        except (URLError, OSError, ValueError, KeyError, TypeError) as exc:
            print(f"Error reading live dashboard: {exc}", file=sys.stderr)
            return 1
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report))
        if args.live_url:
            live = report["live_comparison"]
            print("\n#### 4. Сравнение с /api/dashboard\n")
            print("| Оценка | Локально | На шлюзе |")
            print("| --- | ---: | ---: |")
            print(f"| Наивный каталог | {live['local_naive_tokens']} | {live['live_naive_tokens']} |")
            print(f"| MCP-инструменты шлюза | {live['local_gateway_tokens']} | {live['live_gateway_tokens']} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
