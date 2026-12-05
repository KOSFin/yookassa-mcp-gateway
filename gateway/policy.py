"""Human-in-the-loop (HITL) risk inspection and approval store for financial/destructive plans."""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from pydantic import JsonValue

from gateway.executor import Plan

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
    if tool.method == "MCP" and _READ_ONLY_MCP_NAME.match(tool.name):
        return True
    return False


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_plan_hash(plan_dict: dict[str, Any]) -> str:
    encoded = json.dumps(plan_dict, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _extract_amount_minor_units(arguments: dict[str, Any]) -> int | None:
    body = arguments.get("body")
    amount: Any = None
    if isinstance(body, dict) and "amount" in body:
        amount = body["amount"]
    elif "amount" in arguments:
        amount = arguments["amount"]
    else:
        return None
    if isinstance(amount, (int, float)) and not isinstance(amount, bool):
        return int(round(amount))
    if isinstance(amount, dict) and "value" in amount:
        try:
            minor = Decimal(str(amount["value"])) * 100
            return int(minor)
        except (InvalidOperation, ValueError):
            return None
    return None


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

    def inspect_plan(self, plan: Plan, registry: ToolRegistry) -> list[RiskFinding]:
        findings: list[RiskFinding] = []
        self._inspect_steps(plan, registry, findings=findings, prefix="", seen=set())
        return findings

    def _inspect_steps(
        self,
        plan: Plan,
        registry: ToolRegistry,
        *,
        findings: list[RiskFinding],
        prefix: str,
        seen: set[str],
    ) -> None:
        custom_actions = {a.name: a for a in registry.list_actions()}
        for step in plan.steps:
            step_label = f"{prefix}{step.id}" if prefix else step.id
            try:
                tool = registry.get(step.tool)
            except ValueError:
                continue

            if tool.method == "DELETE":
                findings.append(
                    RiskFinding(step_label, step.tool, "Удаляющая HTTP-операция (DELETE)")
                )
            elif not is_read_only_tool(tool) and (
                RISKY_NAME_PATTERN.search(tool.name) or RISKY_NAME_PATTERN.search(tool.path)
            ):
                findings.append(
                    RiskFinding(step_label, step.tool, f"Финансово-рискованная операция ({tool.name})")
                )

            amount_minor = _extract_amount_minor_units(step.arguments)
            if amount_minor is not None and amount_minor >= self.amount_threshold:
                findings.append(
                    RiskFinding(
                        step_label,
                        step.tool,
                        f"Крупная сумма операции ({amount_minor} коп. >= порога {self.amount_threshold} коп.)",
                    )
                )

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
                )


@dataclass
class PendingApproval:
    id: str
    plan_hash: str
    plan: dict[str, Any]
    risky_steps: list[dict[str, str]]
    status: Literal["pending", "approved", "executed", "rejected"]
    created_at: str
    resolved_at: str | None = None
    result: JsonValue = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "plan_hash": self.plan_hash,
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
        self._items: deque[PendingApproval] = deque(maxlen=maxlen)
        self._by_id: dict[str, PendingApproval] = {}
        if storage is not None:
            for row in reversed(storage.load_approvals(maxlen)):
                item = PendingApproval(
                    id=row["id"],
                    plan_hash=row["plan_hash"],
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

    def create(self, plan_dict: dict[str, Any], findings: list[RiskFinding]) -> PendingApproval:
        approval = PendingApproval(
            id=f"apr_{uuid4().hex[:12]}",
            plan_hash=canonical_plan_hash(plan_dict),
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

    def approve(self, approval_id: str) -> PendingApproval:
        item = self._by_id.get(approval_id)
        if item is None:
            raise ValueError(f"Unknown approval_id: {approval_id}")
        if item.status != "pending":
            raise ValueError(f"Approval {approval_id} is already {item.status}")
        item.status = "approved"
        item.resolved_at = _utc_now_iso()
        self.save(item)
        return item

    def reject(self, approval_id: str) -> PendingApproval:
        item = self._by_id.get(approval_id)
        if item is None:
            raise ValueError(f"Unknown approval_id: {approval_id}")
        if item.status != "pending":
            raise ValueError(f"Approval {approval_id} is already {item.status}")
        item.status = "rejected"
        item.resolved_at = _utc_now_iso()
        self.save(item)
        return item

    def consume_for_plan(self, approval_id: str, plan_dict: dict[str, Any]) -> PendingApproval:
        item = self._by_id.get(approval_id)
        if item is None:
            raise ValueError(f"Unknown approval_id: {approval_id}")
        if item.status != "approved":
            raise ValueError(f"Approval {approval_id} is {item.status}, expected approved")
        if item.plan_hash != canonical_plan_hash(plan_dict):
            raise ValueError(f"Plan does not match approved plan hash for {approval_id}")
        return item
