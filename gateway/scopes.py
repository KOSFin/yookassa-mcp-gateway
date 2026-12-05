"""Role-based access scopes and per-agent Bearer tokens for multi-agent merchant setups."""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from gateway.executor import Plan
from gateway.policy import _extract_amount_minor_units, is_read_only_tool

if TYPE_CHECKING:
    from gateway.compiler import Tool
    from gateway.registry import ToolRegistry
    from gateway.storage import GatewayStorage

RoleName = Literal["admin", "support", "analyst"]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _mask_token(token: str) -> str:
    return f"{token[:8]}...{token[-4:]}" if len(token) > 12 else "***"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class RolePolicy:
    name: RoleName
    label: str
    description: str
    allowed_methods: frozenset[str]
    blocked_tags: frozenset[str]
    blocked_name_pattern: re.Pattern[str] | None
    can_save_actions: bool
    max_amount_minor: int | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "allowed_methods": sorted(self.allowed_methods),
            "blocked_tags": sorted(self.blocked_tags),
            "can_save_actions": self.can_save_actions,
            "max_amount_minor": self.max_amount_minor,
        }


ROLES: dict[RoleName, RolePolicy] = {
    "admin": RolePolicy(
        name="admin",
        label="Администратор",
        description="Полный доступ ко всем инструментам (OpenAPI, Official MCP, Custom) и созданию новых действий.",
        allowed_methods=frozenset({"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE", "MCP"}),
        blocked_tags=frozenset(),
        blocked_name_pattern=None,
        can_save_actions=True,
        max_amount_minor=None,
    ),
    "support": RolePolicy(
        name="support",
        label="Поддержка",
        description="Платежи, чеки, подтверждения и возвраты до 50 000 коп. (500 ₽). Без выплат, вебхуков, удалений и save_action.",
        allowed_methods=frozenset({"GET", "HEAD", "OPTIONS", "POST", "MCP"}),
        blocked_tags=frozenset({"Payouts", "Webhooks", "Settings", "POS links", "Personal data"}),
        blocked_name_pattern=re.compile(r"(payout|webhook|pos_link|personal_data|delete|deactivate)", re.IGNORECASE),
        can_save_actions=False,
        max_amount_minor=50000,
    ),
    "analyst": RolePolicy(
        name="analyst",
        label="Аналитик (только чтение)",
        description="Только безопасные GET-операции и read-only кастомные действия. Мутации и save_action запрещены.",
        allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
        blocked_tags=frozenset(),
        blocked_name_pattern=None,
        can_save_actions=False,
        max_amount_minor=0,
    ),
}


@dataclass(frozen=True)
class AgentIdentity:
    id: str
    name: str
    role: RoleName
    token: str
    created_at: str
    from_env: bool = False
    token_hash: str = ""
    token_preview: str = ""

    def public_dict(self) -> dict[str, Any]:
        preview = self.token_preview or _mask_token(self.token)
        return {
            "id": self.id,
            "name": self.name,
            "role": self.role,
            "token_preview": preview,
            "created_at": self.created_at,
            "from_env": self.from_env,
        }


@dataclass(frozen=True)
class AgentContext:
    name: str
    role: RoleName
    agent_id: str | None = None

    @property
    def policy(self) -> RolePolicy:
        return ROLES[self.role]


class AgentRegistry:
    """Manages per-agent API tokens and resolves incoming requests to an AgentContext."""

    def __init__(self, agent_tokens_env: str = "", storage: GatewayStorage | None = None) -> None:
        self._storage = storage
        self._by_id: dict[str, AgentIdentity] = {}
        self._by_token_hash: dict[str, AgentIdentity] = {}
        self.strict_auth: bool = bool(agent_tokens_env.strip())

        if storage is not None:
            for row in storage.load_agents():
                role_str = str(row["role"]).strip().lower()
                if role_str not in ROLES:
                    continue
                ident = AgentIdentity(
                    id=row["id"],
                    name=row["name"],
                    role=role_str,  # type: ignore[arg-type]
                    token="",
                    created_at=row["created_at"],
                    from_env=False,
                    token_hash=row["token_hash"],
                    token_preview=row["token_preview"],
                )
                self._by_id[ident.id] = ident
                self._by_token_hash[ident.token_hash] = ident

        if agent_tokens_env.strip():
            for idx, entry in enumerate(agent_tokens_env.split(","), 1):
                entry = entry.strip()
                if not entry or "=" not in entry:
                    continue
                lhs, role_raw = entry.split("=", 1)
                role_str = role_raw.strip().lower()
                if role_str not in ROLES:
                    raise ValueError(f"Unknown role in AGENT_TOKENS: {role_str}")
                if ":" in lhs:
                    name, token = lhs.split(":", 1)
                else:
                    name, token = f"env-{role_str}-{idx}", lhs
                raw_token = token.strip()
                thash = hash_token(raw_token)
                ident = AgentIdentity(
                    id=f"env_{idx}",
                    name=name.strip(),
                    role=role_str,  # type: ignore[arg-type]
                    token=raw_token,
                    created_at=_utc_now_iso(),
                    from_env=True,
                    token_hash=thash,
                    token_preview=_mask_token(raw_token),
                )
                self._by_id[ident.id] = ident
                self._by_token_hash[thash] = ident

    def create_agent(self, name: str, role: str) -> AgentIdentity:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Имя агента не может быть пустым")
        role_lc = role.strip().lower()
        if role_lc not in ROLES:
            raise ValueError(f"Неизвестная роль '{role}'. Доступны: {', '.join(ROLES)}")
        raw_token = f"yk_mcp_{secrets.token_urlsafe(18)}"
        thash = hash_token(raw_token)
        preview = _mask_token(raw_token)
        ident = AgentIdentity(
            id=f"agt_{uuid4().hex[:10]}",
            name=clean_name,
            role=role_lc,  # type: ignore[arg-type]
            token=raw_token,
            created_at=_utc_now_iso(),
            from_env=False,
            token_hash=thash,
            token_preview=preview,
        )
        self._by_id[ident.id] = ident
        self._by_token_hash[thash] = ident
        if self._storage is not None:
            self._storage.save_agent(
                agent_id=ident.id,
                name=ident.name,
                role=ident.role,
                token_hash=thash,
                token_preview=preview,
                created_at=ident.created_at,
            )
        return ident

    def delete_agent(self, agent_id: str) -> bool:
        ident = self._by_id.get(agent_id)
        if ident is None:
            return False
        if ident.from_env:
            raise ValueError("Токены из переменной окружения AGENT_TOKENS нельзя удалить через API")
        self._by_id.pop(agent_id, None)
        if ident.token_hash:
            self._by_token_hash.pop(ident.token_hash, None)
        if self._storage is not None:
            self._storage.delete_agent(agent_id)
        return True

    def list_agents(self) -> list[dict[str, Any]]:
        return [ident.public_dict() for ident in self._by_id.values()]

    def resolve_headers(self, headers: dict[str, str] | None) -> AgentContext:
        lc = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        auth = lc.get("authorization", "").strip()
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
            ident = self._by_token_hash.get(hash_token(token))
            if ident is not None:
                return AgentContext(name=ident.name, role=ident.role, agent_id=ident.id)
            raise ValueError("Неверный или отозванный Bearer-токен агента")

        if self.strict_auth:
            raise ValueError("Требуется заголовок Authorization: Bearer <token>")

        role_hdr = lc.get("x-agent-role", "").strip().lower()
        if role_hdr:
            if role_hdr not in ROLES:
                raise ValueError(f"Неизвестная роль '{role_hdr}'. Доступны: {', '.join(ROLES)}")
            agent_name = lc.get("x-agent-name", "").strip() or f"preview-{role_hdr}"
            return AgentContext(name=agent_name, role=role_hdr)  # type: ignore[arg-type]

        return AgentContext(name="default", role="admin")


