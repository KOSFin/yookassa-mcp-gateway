"""Token-savings telemetry and request event log for the MCP gateway."""

from __future__ import annotations

import json
import re
from collections import deque
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from gateway.registry import ToolRegistry
    from gateway.storage import GatewayStorage

_LATIN_OR_NUM = re.compile(r"^[A-Za-z0-9_]+$")
_CYRILLIC = re.compile(r"^[А-Яа-яёЁ]+$")
_TOKEN_CHUNK = re.compile(r"[A-Za-z0-9_]+|[А-Яа-яёЁ]+|[^\s\w]{1,3}")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def estimate_tokens(data: Any) -> tuple[int, int]:
    """Return (utf8_bytes, estimated_tokens) for a JSON-serializable payload."""
    try:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        text = str(data)
    utf8_bytes = len(text.encode("utf-8"))
    tokens = 0
    for tok in _TOKEN_CHUNK.findall(text):
        if _LATIN_OR_NUM.match(tok):
            tokens += max(1, (len(tok) + 3) // 4)
        elif _CYRILLIC.match(tok):
            tokens += max(1, (len(tok) + 1) // 2)
        else:
            # Grouped JSON punctuation (e.g. `":{"` or `"},`) -> 1 token in modern BPE tokenizers
            tokens += 1
    return utf8_bytes, tokens


def _preview(data: Any, limit: int = 160) -> str:
    try:
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        text = str(data)
    return text if len(text) <= limit else text[: limit - 3] + "..."


class GatewayMetrics:
    """Tracks MCP calls, REST calls, LLM roundtrips saved, and token savings."""

    def __init__(self, max_events: int = 100, storage: GatewayStorage | None = None) -> None:
        self._storage = storage
        self._events: deque[dict[str, Any]] = deque(maxlen=max_events)
        counters = storage.load_counters() if storage is not None else {}
        self.search_filter_calls: int = counters.get("search_filter_calls", 0)
        self.search_code_calls: int = counters.get("search_code_calls", 0)
        self.execute_calls: int = counters.get("execute_calls", 0)
        self.save_action_calls: int = counters.get("save_action_calls", 0)
        self.reload_calls: int = counters.get("reload_calls", 0)
        self.total_rest_calls: int = counters.get("total_rest_calls", 0)
        self.llm_roundtrips_saved: int = counters.get("llm_roundtrips_saved", 0)
        self.actual_search_tokens_spent: int = counters.get("actual_search_tokens_spent", 0)
        self.schema_overhead_saved_tokens: int = counters.get("schema_overhead_saved_tokens", 0)
        self.roundtrip_overhead_saved_tokens: int = counters.get("roundtrip_overhead_saved_tokens", 0)
        if storage is not None:
            for ev in reversed(storage.load_audit_events(max_events)):
                self._events.appendleft(ev)

    def _persist(self, event: dict[str, Any]) -> None:
        self._events.appendleft(event)
        if self._storage is None:
            return
        self._storage.append_audit_event(event)
        self._storage.save_counters(
            {
                "search_filter_calls": self.search_filter_calls,
                "search_code_calls": self.search_code_calls,
                "execute_calls": self.execute_calls,
                "save_action_calls": self.save_action_calls,
                "reload_calls": self.reload_calls,
                "total_rest_calls": self.total_rest_calls,
                "llm_roundtrips_saved": self.llm_roundtrips_saved,
                "actual_search_tokens_spent": self.actual_search_tokens_spent,
                "schema_overhead_saved_tokens": self.schema_overhead_saved_tokens,
                "roundtrip_overhead_saved_tokens": self.roundtrip_overhead_saved_tokens,
            }
        )

    def catalog_comparison(
        self,
        registry: ToolRegistry,
        gateway_tools_schema: list[dict[str, Any]],
    ) -> dict[str, Any]:
        catalog_tools = registry.list()
        naive_payload = [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
            }
            for tool in catalog_tools
        ]
        naive_bytes, naive_tokens = estimate_tokens(naive_payload)
        gw_bytes, gw_tokens = estimate_tokens(gateway_tools_schema)
        per_round_saved = max(0, naive_tokens - gw_tokens)
        per_round_pct = round((per_round_saved / naive_tokens) * 100, 1) if naive_tokens > 0 else 0.0
        return {
            "catalog_tools_count": len(catalog_tools),
            "gateway_tools_count": len(gateway_tools_schema),
            "naive_bytes": naive_bytes,
            "naive_tokens": naive_tokens,
            "gateway_bytes": gw_bytes,
            "gateway_tokens": gw_tokens,
            "per_round_saved_tokens": per_round_saved,
            "per_round_saved_pct": per_round_pct,
        }

    def record_search(
        self,
        mode: str,
        query_preview: str,
        returned_data: Any,
        *,
        duration_ms: float,
        status: str,
        registry: ToolRegistry,
        gateway_tools_schema: list[dict[str, Any]],
        error: str | None = None,
        agent_name: str = "default",
        agent_role: str = "admin",
    ) -> None:
        if mode == "code":
            self.search_code_calls += 1
        else:
            self.search_filter_calls += 1

        comp = self.catalog_comparison(registry, gateway_tools_schema)
        ret_bytes, ret_tokens = estimate_tokens(returned_data if error is None else {"error": error})
        self.actual_search_tokens_spent += ret_tokens
        self.schema_overhead_saved_tokens += comp["per_round_saved_tokens"]

        self._persist(
            {
                "id": f"evt_{uuid4().hex[:10]}",
                "timestamp": _utc_now_iso(),
                "kind": f"search:{mode}",
                "summary": query_preview[:160],
                "status": status,
                "agent_name": agent_name,
                "agent_role": agent_role,
                "rest_calls": 0,
                "roundtrips_saved": 0,
                "duration_ms": round(duration_ms, 2),
                "returned_bytes": ret_bytes,
                "returned_tokens": ret_tokens,
                "saved_tokens": max(0, comp["per_round_saved_tokens"] - ret_tokens),
                "error": error,
                "response_preview": _preview(returned_data if error is None else error),
            }
        )

    def record_execute(
        self,
        plan_dict: dict[str, Any],
        returned_data: Any,
        *,
        rest_calls: int,
        duration_ms: float,
        status: str,
        registry: ToolRegistry,
        gateway_tools_schema: list[dict[str, Any]],
        error: str | None = None,
        agent_name: str = "default",
        agent_role: str = "admin",
    ) -> None:
        self.execute_calls += 1
        self.total_rest_calls += rest_calls
        comp = self.catalog_comparison(registry, gateway_tools_schema)
        roundtrips_saved = max(0, rest_calls - 1) if status == "ok" else 0
        self.llm_roundtrips_saved += roundtrips_saved
        self.schema_overhead_saved_tokens += comp["per_round_saved_tokens"]
        rt_saved_tokens = roundtrips_saved * comp["naive_tokens"]
        self.roundtrip_overhead_saved_tokens += rt_saved_tokens

        ret_bytes, ret_tokens = estimate_tokens(returned_data if error is None else {"error": error})
        tools_seq = [s.get("tool", "?") for s in plan_dict.get("steps", []) if isinstance(s, dict)]
        summary = " -> ".join(tools_seq)

        self._persist(
            {
                "id": f"evt_{uuid4().hex[:10]}",
                "timestamp": _utc_now_iso(),
                "kind": "execute:dry_run" if status == "dry_run" else "execute",
                "summary": summary[:160],
                "status": status,
                "agent_name": agent_name,
                "agent_role": agent_role,
                "rest_calls": rest_calls,
                "roundtrips_saved": roundtrips_saved,
                "duration_ms": round(duration_ms, 2),
                "returned_bytes": ret_bytes,
                "returned_tokens": ret_tokens,
                "saved_tokens": comp["per_round_saved_tokens"] + rt_saved_tokens,
                "error": error,
                "response_preview": _preview(returned_data if error is None else error),
            }
        )

    def record_save_action(
        self,
        action_name: str,
        returned_data: Any,
        *,
        duration_ms: float,
        status: str,
        error: str | None = None,
        agent_name: str = "default",
        agent_role: str = "admin",
    ) -> None:
        self.save_action_calls += 1
        ret_bytes, ret_tokens = estimate_tokens(returned_data if error is None else {"error": error})
        self._persist(
            {
                "id": f"evt_{uuid4().hex[:10]}",
                "timestamp": _utc_now_iso(),
                "kind": "save_action",
                "summary": action_name,
                "status": status,
                "agent_name": agent_name,
                "agent_role": agent_role,
                "rest_calls": 0,
                "roundtrips_saved": 0,
                "duration_ms": round(duration_ms, 2),
                "returned_bytes": ret_bytes,
                "returned_tokens": ret_tokens,
                "saved_tokens": 0,
                "error": error,
                "response_preview": _preview(returned_data if error is None else error),
            }
        )

    def record_reload(self, report: dict[str, Any], *, duration_ms: float, status: str, error: str | None = None) -> None:
        self.reload_calls += 1
        ret_bytes, ret_tokens = estimate_tokens(report if error is None else {"error": error})
        self._persist(
            {
                "id": f"evt_{uuid4().hex[:10]}",
                "timestamp": _utc_now_iso(),
                "kind": "reload",
                "summary": f"tools={report.get('tools', '?')} added={len(report.get('added', []))}",
                "status": status,
                "rest_calls": 0,
                "roundtrips_saved": 0,
                "duration_ms": round(duration_ms, 2),
                "returned_bytes": ret_bytes,
                "returned_tokens": ret_tokens,
                "saved_tokens": 0,
                "error": error,
                "response_preview": _preview(report if error is None else error),
            }
        )

    def reset(self) -> None:
        self._events.clear()
        self.search_filter_calls = 0
        self.search_code_calls = 0
        self.execute_calls = 0
        self.save_action_calls = 0
        self.reload_calls = 0
        self.total_rest_calls = 0
        self.llm_roundtrips_saved = 0
        self.actual_search_tokens_spent = 0
        self.schema_overhead_saved_tokens = 0
        self.roundtrip_overhead_saved_tokens = 0
        if self._storage is not None:
            self._storage.save_counters(
                {
                    "search_filter_calls": 0,
                    "search_code_calls": 0,
                    "execute_calls": 0,
                    "save_action_calls": 0,
                    "reload_calls": 0,
                    "total_rest_calls": 0,
                    "llm_roundtrips_saved": 0,
                    "actual_search_tokens_spent": 0,
                    "schema_overhead_saved_tokens": 0,
                    "roundtrip_overhead_saved_tokens": 0,
                }
            )

    def snapshot(
        self,
        registry: ToolRegistry,
        gateway_tools_schema: list[dict[str, Any]],
    ) -> dict[str, Any]:
        comp = self.catalog_comparison(registry, gateway_tools_schema)
        naive_session_tokens = self.total_rest_calls * comp["naive_tokens"]
        gateway_rounds = self.search_filter_calls + self.search_code_calls + self.execute_calls
        gateway_session_tokens = gateway_rounds * comp["gateway_tokens"] + self.actual_search_tokens_spent
        net_saved = max(0, naive_session_tokens - gateway_session_tokens)
        total_mcp_calls = gateway_rounds + self.save_action_calls
        return {
            "comparison": comp,
            "totals": {
                "total_mcp_calls": total_mcp_calls,
                "search_filter_calls": self.search_filter_calls,
                "search_code_calls": self.search_code_calls,
                "execute_calls": self.execute_calls,
                "save_action_calls": self.save_action_calls,
                "reload_calls": self.reload_calls,
                "total_rest_calls": self.total_rest_calls,
                "llm_roundtrips_saved": self.llm_roundtrips_saved,
                "naive_session_tokens": naive_session_tokens,
                "gateway_session_tokens": gateway_session_tokens,
                "schema_overhead_saved_tokens": self.schema_overhead_saved_tokens,
                "roundtrip_overhead_saved_tokens": self.roundtrip_overhead_saved_tokens,
                "actual_search_tokens_spent": self.actual_search_tokens_spent,
                "net_tokens_saved": net_saved,
            },
            "formula_note": (
                "Токены считаются по BPE-модели (~4 латинских символа или ~2 кириллических на токен; групповая пунктуация JSON — 1 токен). "
                "Без шлюза (naive_session_tokens) на каждый из N REST-вызовов LLM отправляет весь tools/list (N × naive_tokens). "
                "Со шлюзом (gateway_session_tokens) LLM видит только 3 инструмента в каждом раунде search/execute + ответы search. "
                "Чистая экономия (net_tokens_saved) = naive_session_tokens − gateway_session_tokens."
            ),
            "events": list(self._events),
        }
