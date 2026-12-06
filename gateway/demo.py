"""Fixed plans for the HTTP demo. All inputs are local preview values."""

from copy import deepcopy
from typing import Any

from jsonschema import Draft202012Validator

from gateway.registry import ToolRegistry

SCENARIOS = {
    "catalog_search": ("Поиск по каталогу", "Найти операции с платежами, возвратами и чеками."),
    "refund_hitl_preview": ("Возврат с подтверждением", "Оценить возврат на 2 500 ₽ с чеком 54-ФЗ."),
    "payment_54fz_autopay": ("Платёж с чеком 54-ФЗ", "Оценить платёж на 1 990 ₽ с сохранением способа оплаты."),
    "hybrid_batch_audit": ("Гибридный план", "Проверить ссылку на ID платежа в REST capture. Без чтения используется ID-заглушка."),
}


def build_demo_plan(scenario: str, registry: ToolRegistry) -> dict[str, Any]:
    if scenario == "hybrid_batch_audit":
        payments = registry.upstream_tool_name("get_payments") or "get_payments"
        steps = [
            {"id": "payments", "tool": payments, "arguments": {}},
            {
                "id": "capture",
                "tool": "post_payments_payment_id_capture",
                "arguments": {
                    "payment_id": {"$ref": "payments.items.0.id", "default": "00000000-0000-0000-0000-000000000000"},
                    "body": {},
                },
            },
        ]
    elif scenario in {"refund_hitl_preview", "payment_54fz_autopay"}:
        refund = scenario == "refund_hitl_preview"
        step_id = "refund" if refund else "payment"
        amount = {"value": "2500.00" if refund else "1990.00", "currency": "RUB"}
        body = {
            "amount": amount,
            "receipt": {
                "customer": {"email": "buyer@example.com"},
                "items": [{
                    "description": "Подписка",
                    "quantity": 1,
                    "amount": amount,
                    "vat_code": 1,
                    "payment_mode": "full_payment",
                    "payment_subject": "service",
                }],
            },
        }
        if refund:
            body["payment_id"] = "00000000-0000-4000-8000-000000000000"
        else:
            body.update(
                save_payment_method=True,
                capture=True,
                confirmation={"type": "redirect", "return_url": "https://example.com/return"},
            )
        tool_name = f"post_{step_id}s"
        arguments = {"body": body}
        official = registry.upstream_tool_name(f"create_{step_id}")
        if official:
            schema = registry.get(official).input_schema
            properties = schema.get("properties")
            required_fields = {"amount", "payment_id"} if refund else {"amount", "receipt", "save_payment_method"}
            if isinstance(properties, dict) and required_fields <= properties.keys():
                official_body = {key: value for key, value in deepcopy(body).items() if key in properties}
                validator = Draft202012Validator(schema)
                if "receipt" in official_body:
                    receipt = official_body["receipt"]
                    if refund:
                        receipt.update(internet=True, tax_system_code=1)
                        receipt["items"][0]["measure"] = "piece"
                    for error in validator.iter_errors(official_body):
                        if (list(error.absolute_path) == ["receipt", "items", 0, "quantity"]
                                and error.validator == "type" and error.validator_value == "string"):
                            receipt["items"][0]["quantity"] = "1.00"
                            break
                if validator.is_valid(official_body):
                    tool_name, arguments = official, official_body
        steps = [{"id": step_id, "tool": tool_name, "arguments": arguments}]
    else:
        raise ValueError(f"Неизвестный сценарий плана: {scenario}")
    return {"steps": steps, "return": [step["id"] for step in steps]}
