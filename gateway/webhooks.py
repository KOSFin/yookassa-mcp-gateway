"""YooKassa webhook notification rules and automated action triggers."""

from __future__ import annotations

import json
import os
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from uuid import uuid4

from pydantic import JsonValue

from gateway.actions import DEFAULT_ACCOUNT_ID
from gateway.executor import Plan
from gateway.scopes import AgentContext

if TYPE_CHECKING:
    from gateway.storage import GatewayStorage


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _extract_dotted(payload: dict[str, Any], path: str) -> Any:
    current: Any = payload
    for seg in path.split("."):
        if isinstance(current, dict) and seg in current:
            current = current[seg]
        else:
            raise ValueError(f"Поле вебхука '{path}' не найдено в payload")
    return current


@dataclass(frozen=True)
class WebhookRule:
    id: str
    event: str
    action_name: str
    argument_mapping: dict[str, str]
    dry_run: bool = False
    enabled: bool = True
    created_at: str = ""
    account_id: str = DEFAULT_ACCOUNT_ID

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WebhookRule":
        return cls(
            id=str(data["id"]),
            event=str(data["event"]),
            action_name=str(data["action_name"]),
            argument_mapping={str(k): str(v) for k, v in (data.get("argument_mapping") or {}).items()},
            dry_run=bool(data.get("dry_run", False)),
            enabled=bool(data.get("enabled", True)),
            created_at=str(data.get("created_at") or _utc_now_iso()),
            account_id=str(data.get("account_id") or DEFAULT_ACCOUNT_ID).strip() or DEFAULT_ACCOUNT_ID,
        )


class WebhookEngine:
    """Matches incoming YooKassa webhook notifications against rules and invokes gateway actions."""

    def __init__(
        self,
        rules_path: Path | None = None,
        max_deliveries: int = 50,
        storage: GatewayStorage | None = None,
    ) -> None:
        self.rules_path = rules_path
        self._storage = storage
        self._rules: dict[str, WebhookRule] = {}
        self._deliveries: deque[dict[str, Any]] = deque(maxlen=max_deliveries)
        if self.rules_path is not None and self.rules_path.exists():
            try:
                raw = json.loads(self.rules_path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    for item in raw:
                        rule = WebhookRule.from_dict(item)
                        self._rules[rule.id] = rule
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if storage is not None:
            for entry in reversed(storage.load_webhook_deliveries(max_deliveries)):
                self._deliveries.appendleft(entry)

    def _persist(self) -> None:
        if self.rules_path is None:
            return
        self.rules_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.rules_path.with_suffix(".json.tmp")
        data = [r.to_dict() for r in self._rules.values()]
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.rules_path)

    def add_rule(
        self,
        *,
        event: str,
        action_name: str,
        argument_mapping: dict[str, str],
        dry_run: bool = False,
        enabled: bool = True,
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> WebhookRule:
        clean_event = event.strip()
        clean_action = action_name.strip()
        if not clean_event:
            raise ValueError("Событие вебхука (event) не может быть пустым")
        if not clean_action:
            raise ValueError("Имя действия (action_name) не может быть пустым")
        clean_acc = str(account_id or DEFAULT_ACCOUNT_ID).strip() or DEFAULT_ACCOUNT_ID
        rule = WebhookRule(
            id=f"whr_{uuid4().hex[:10]}",
            event=clean_event,
            action_name=clean_action,
            argument_mapping={str(k): str(v) for k, v in argument_mapping.items()},
            dry_run=dry_run,
            enabled=enabled,
            created_at=_utc_now_iso(),
            account_id=clean_acc,
        )
        self._rules[rule.id] = rule
        self._persist()
        return rule

    def delete_rule(self, rule_id: str) -> bool:
        removed = self._rules.pop(rule_id, None) is not None
        if removed:
            self._persist()
        return removed

    def list_rules(self, account_id: str | None = None) -> list[dict[str, Any]]:
        if account_id:
            clean_acc = str(account_id).strip()
            return [r.to_dict() for r in self._rules.values() if r.account_id == clean_acc]
        return [r.to_dict() for r in self._rules.values()]

    def list_deliveries(self, account_id: str | None = None) -> list[dict[str, Any]]:
        if account_id:
            clean_acc = str(account_id).strip()
            return [d for d in self._deliveries if str(d.get("account_id") or DEFAULT_ACCOUNT_ID) == clean_acc]
        return list(self._deliveries)

    def clear_all(self) -> None:
        self._rules.clear()
        self._deliveries.clear()
        if self.rules_path is not None and self.rules_path.exists():
            self.rules_path.unlink()

    async def process_webhook(
        self,
        payload: dict[str, Any],
        *,
        run_execute_fn: Callable[..., Awaitable[dict[str, JsonValue]]],
        force_dry_run: bool = False,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        """Run matching rules. ``force_dry_run`` (simulator) overrides every rule to dry_run=True."""
        if not isinstance(payload, dict) or payload.get("type") != "notification":
            raise ValueError('Ожидается уведомление ЮKassa формата {"type": "notification", "event": "...", "object": {...}}')
        event = payload.get("event")
        obj = payload.get("object")
        if not isinstance(event, str) or not event.strip() or not isinstance(obj, dict):
            raise ValueError("Уведомление вебхука должно содержать строковое 'event' и объект 'object'")

        clean_acc = str(account_id).strip() if account_id else None
        matched = [
            r for r in self._rules.values()
            if r.enabled and r.event == event and (clean_acc is None or r.account_id == clean_acc)
        ]
        executions: list[dict[str, Any]] = []

        for rule in matched:
            delivery_id = f"whd_{uuid4().hex[:10]}"
            dry_run = rule.dry_run or force_dry_run
            try:
                args = {arg_key: _extract_dotted(payload, src_path) for arg_key, src_path in rule.argument_mapping.items()}
                plan_obj = Plan.model_validate(
                    {
                        "steps": [{"id": "wh", "tool": rule.action_name, "arguments": args}],
                        "return": ["wh"],
                    }
                )
                result = await run_execute_fn(
                    plan_obj,
                    dry_run=dry_run,
                    agent_override=AgentContext(name=f"webhook:{event}", role="admin", account_id=rule.account_id),
                )
                status = (
                    "approval_required"
                    if result.get("status") == "approval_required"
                    else ("dry_run" if dry_run else "ok")
                )
                entry = {
                    "id": delivery_id,
                    "timestamp": _utc_now_iso(),
                    "event": event,
                    "rule_id": rule.id,
                    "action_name": rule.action_name,
                    "account_id": rule.account_id,
                    "dry_run": dry_run,
                    "simulated": force_dry_run,
                    "status": status,
                    "result": result,
                    "error": None,
                }
            except ValueError as exc:
                entry = {
                    "id": delivery_id,
                    "timestamp": _utc_now_iso(),
                    "event": event,
                    "rule_id": rule.id,
                    "action_name": rule.action_name,
                    "account_id": rule.account_id,
                    "dry_run": dry_run,
                    "simulated": force_dry_run,
                    "status": "error",
                    "result": None,
                    "error": str(exc),
                }
            self._deliveries.appendleft(entry)
            if self._storage is not None:
                self._storage.append_webhook_delivery(entry)
            executions.append(entry)

        return {
            "received": True,
            "event": event,
            "object_id": obj.get("id"),
            "matched_rules": len(matched),
            "executions": executions,
        }
