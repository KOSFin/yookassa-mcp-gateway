"""Persistent custom merchant actions composed from OpenAPI tools or other actions."""

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ACTION_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$")
DEFAULT_ACCOUNT_ID = "shop_1551443"
DEMO_ACCOUNTS: tuple[dict[str, str], ...] = (
    {"id": "shop_1551443", "label": "Магазин #1551443 (Песочница ЮKassa)"},
    {"id": "shop_2049102", "label": "Кофейня #2049102 (Второй аккаунт)"},
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class CustomAction:
    name: str
    description: str
    tags: tuple[str, ...]
    input_schema: dict[str, Any]
    plan: dict[str, Any]
    created_at: str = ""
    account_id: str = DEFAULT_ACCOUNT_ID

    def __post_init__(self) -> None:
        if not ACTION_NAME_RE.fullmatch(self.name):
            raise ValueError(
                "Action name must start with a letter or underscore and contain only letters, digits, '_' or '-' (max 64 chars)"
            )
        if not self.description.strip():
            raise ValueError("Action description must not be empty")
        if not self.created_at:
            object.__setattr__(self, "created_at", _utc_now_iso())
        clean_acc = str(self.account_id or DEFAULT_ACCOUNT_ID).strip() or DEFAULT_ACCOUNT_ID
        object.__setattr__(self, "account_id", clean_acc)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
            "input_schema": self.input_schema,
            "plan": self.plan,
            "created_at": self.created_at,
            "account_id": self.account_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CustomAction":
        if not isinstance(data, dict):
            raise ValueError("Custom action definition must be a JSON object")
        return cls(
            name=str(data.get("name", "")),
            description=str(data.get("description", "")),
            tags=tuple(str(tag) for tag in data.get("tags", []) if isinstance(tag, str)),
            input_schema=dict(data.get("input_schema") or {}),
            plan=dict(data.get("plan") or {}),
            created_at=str(data.get("created_at") or _utc_now_iso()),
            account_id=str(data.get("account_id") or DEFAULT_ACCOUNT_ID),
        )


class ActionStore:
    """Stores custom actions as atomic JSON files so any connected agent can discover them."""

    def __init__(self, directory: str | Path) -> None:
        self.directory = Path(directory)

    def _path_for(self, name: str, account_id: str | None = None) -> Path:
        if not ACTION_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid action name: {name}")
        if account_id is not None:
            safe_acc = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(account_id).strip() or DEFAULT_ACCOUNT_ID)
            return self.directory / f"{safe_acc}__{name}.json"
        return self.directory / f"{name}.json"

    def load_all(self) -> list[CustomAction]:
        if not self.directory.exists():
            return []
        actions: list[CustomAction] = []
        for path in sorted(self.directory.glob("*.json")):
            if path.name.startswith(("_", ".")):
                continue
            raw = json.loads(path.read_text(encoding="utf-8"))
            actions.append(CustomAction.from_dict(raw))
        return actions

    def save(self, action: CustomAction) -> Path:
        self.directory.mkdir(parents=True, exist_ok=True)
        target = self._path_for(action.name, action.account_id)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(action.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
        return target

    def delete(self, name: str, account_id: str | None = None) -> bool:
        if not ACTION_NAME_RE.fullmatch(name):
            raise ValueError(f"Invalid action name: {name}")
        removed = False
        if account_id is not None:
            scoped = self._path_for(name, account_id)
            if scoped.exists():
                scoped.unlink()
                removed = True
            legacy = self._path_for(name, None)
            if legacy.exists():
                try:
                    raw = json.loads(legacy.read_text(encoding="utf-8"))
                    if str(raw.get("account_id") or DEFAULT_ACCOUNT_ID) == account_id:
                        legacy.unlink()
                        removed = True
                except ValueError:
                    pass
            return removed

        legacy = self._path_for(name, None)
        if legacy.exists():
            legacy.unlink()
            removed = True
        if self.directory.exists():
            for path in self.directory.glob(f"*__{name}.json"):
                path.unlink()
                removed = True
        return removed

    def delete_for_account(self, account_id: str) -> int:
        if not self.directory.exists():
            return 0
        removed = 0
        for path in list(self.directory.glob("*.json")):
            if path.name.startswith(("_", ".")):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if str(raw.get("account_id") or DEFAULT_ACCOUNT_ID) == account_id:
                    path.unlink()
                    removed += 1
            except ValueError:
                continue
        return removed

    def clear_all(self) -> int:
        if not self.directory.exists():
            return 0
        removed = 0
        for path in self.directory.glob("*.json"):
            if path.name.startswith(("_", ".")):
                continue
            path.unlink()
            removed += 1
        return removed
