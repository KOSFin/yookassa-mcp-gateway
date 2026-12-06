"""Human-in-the-loop (HITL) risk inspection and approval store for financial/destructive plans."""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, DecimalException, ROUND_UP, localcontext
from threading import Lock
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from pydantic import JsonValue

from gateway.actions import DEFAULT_ACCOUNT_ID
from gateway.executor import Plan, _walk_expressions
from gateway.packs import HACKATHON_REFUND_ACTION

if TYPE_CHECKING:
    from gateway.compiler import Tool
    from gateway.registry import ToolRegistry
    from gateway.storage import GatewayStorage

RISKY_NAME_PATTERN = re.compile(r"(refund|cancel|payout|delete|deactivate)", re.IGNORECASE)
_READ_ONLY_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_READ_ONLY_MCP_NAME = re.compile(r"^(?:(?:yk|mcp|yookassa)_)?(?:get|list|search|find|fetch)_", re.IGNORECASE)


def is_read_only_tool(tool: Tool) -> bool:
    """Return True for safe read-only HTTP verbs and read-only Official MCP tools (e.g. yk_get_payments)."""
    if tool.method in _READ_ONLY_HTTP_METHODS:
        return True
    if tool.method == "MCP" and _READ_ONLY_MCP_NAME.match(tool.upstream_name or tool.name):
        return True
    return False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_plan_hash(plan_dict: dict[str, Any]) -> str:
    encoded = json.dumps(plan_dict, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def format_rub(amount_minor: int) -> str:
    rubles, kopecks = divmod(abs(amount_minor), 100)
    sign = "-" if amount_minor < 0 else ""
    whole = f"{rubles:,}".replace(",", " ")
    fraction = f",{kopecks:02d}" if kopecks else ""
    return f"{sign}{whole}{fraction} ₽"


def _amount_arguments(arguments: dict[str, Any]) -> list[Any]:
    body = arguments.get("body")
    values = [arguments["amount"]] if "amount" in arguments else []
    if isinstance(body, dict) and "amount" in body:
        values.append(body["amount"])
    return values


def _extract_amount_minor_units(arguments: dict[str, Any]) -> int | None:
    amounts = [_parse_amount(value) for value in _amount_arguments(arguments)]
    return max((value for value in amounts if value is not None), default=None)


def _has_invalid_amount(arguments: dict[str, Any]) -> bool:
    return any(_parse_amount(value) is None for value in _amount_arguments(arguments))


def _parse_amount(amount: Any) -> int | None:
    # Legacy numeric fields already use minor units. YooKassa decimal strings and
    # Money.value use major units, including strings with no decimal point.
    major_units = isinstance(amount, (str, dict))
    if isinstance(amount, dict):
        amount = amount.get("value")
    if isinstance(amount, bool) or not isinstance(amount, (int, float, str)):
        return None
    try:
        value = Decimal(str(amount))
        if not value.is_finite():
            return None
        with localcontext() as ctx:
            ctx.prec = max(ctx.prec, len(value.as_tuple().digits) + 2)
            if major_units:
                value *= 100
            # Saturate large inputs before int conversion to avoid expanding exponents.
            value = min(value.copy_abs(), Decimal(10) ** 100)
            return int(value.to_integral_value(rounding=ROUND_UP))
    except (DecimalException, ValueError):
        return None


def _amount_is_dynamic(arguments: dict[str, Any]) -> bool:
    body = arguments.get("body")
    if isinstance(body, dict) and any(key in body for key in ("$ref", "$item", "$input", "$template")):
        return True
    return any(next(_walk_expressions(value), None) is not None for value in _amount_arguments(arguments))


@dataclass(frozen=True)
class RiskFinding:
    step_id: str
    tool: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class ApprovalPolicy:
    enabled: bool = False
    amount_threshold: int = 10000

    def check_runtime_amount(self, tool: Tool, arguments: dict[str, Any], *, approved: bool) -> None:
        if approved or not self.enabled or tool.source == "custom" or is_read_only_tool(tool):
            return
        amount = _extract_amount_minor_units(arguments)
        if amount is not None and amount >= self.amount_threshold:
            raise ValueError(f"Сумма {format_rub(amount)} требует подтверждения оператором")
        if _has_invalid_amount(arguments):
            raise ValueError("Не удалось проверить сумму операции без подтверждения оператором")

    def inspect_plan(
        self, plan: Plan, registry: ToolRegistry, *, only_required: bool = False,
    ) -> list[RiskFinding]:
        findings: list[RiskFinding] = []
        self._inspect_steps(plan, registry, findings=findings, prefix="", seen=set(), only_required=only_required)
        return findings

    def _inspect_steps(
        self,
        plan: Plan,
        registry: ToolRegistry,
        *,
        findings: list[RiskFinding],
        prefix: str,
        seen: set[str],
        only_required: bool,
    ) -> None:
        custom_actions = {a.name: a for a in registry.list_actions()}
        for step in plan.steps:
            step_label = f"{prefix}{step.id}" if prefix else step.id
            try:
                tool = registry.get(step.tool)
            except ValueError:
                continue

            if step.tool == HACKATHON_REFUND_ACTION and step.tool in custom_actions:
                findings.append(RiskFinding(step_label, step.tool, "Возврат с чеком требует подтверждения оператором"))

            if not only_required and tool.method == "DELETE":
                findings.append(
                    RiskFinding(step_label, step.tool, "Удаляющая HTTP-операция (DELETE)")
                )
            elif not only_required and not is_read_only_tool(tool) and (
                RISKY_NAME_PATTERN.search(tool.name) or RISKY_NAME_PATTERN.search(tool.path)
            ):
                findings.append(
                    RiskFinding(step_label, step.tool, f"Финансово-рискованная операция ({tool.name})")
                )

            if not only_required and not is_read_only_tool(tool):
                amount_minor = _extract_amount_minor_units(step.arguments)
                if amount_minor is not None and amount_minor >= self.amount_threshold:
                    findings.append(RiskFinding(
                        step_label, step.tool,
                        f"Крупная сумма операции ({format_rub(amount_minor)} ≥ порога {format_rub(self.amount_threshold)})",
                    ))
                elif _amount_is_dynamic(step.arguments):
                    findings.append(RiskFinding(
                        step_label, step.tool,
                        "Сумма операции определяется во время выполнения",
                    ))

            if step.tool in custom_actions and step.tool not in seen:
                action = custom_actions[step.tool]
                input_keys = set((action.input_schema.get("properties") or {}).keys())
                inner_plan = Plan.model_validate(action.plan, context={"input_keys": input_keys})
                self._inspect_steps(
                    inner_plan,
                    registry,
                    findings=findings,
                    prefix=f"{step_label}.",
                    seen=seen | {step.tool},
                    only_required=only_required,
                )


@dataclass
class PendingApproval:
    id: str
    plan_hash: str
    plan: dict[str, Any]
    risky_steps: list[dict[str, str]]
    status: Literal["pending", "approved", "executing", "executed", "rejected", "failed"]
    created_at: str
    account_id: str = DEFAULT_ACCOUNT_ID
    max_amount_minor: int | None = None
    resolved_at: str | None = None
    result: JsonValue = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "plan_hash": self.plan_hash,
            "account_id": self.account_id,
            "max_amount_minor": self.max_amount_minor,
            "plan": self.plan,
            "risky_steps": self.risky_steps,
            "status": self.status,
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
            "result": self.result,
            "error": self.error,
        }


