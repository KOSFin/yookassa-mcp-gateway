"""Passwordless nickname-based merchant account registry (simulated YooKassa SSO)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from gateway.actions import DEFAULT_ACCOUNT_ID

if TYPE_CHECKING:
    from gateway.storage import GatewayStorage

ACCOUNT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,39}$")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_account_id(raw: str) -> str:
    clean = str(raw or "").strip().lstrip("@").lower()
    if not clean or not ACCOUNT_ID_RE.fullmatch(clean):
        raise ValueError(
            "Ник аккаунта должен начинаться с латинской буквы или цифры и содержать только a-z, 0-9, '_', '.', '-' (до 40 символов)."
        )
    return clean


@dataclass(frozen=True)
class Account:
    id: str
    nickname: str
    label: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "nickname": self.nickname,
            "label": self.label,
            "created_at": self.created_at,
        }


class AccountRegistry:
    """Tracks registered merchant accounts with optional SQLite persistence."""

    def __init__(self, storage: GatewayStorage | None = None) -> None:
        self._storage = storage
        self._accounts: dict[str, Account] = {}
        self._load_initial()

    def _seed_defaults(self) -> None:
        default_acc = Account(
            id=DEFAULT_ACCOUNT_ID,
            nickname=DEFAULT_ACCOUNT_ID,
            label="Магазин #1551443 (Песочница ЮKassa)",
            created_at=_utc_now_iso(),
        )
        self._accounts[default_acc.id] = default_acc
        if self._storage is not None:
            self._storage.save_account(
                account_id=default_acc.id,
                nickname=default_acc.nickname,
                label=default_acc.label,
                created_at=default_acc.created_at,
            )

    def _load_initial(self) -> None:
        if self._storage is not None:
            rows = self._storage.load_accounts()
            for row in rows:
                acc = Account(
                    id=row["id"],
                    nickname=row["nickname"],
                    label=row["label"],
                    created_at=row["created_at"],
                )
                self._accounts[acc.id] = acc
        if not self._accounts:
            self._seed_defaults()

    def list_accounts(self) -> list[dict[str, Any]]:
        return [acc.to_dict() for acc in self._accounts.values()]

    def get(self, account_id: str) -> Account | None:
        clean = str(account_id or "").strip().lstrip("@").lower()
        return self._accounts.get(clean)

    def exists(self, account_id: str) -> bool:
        return self.get(account_id) is not None

    def login_or_create(self, nickname: str, label: str = "") -> tuple[Account, bool]:
        acc_id = normalize_account_id(nickname)
        existing = self._accounts.get(acc_id)
        if existing is not None:
            return existing, False
        display_nick = str(nickname).strip().lstrip("@") or acc_id
        clean_label = str(label or "").strip() or f"@{display_nick}"
        acc = Account(
            id=acc_id,
            nickname=display_nick,
            label=clean_label,
            created_at=_utc_now_iso(),
        )
        self._accounts[acc.id] = acc
        if self._storage is not None:
            self._storage.save_account(
                account_id=acc.id,
                nickname=acc.nickname,
                label=acc.label,
                created_at=acc.created_at,
            )
        return acc, True

    def upsert_account(self, nickname: str, label: str = "") -> tuple[Account, bool]:
        acc_id = normalize_account_id(nickname)
        existing = self._accounts.get(acc_id)
        display_nick = str(nickname).strip().lstrip("@") or acc_id
        clean_label = str(label or "").strip() or (existing.label if existing else f"@{display_nick}")
        acc = Account(
            id=acc_id,
            nickname=display_nick,
            label=clean_label,
            created_at=existing.created_at if existing else _utc_now_iso(),
        )
        self._accounts[acc.id] = acc
        if self._storage is not None:
            self._storage.save_account(
                account_id=acc.id,
                nickname=acc.nickname,
                label=acc.label,
                created_at=acc.created_at,
            )
        return acc, existing is None

    def delete_account(self, account_id: str) -> bool:
        clean = normalize_account_id(account_id)
        removed = self._accounts.pop(clean, None) is not None
        if self._storage is not None:
            self._storage.delete_account(clean)
        if not self._accounts:
            self._seed_defaults()
        return removed

    def reset(self) -> None:
        self._accounts.clear()
        self._seed_defaults()
