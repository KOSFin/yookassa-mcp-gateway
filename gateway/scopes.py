"""Role-based access scopes, custom roles, per-key permissions, and merchant account isolation."""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from gateway.actions import DEFAULT_ACCOUNT_ID
from gateway.executor import Plan
from gateway.policy import _extract_amount_minor_units, _has_invalid_amount, format_rub, is_read_only_tool

if TYPE_CHECKING:
    from gateway.compiler import Tool
    from gateway.registry import ToolRegistry
    from gateway.storage import GatewayStorage

RoleName = str
CUSTOM_ROLE_RE = re.compile(r"^[a-z][a-z0-9_-]{1,31}$")
VALID_ROLE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE", "MCP"})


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
    allowed_tools: frozenset[str] = frozenset()
    denied_tools: frozenset[str] = frozenset()
    builtin: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "label": self.label,
            "description": self.description,
            "allowed_methods": sorted(self.allowed_methods),
            "blocked_tags": sorted(self.blocked_tags),
            "can_save_actions": self.can_save_actions,
            "max_amount_minor": self.max_amount_minor,
            "allowed_tools": sorted(self.allowed_tools),
            "denied_tools": sorted(self.denied_tools),
            "builtin": self.builtin,
        }


ROLES: dict[str, RolePolicy] = {
    "admin": RolePolicy(
        name="admin",
        label="Администратор",
        description="Полный доступ ко всем инструментам (OpenAPI, Official MCP, Custom) и созданию новых действий.",
        allowed_methods=frozenset({"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE", "MCP"}),
        blocked_tags=frozenset(),
        blocked_name_pattern=None,
        can_save_actions=True,
        max_amount_minor=None,
        builtin=True,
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
        builtin=True,
    ),
    "analyst": RolePolicy(
        name="analyst",
        label="Аналитик (только чтение)",
        description="Только безопасные GET-операции, read-only Official MCP и read-only кастомные действия. Мутации и save_action запрещены.",
        allowed_methods=frozenset({"GET", "HEAD", "OPTIONS"}),
        blocked_tags=frozenset(),
        blocked_name_pattern=None,
        can_save_actions=False,
        max_amount_minor=0,
        builtin=True,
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
    account_id: str = DEFAULT_ACCOUNT_ID
    allowed_tools: tuple[str, ...] = ()
    denied_tools: tuple[str, ...] = ()
    max_amount_minor: int | None = None

    def public_dict(self) -> dict[str, Any]:
        preview = self.token_preview or _mask_token(self.token)
        return {
            "id": self.id,
            "name": self.name,
            "role": self.role,
            "token_preview": preview,
            "created_at": self.created_at,
            "from_env": self.from_env,
            "account_id": self.account_id,
            "allowed_tools": list(self.allowed_tools),
            "denied_tools": list(self.denied_tools),
            "max_amount_minor": self.max_amount_minor,
        }


def effective_agent_policy(base_role: RolePolicy, ident: AgentIdentity) -> RolePolicy:
    """Combine a role policy with optional per-key allow/deny/limit overrides."""
    if not ident.allowed_tools and not ident.denied_tools and ident.max_amount_minor is None:
        return base_role
    allowed = frozenset(ident.allowed_tools) if ident.allowed_tools else base_role.allowed_tools
    denied = base_role.denied_tools | frozenset(ident.denied_tools)
    max_amt = ident.max_amount_minor if ident.max_amount_minor is not None else base_role.max_amount_minor
    if base_role.max_amount_minor is not None and ident.max_amount_minor is not None:
        max_amt = min(base_role.max_amount_minor, ident.max_amount_minor)
    return RolePolicy(
        name=base_role.name,
        label=base_role.label,
        description=base_role.description,
        allowed_methods=base_role.allowed_methods,
        blocked_tags=base_role.blocked_tags,
        blocked_name_pattern=base_role.blocked_name_pattern,
        can_save_actions=base_role.can_save_actions,
        max_amount_minor=max_amt,
        allowed_tools=allowed,
        denied_tools=denied,
        builtin=base_role.builtin,
    )


@dataclass(frozen=True)
class AgentContext:
    name: str
    role: RoleName
    agent_id: str | None = None
    account_id: str = DEFAULT_ACCOUNT_ID
    policy_obj: RolePolicy | None = None

    @property
    def policy(self) -> RolePolicy:
        return self.policy_obj if self.policy_obj is not None else ROLES[self.role]


class AgentRegistry:
    """Manages built-in/custom roles and per-agent API tokens with optional SQLite persistence."""

    def __init__(
        self, agent_tokens_env: str = "", storage: GatewayStorage | None = None,
        *, strict_auth: bool = False, demo_mode: bool = False,
    ) -> None:
        self._storage = storage
        self._agent_tokens_env = agent_tokens_env
        self._by_id: dict[str, AgentIdentity] = {}
        self._by_token_hash: dict[str, AgentIdentity] = {}
        self._custom_roles: dict[str, RolePolicy] = {}
        self._strict_auth = strict_auth or bool(agent_tokens_env.strip())
        self.demo_mode = demo_mode

        if storage is not None:
            for rrow in storage.load_custom_roles():
                rp = RolePolicy(
                    name=rrow["name"],
                    label=rrow["label"],
                    description=rrow["description"],
                    allowed_methods=frozenset(rrow["allowed_methods"]),
                    blocked_tags=frozenset(),
                    blocked_name_pattern=None,
                    can_save_actions=bool(rrow["can_save_actions"]),
                    max_amount_minor=rrow["max_amount_minor"],
                    allowed_tools=frozenset(rrow["allowed_tools"]),
                    denied_tools=frozenset(rrow["denied_tools"]),
                    builtin=False,
                )
                self._custom_roles[rp.name] = rp

            for row in storage.load_agents():
                role_str = str(row["role"]).strip().lower()
                if role_str not in ROLES and role_str not in self._custom_roles:
                    continue
                ident = AgentIdentity(
                    id=row["id"],
                    name=row["name"],
                    role=role_str,
                    token="",
                    created_at=row["created_at"],
                    from_env=False,
                    token_hash=row["token_hash"],
                    token_preview=row["token_preview"],
                    account_id=row.get("account_id") or DEFAULT_ACCOUNT_ID,
                    allowed_tools=tuple(row.get("allowed_tools") or ()),
                    denied_tools=tuple(row.get("denied_tools") or ()),
                    max_amount_minor=row.get("max_amount_minor"),
                )
                self._by_id[ident.id] = ident
                self._by_token_hash[ident.token_hash] = ident

        self._load_env_tokens()

    def _load_env_tokens(self) -> None:
        if not self._agent_tokens_env.strip():
            return
        for idx, entry in enumerate(self._agent_tokens_env.split(","), 1):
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
                role=role_str,
                token=raw_token,
                created_at=_utc_now_iso(),
                from_env=True,
                token_hash=thash,
                token_preview=_mask_token(raw_token),
                account_id=DEFAULT_ACCOUNT_ID,
            )
            self._by_id[ident.id] = ident
            self._by_token_hash[thash] = ident

    def all_roles(self) -> dict[str, RolePolicy]:
        return {**ROLES, **self._custom_roles}

    def get_role(self, name: str) -> RolePolicy:
        role_lc = name.strip().lower()
        roles = self.all_roles()
        if role_lc not in roles:
            raise ValueError(f"Неизвестная роль '{name}'. Доступны: {', '.join(roles)}")
        return roles[role_lc]

    def upsert_custom_role(
        self,
        *,
        name: str,
        label: str = "",
        description: str = "",
        allowed_methods: list[str] | tuple[str, ...] = ("GET",),
        allowed_tools: list[str] | tuple[str, ...] = (),
        denied_tools: list[str] | tuple[str, ...] = (),
        can_save_actions: bool = False,
        max_amount_minor: int | None = None,
    ) -> RolePolicy:
        role_lc = name.strip().lower()
        if not CUSTOM_ROLE_RE.fullmatch(role_lc):
            raise ValueError(
                "Имя кастомной роли должно содержать 2–32 символа латиницы/цифр/'_'/'-' и начинаться с буквы"
            )
        if role_lc in ROLES:
            raise ValueError(f"Нельзя перезаписать встроенную роль '{role_lc}'")
        methods = frozenset(m.strip().upper() for m in allowed_methods if isinstance(m, str) and m.strip())
        invalid_methods = methods - VALID_ROLE_METHODS
        if invalid_methods:
            raise ValueError(f"Недопустимые HTTP/MCP методы роли: {', '.join(sorted(invalid_methods))}")
        if not methods and not allowed_tools:
            raise ValueError("Укажите хотя бы один разрешённый метод или инструмент")
        clean_allowed = tuple(dict.fromkeys(str(t).strip() for t in allowed_tools if str(t).strip()))
        clean_denied = tuple(dict.fromkeys(str(t).strip() for t in denied_tools if str(t).strip()))
        if max_amount_minor is not None and max_amount_minor < 0:
            raise ValueError("Лимит суммы роли не может быть отрицательным")

        clean_label = label.strip() or role_lc
        clean_desc = description.strip() or f"Кастомная роль '{clean_label}'"
        rp = RolePolicy(
            name=role_lc,
            label=clean_label,
            description=clean_desc,
            allowed_methods=methods,
            blocked_tags=frozenset(),
            blocked_name_pattern=None,
            can_save_actions=bool(can_save_actions),
            max_amount_minor=max_amount_minor,
            allowed_tools=frozenset(clean_allowed),
            denied_tools=frozenset(clean_denied),
            builtin=False,
        )
        self._custom_roles[role_lc] = rp
        if self._storage is not None:
            self._storage.save_custom_role(
                name=rp.name,
                label=rp.label,
                description=rp.description,
                allowed_methods=sorted(rp.allowed_methods),
                allowed_tools=list(clean_allowed),
                denied_tools=list(clean_denied),
                can_save_actions=rp.can_save_actions,
                max_amount_minor=rp.max_amount_minor,
            )
        return rp

    def delete_custom_role(self, name: str) -> bool:
        role_lc = name.strip().lower()
        if role_lc in ROLES:
            raise ValueError(f"Встроенную роль '{role_lc}' нельзя удалить")
        removed = self._custom_roles.pop(role_lc, None) is not None
        if self._storage is not None:
            self._storage.delete_custom_role(role_lc)
        return removed

    def create_agent(
        self,
        name: str,
        role: str,
        *,
        account_id: str = DEFAULT_ACCOUNT_ID,
        allowed_tools: list[str] | tuple[str, ...] | None = None,
        denied_tools: list[str] | tuple[str, ...] | None = None,
        max_amount_minor: int | None = None,
    ) -> AgentIdentity:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Имя агента не может быть пустым")
        role_policy = self.get_role(role)
        clean_acc = str(account_id or DEFAULT_ACCOUNT_ID).strip() or DEFAULT_ACCOUNT_ID
        clean_allowed = tuple(dict.fromkeys(str(t).strip() for t in (allowed_tools or ()) if str(t).strip()))
        clean_denied = tuple(dict.fromkeys(str(t).strip() for t in (denied_tools or ()) if str(t).strip()))
        if max_amount_minor is not None and max_amount_minor < 0:
            raise ValueError("Лимит суммы ключа не может быть отрицательным")

        raw_token = f"yk_mcp_{secrets.token_urlsafe(18)}"
        thash = hash_token(raw_token)
        preview = _mask_token(raw_token)
        ident = AgentIdentity(
            id=f"agt_{uuid4().hex[:10]}",
            name=clean_name,
            role=role_policy.name,
            token=raw_token,
            created_at=_utc_now_iso(),
            from_env=False,
            token_hash=thash,
            token_preview=preview,
            account_id=clean_acc,
            allowed_tools=clean_allowed,
            denied_tools=clean_denied,
            max_amount_minor=max_amount_minor,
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
                account_id=clean_acc,
                allowed_tools=list(clean_allowed),
                denied_tools=list(clean_denied),
                max_amount_minor=max_amount_minor,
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

    def delete_agents_for_account(self, account_id: str) -> int:
        to_remove = [
            ident for ident in self._by_id.values() if not ident.from_env and ident.account_id == account_id
        ]
        for ident in to_remove:
            self._by_id.pop(ident.id, None)
            if ident.token_hash:
                self._by_token_hash.pop(ident.token_hash, None)
        if self._storage is not None:
            self._storage.delete_agents_for_account(account_id)
        return len(to_remove)

    def list_agents(self) -> list[dict[str, Any]]:
        return [ident.public_dict() for ident in self._by_id.values()]

    def reset(self) -> None:
        self._custom_roles.clear()
        self._by_id.clear()
        self._by_token_hash.clear()
        self._load_env_tokens()

    @property
    def strict_auth(self) -> bool:
        return self._strict_auth or bool(self._by_id)

    def resolve_headers(self, headers: dict[str, str] | None) -> AgentContext:
        lc = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
        auth = lc.get("authorization", "").strip()
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
            ident = self._by_token_hash.get(hash_token(token))
            if ident is not None:
                base_role = self.all_roles().get(ident.role)
                if base_role is None:
                    raise ValueError(f"Роль '{ident.role}' этого ключа была удалена")
                eff_policy = effective_agent_policy(base_role, ident)
                return AgentContext(
                    name=ident.name,
                    role=ident.role,
                    agent_id=ident.id,
                    account_id=ident.account_id,
                    policy_obj=eff_policy,
                )
            raise ValueError("Неверный или отозванный Bearer-токен агента")

        if self.strict_auth and not self.demo_mode:
            raise ValueError("Требуется заголовок Authorization: Bearer <token>")

        account_hdr = lc.get("x-account-id", "").strip().lstrip("@").lower() or DEFAULT_ACCOUNT_ID
        if self.demo_mode:
            return AgentContext(name="demo", role="analyst", account_id=account_hdr)
        # Preserve role previews in unconfigured local mode, limited to built-in roles.
        role_hdr = lc.get("x-agent-role", "").strip().lower()
        if role_hdr in {"support", "analyst"}:
            role_policy = ROLES[role_hdr]
            agent_name = lc.get("x-agent-name", "").strip() or f"preview-{role_hdr}"
            return AgentContext(
                name=agent_name,
                role=role_policy.name,
                account_id=account_hdr,
                policy_obj=role_policy,
            )

        return AgentContext(
            name="default",
            role="admin",
            account_id=account_hdr,
            policy_obj=ROLES["admin"],
        )


def tool_allowed_for_role(
    tool: Tool,
    role: RolePolicy,
    registry: ToolRegistry,
    _seen: set[str] | None = None,
) -> tuple[bool, str | None]:
    if tool.name in role.denied_tools:
        return False, f"Инструмент {tool.name} запрещён для роли '{role.name}'"

    if role.name == "admin" and not role.denied_tools and not role.allowed_tools:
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
            if not ok and tool.name not in role.allowed_tools:
                return False, f"Внутри кастомного действия {tool.name}: {reason}"
            if inner_tool.name in role.denied_tools:
                return False, f"Внутри кастомного действия {tool.name}: {inner_tool.name} запрещён"
        return True, None

    if role.allowed_tools:
        if tool.name in role.allowed_tools:
            return True, None
        return False, f"Инструмент {tool.name} не входит в белый список роли '{role.name}'"

    if tool.method == "MCP" and role.name == "analyst":
        if is_read_only_tool(tool):
            blocked_hit = set(tool.tags) & role.blocked_tags
            if blocked_hit:
                return False, f"Тег {', '.join(sorted(blocked_hit))} запрещён для роли '{role.name}'"
            return True, None
        return False, f"Мутирующая MCP-операция {tool.name} запрещена для роли '{role.name}'"

    if tool.method not in role.allowed_methods:
        return False, f"Метод {tool.method} запрещён для роли '{role.name}'"
    blocked_hit = set(tool.tags) & role.blocked_tags
    if blocked_hit:
        return False, f"Тег {', '.join(sorted(blocked_hit))} запрещён для роли '{role.name}'"
    if role.blocked_name_pattern is not None and role.blocked_name_pattern.search(f"{tool.name} {tool.path}"):
        return False, f"Операция {tool.name} запрещена для роли '{role.name}'"
    return True, None


class ScopeDenied(ValueError):
    """The role policy rejected an operation in a plan."""


def check_plan_scope(
    plan: Plan,
    role: RolePolicy,
    registry: ToolRegistry,
    _seen: set[str] | None = None,
) -> None:
    if role.name == "admin" and not role.denied_tools and not role.allowed_tools and role.max_amount_minor is None:
        return
    custom_actions = {a.name: a for a in registry.list_actions()}
    seen = _seen or set()

    for step in plan.steps:
        tool = registry.get(step.tool)
        ok, reason = tool_allowed_for_role(tool, role, registry)
        if not ok:
            raise ScopeDenied(f"Доступ запрещён для роли '{role.name}' на шаге {step.id}: {reason}")

        check_amount_scope(tool, step.arguments, role, runtime=False)

        if step.tool in custom_actions and step.tool not in seen:
            act = custom_actions[step.tool]
            input_keys = set((act.input_schema.get("properties") or {}).keys())
            inner_plan = Plan.model_validate(act.plan, context={"input_keys": input_keys})
            check_plan_scope(inner_plan, role, registry, seen | {step.tool})


def check_amount_scope(tool: Tool, arguments: dict[str, Any], role: RolePolicy, *, runtime: bool = True) -> None:
    if role.max_amount_minor is None or tool.source == "custom" or is_read_only_tool(tool):
        return
    amount = _extract_amount_minor_units(arguments)
    if amount is not None and amount > role.max_amount_minor:
        raise ScopeDenied(
            f"Доступ запрещён для роли '{role.name}': сумма {format_rub(amount)} "
            f"превышает лимит роли ({format_rub(role.max_amount_minor)})"
        )
    if runtime and _has_invalid_amount(arguments):
        raise ScopeDenied(f"Доступ запрещён для роли '{role.name}': не удалось проверить сумму")