def tool_allowed_for_role(
    tool: Tool,
    role: RolePolicy,
    registry: ToolRegistry,
    _seen: set[str] | None = None,
) -> tuple[bool, str | None]:
    if role.name == "admin":
        return True, None

    if tool.source == "custom":
        seen = _seen or set()
        if tool.name in seen:
            return False, f"Циклическая зависимость в {tool.name}"
        action = next((a for a in registry.list_actions() if a.name == tool.name), None)
        if action is None:
            return False, f"Неизвестное кастомное действие: {tool.name}"
        input_keys = set((action.input_schema.get("properties") or {}).keys())
        plan_obj = Plan.model_validate(action.plan, context={"input_keys": input_keys})
        for step in plan_obj.steps:
            try:
                inner_tool = registry.get(step.tool)
            except ValueError:
                return False, f"Неизвестный инструмент внутри действия: {step.tool}"
            ok, reason = tool_allowed_for_role(inner_tool, role, registry, seen | {tool.name})
            if not ok:
                return False, f"Внутри кастомного действия {tool.name}: {reason}"
        return True, None

    if tool.method == "MCP" and role.name == "analyst":
        if is_read_only_tool(tool):
            blocked_hit = set(tool.tags) & role.blocked_tags
            if blocked_hit:
                return False, f"Тег {', '.join(sorted(blocked_hit))} запрещён для роли '{role.name}'"
            return True, None
        return False, f"Мутирующая MCP-операция {tool.name} запрещена для роли '{role.name}'"

    if tool.method not in role.allowed_methods:
        return False, f"HTTP-метод {tool.method} запрещён для роли '{role.name}'"
    blocked_hit = set(tool.tags) & role.blocked_tags
    if blocked_hit:
        return False, f"Тег {', '.join(sorted(blocked_hit))} запрещён для роли '{role.name}'"
    if role.blocked_name_pattern is not None and role.blocked_name_pattern.search(f"{tool.name} {tool.path}"):
        return False, f"Операция {tool.name} запрещена для роли '{role.name}'"
    return True, None


def check_plan_scope(
    plan: Plan,
    role: RolePolicy,
    registry: ToolRegistry,
    _seen: set[str] | None = None,
) -> None:
    if role.name == "admin":
        return
    custom_actions = {a.name: a for a in registry.list_actions()}
    seen = _seen or set()

    for step in plan.steps:
        tool = registry.get(step.tool)
        ok, reason = tool_allowed_for_role(tool, role, registry)
        if not ok:
            raise ValueError(f"Доступ запрещён для роли '{role.name}' на шаге {step.id}: {reason}")

        if role.max_amount_minor is not None and not is_read_only_tool(tool):
            amt = _extract_amount_minor_units(step.arguments)
            if amt is not None and amt > role.max_amount_minor:
                raise ValueError(
                    f"Доступ запрещён для роли '{role.name}' на шаге {step.id}: "
                    f"сумма {amt} коп. превышает лимит роли ({role.max_amount_minor} коп.)"
                )

        if step.tool in custom_actions and step.tool not in seen:
            act = custom_actions[step.tool]
            input_keys = set((act.input_schema.get("properties") or {}).keys())
            inner_plan = Plan.model_validate(act.plan, context={"input_keys": input_keys})
            check_plan_scope(inner_plan, role, registry, seen | {step.tool})