class ApprovalStore:
    """Queue of pending/resolved HITL approvals (newest first, capped at 100), optionally SQLite-backed."""

    def __init__(self, maxlen: int = 100, storage: GatewayStorage | None = None) -> None:
        self._storage = storage
        self._lock = Lock()
        self._items: deque[PendingApproval] = deque(maxlen=maxlen)
        self._by_id: dict[str, PendingApproval] = {}
        if storage is not None:
            for row in reversed(storage.load_approvals(maxlen)):
                item = PendingApproval(
                    id=row["id"],
                    plan_hash=row["plan_hash"],
                    account_id=row["account_id"],
                    max_amount_minor=row["max_amount_minor"],
                    plan=row["plan"],
                    risky_steps=row["risky_steps"],
                    status=row["status"],
                    created_at=row["created_at"],
                    resolved_at=row.get("resolved_at"),
                    result=row.get("result"),
                    error=row.get("error"),
                )
                self._items.appendleft(item)
                self._by_id[item.id] = item

    def save(self, item: PendingApproval) -> None:
        if self._storage is not None:
            self._storage.upsert_approval(item.to_dict())

    def create(
        self, plan_dict: dict[str, Any], findings: list[RiskFinding],
        account_id: str = DEFAULT_ACCOUNT_ID, max_amount_minor: int | None = None,
    ) -> PendingApproval:
        approval = PendingApproval(
            id=f"apr_{uuid4().hex[:12]}",
            plan_hash=canonical_plan_hash(plan_dict),
            account_id=account_id,
            max_amount_minor=max_amount_minor,
            plan=plan_dict,
            risky_steps=[f.to_dict() for f in findings],
            status="pending",
            created_at=_utc_now_iso(),
        )
        if len(self._items) == self._items.maxlen:
            evicted = self._items.pop()
            self._by_id.pop(evicted.id, None)
        self._items.appendleft(approval)
        self._by_id[approval.id] = approval
        self.save(approval)
        return approval

    def get(self, approval_id: str) -> PendingApproval | None:
        return self._by_id.get(approval_id)

    def list_all(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self._items]

    def pending_count(self) -> int:
        return sum(1 for item in self._items if item.status == "pending")

    def clear_all(self) -> None:
        self._items.clear()
        self._by_id.clear()

    def _transition(self, item: PendingApproval, expected: str, status: Literal["approved", "rejected", "executing"]) -> None:
        if item.status != expected:
            raise ValueError(f"Approval {item.id} is {item.status}, expected {expected}")
        resolved_at = _utc_now_iso()
        if self._storage is not None and not self._storage.transition_approval(item.id, expected, status, resolved_at):
            raise ValueError(f"Approval {item.id} has already changed")
        item.status = status
        item.resolved_at = resolved_at

    def _require_item(self, approval_id: str) -> PendingApproval:
        item = self._by_id.get(approval_id)
        if item is None:
            raise ValueError(f"Unknown approval_id: {approval_id}")
        return item

    def approve(self, approval_id: str) -> PendingApproval:
        with self._lock:
            item = self._require_item(approval_id)
            self._transition(item, "pending", "approved")
            return item

    def reject(self, approval_id: str) -> PendingApproval:
        with self._lock:
            item = self._require_item(approval_id)
            self._transition(item, "pending", "rejected")
            return item

    def consume_for_plan(
        self, approval_id: str, plan_dict: dict[str, Any], account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> PendingApproval:
        with self._lock:
            item = self._require_item(approval_id)
            if item.account_id != account_id:
                raise ValueError(f"Unknown approval_id: {approval_id}")
            if item.plan_hash != canonical_plan_hash(plan_dict):
                raise ValueError(f"Plan does not match approved plan hash for {approval_id}")
            self._transition(item, "approved", "executing")
            return item
