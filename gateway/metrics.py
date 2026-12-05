"""Token-savings telemetry and per-account request event log for the MCP gateway."""

from __future__ import annotations

import json
import re
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from gateway.actions import DEFAULT_ACCOUNT_ID

if TYPE_CHECKING:
    from gateway.compiler import Tool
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


@dataclass
class _AccountBucket:
    max_events: int = 100
    search_filter_calls: int = 0
    search_code_calls: int = 0
    execute_calls: int = 0
    save_action_calls: int = 0
    reload_calls: int = 0
    total_rest_calls: int = 0
    llm_roundtrips_saved: int = 0
    actual_search_tokens_spent: int = 0
    schema_overhead_saved_tokens: int = 0
    roundtrip_overhead_saved_tokens: int = 0
    events: deque[dict[str, Any]] = field(init=False)

    def __post_init__(self) -> None:
        self.events = deque(maxlen=self.max_events)

    def counters_dict(self) -> dict[str, int]:
        return {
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

    def load_counters(self, raw: dict[str, int]) -> None:
        self.search_filter_calls = int(raw.get("search_filter_calls", 0))
        self.search_code_calls = int(raw.get("search_code_calls", 0))
        self.execute_calls = int(raw.get("execute_calls", 0))
        self.save_action_calls = int(raw.get("save_action_calls", 0))
        self.reload_calls = int(raw.get("reload_calls", 0))
        self.total_rest_calls = int(raw.get("total_rest_calls", 0))
        self.llm_roundtrips_saved = int(raw.get("llm_roundtrips_saved", 0))
        self.actual_search_tokens_spent = int(raw.get("actual_search_tokens_spent", 0))
        self.schema_overhead_saved_tokens = int(raw.get("schema_overhead_saved_tokens", 0))
        self.roundtrip_overhead_saved_tokens = int(raw.get("roundtrip_overhead_saved_tokens", 0))


class GatewayMetrics:
    """Tracks MCP calls, REST calls, LLM roundtrips saved, and per-account token savings."""

    def __init__(self, max_events: int = 100, storage: GatewayStorage | None = None) -> None:
        self._storage = storage
        self._max_events = max_events
        self._catalog_sizes: OrderedDict[tuple, tuple[Any, dict[str, Any]]] = OrderedDict()
        self._schema_sizes: dict[tuple[str, str], tuple[int, int]] = {}
        self._schema_catalog: tuple[str | None, str] | None = None
        self._global_events: deque[dict[str, Any]] = deque(maxlen=max_events)
        self._buckets: dict[str, _AccountBucket] = {}

        if storage is not None:
            for acc_id, counters in storage.load_account_counters().items():
                self._bucket(acc_id).load_counters(counters)
            for ev in reversed(storage.load_audit_events(max_events)):
                acc_id = str(ev.get("account_id") or DEFAULT_ACCOUNT_ID)
                self._global_events.appendleft(ev)
                self._bucket(acc_id).events.appendleft(ev)

    def _bucket(self, account_id: str | None) -> _AccountBucket:
        clean = str(account_id or DEFAULT_ACCOUNT_ID).strip().lstrip("@").lower() or DEFAULT_ACCOUNT_ID
        bucket = self._buckets.get(clean)
        if bucket is None:
            bucket = _AccountBucket(max_events=self._max_events)
            self._buckets[clean] = bucket
        return bucket

    @property
    def search_filter_calls(self) -> int:
        return sum(b.search_filter_calls for b in self._buckets.values())

    @property
    def search_code_calls(self) -> int:
        return sum(b.search_code_calls for b in self._buckets.values())

    @property
    def execute_calls(self) -> int:
        return sum(b.execute_calls for b in self._buckets.values())

    @property
    def save_action_calls(self) -> int:
        return sum(b.save_action_calls for b in self._buckets.values())

    @property
    def reload_calls(self) -> int:
        return sum(b.reload_calls for b in self._buckets.values())

    @property
    def total_rest_calls(self) -> int:
        return sum(b.total_rest_calls for b in self._buckets.values())

    @property
    def llm_roundtrips_saved(self) -> int:
        return sum(b.llm_roundtrips_saved for b in self._buckets.values())

    @property
    def actual_search_tokens_spent(self) -> int:
        return sum(b.actual_search_tokens_spent for b in self._buckets.values())

    @property
    def schema_overhead_saved_tokens(self) -> int:
        return sum(b.schema_overhead_saved_tokens for b in self._buckets.values())

    @property
    def roundtrip_overhead_saved_tokens(self) -> int:
        return sum(b.roundtrip_overhead_saved_tokens for b in self._buckets.values())

    def _persist(self, account_id: str, event: dict[str, Any]) -> None:
        clean = str(account_id or DEFAULT_ACCOUNT_ID).strip().lstrip("@").lower() or DEFAULT_ACCOUNT_ID
        event["account_id"] = clean
        bucket = self._bucket(clean)
        bucket.events.appendleft(event)
        self._global_events.appendleft(event)
        if self._storage is None:
            return
        self._storage.append_audit_event(event)
        self._storage.save_account_counters(clean, bucket.counters_dict())

    def tool_schema_size(self, registry: ToolRegistry, tool: Tool) -> tuple[int, int]:
        if not registry.spec_hash or tool.source == "custom":
            return estimate_tokens(tool.input_schema)
        generation = (registry.spec_hash, registry.upstream_signature)
        if self._schema_catalog != generation:
            self._schema_sizes.clear()
            self._schema_catalog = generation
        key = (tool.source, tool.name)
        if key not in self._schema_sizes:
            self._schema_sizes[key] = estimate_tokens(tool.input_schema)
        return self._schema_sizes[key]

    def catalog_comparison(
        self,
        registry: ToolRegistry,
        gateway_tools_schema: list[dict[str, Any]],
    ) -> dict[str, Any]:
        actions = registry.list_actions()
        base_tools = registry.list_upstream() + registry.list_openapi()
        key = (
            registry.spec_hash, registry.upstream_signature, tuple(tool.name for tool in base_tools),
            tuple(map(id, actions)), id(gateway_tools_schema),
        )
        if registry.spec_hash and key in self._catalog_sizes:
            self._catalog_sizes.move_to_end(key)
            return self._catalog_sizes[key][1].copy()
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
        comparison = {
            "catalog_tools_count": len(catalog_tools),
            "gateway_tools_count": len(gateway_tools_schema),
            "naive_bytes": naive_bytes,
            "naive_tokens": naive_tokens,
            "gateway_bytes": gw_bytes,
            "gateway_tokens": gw_tokens,
            "per_round_saved_tokens": per_round_saved,
            "per_round_saved_pct": per_round_pct,
        }
        if registry.spec_hash:
            # Keep key objects alive until eviction so an identity cannot be reused.
            self._catalog_sizes[key] = ((actions, gateway_tools_schema), comparison)
            if len(self._catalog_sizes) > 32:
                self._catalog_sizes.popitem(last=False)
        return comparison.copy()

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
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> None:
        clean = str(account_id or DEFAULT_ACCOUNT_ID).strip().lstrip("@").lower() or DEFAULT_ACCOUNT_ID
        bucket = self._bucket(clean)
        if mode == "code":
            bucket.search_code_calls += 1
        else:
            bucket.search_filter_calls += 1

        comp = self.catalog_comparison(registry.for_account(clean), gateway_tools_schema)
        ret_bytes, ret_tokens = estimate_tokens(returned_data if error is None else {"error": error})
        bucket.actual_search_tokens_spent += ret_tokens
        bucket.schema_overhead_saved_tokens += comp["per_round_saved_tokens"]

        self._persist(
            clean,
            {
                "id": f"evt_{uuid4().hex[:10]}",
                "timestamp": _utc_now_iso(),
                "account_id": clean,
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
            },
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
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> None:
        clean = str(account_id or DEFAULT_ACCOUNT_ID).strip().lstrip("@").lower() or DEFAULT_ACCOUNT_ID
        bucket = self._bucket(clean)
        bucket.execute_calls += 1
        bucket.total_rest_calls += rest_calls
        comp = self.catalog_comparison(registry.for_account(clean), gateway_tools_schema)
        roundtrips_saved = max(0, rest_calls - 1) if status == "ok" else 0
        bucket.llm_roundtrips_saved += roundtrips_saved
        bucket.schema_overhead_saved_tokens += comp["per_round_saved_tokens"]
        rt_saved_tokens = roundtrips_saved * comp["naive_tokens"]
        bucket.roundtrip_overhead_saved_tokens += rt_saved_tokens

        ret_bytes, ret_tokens = estimate_tokens(returned_data if error is None else {"error": error})
        tools_seq = [s.get("tool", "?") for s in plan_dict.get("steps", []) if isinstance(s, dict)]
        summary = " -> ".join(tools_seq)

        self._persist(
            clean,
            {
                "id": f"evt_{uuid4().hex[:10]}",
                "timestamp": _utc_now_iso(),
                "account_id": clean,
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
            },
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
        account_id: str = DEFAULT_ACCOUNT_ID,
    ) -> None:
        clean = str(account_id or DEFAULT_ACCOUNT_ID).strip().lstrip("@").lower() or DEFAULT_ACCOUNT_ID
        bucket = self._bucket(clean)
        bucket.save_action_calls += 1
        ret_bytes, ret_tokens = estimate_tokens(returned_data if error is None else {"error": error})
        self._persist(
            clean,
            {
                "id": f"evt_{uuid4().hex[:10]}",
                "timestamp": _utc_now_iso(),
                "account_id": clean,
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
            },
        )

    def record_reload(self, report: dict[str, Any], *, duration_ms: float, status: str, error: str | None = None) -> None:
        bucket = self._bucket(DEFAULT_ACCOUNT_ID)
        bucket.reload_calls += 1
        ret_bytes, ret_tokens = estimate_tokens(report if error is None else {"error": error})
        self._persist(
            DEFAULT_ACCOUNT_ID,
            {
                "id": f"evt_{uuid4().hex[:10]}",
                "timestamp": _utc_now_iso(),
                "account_id": DEFAULT_ACCOUNT_ID,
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
            },
        )

    def reset_account(self, account_id: str) -> None:
        clean = str(account_id or DEFAULT_ACCOUNT_ID).strip().lstrip("@").lower() or DEFAULT_ACCOUNT_ID
        self._buckets.pop(clean, None)
        remaining = [ev for ev in self._global_events if ev.get("account_id") != clean]
        self._global_events = deque(remaining, maxlen=self._max_events)
        if self._storage is not None:
            self._storage.delete_account_metrics(clean)

    def reset(self) -> None:
        self._buckets.clear()
        self._global_events.clear()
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

    def account_stats(
        self,
        account_id: str,
        registry: ToolRegistry,
        gateway_tools_schema: list[dict[str, Any]],
    ) -> dict[str, int]:
        snap = self.snapshot(registry, gateway_tools_schema, account_id=account_id)
        t = snap["totals"]
        return {
            "total_mcp_calls": t["total_mcp_calls"],
            "total_rest_calls": t["total_rest_calls"],
            "net_tokens_saved": t["net_tokens_saved"],
        }

    def snapshot(
        self,
        registry: ToolRegistry,
        gateway_tools_schema: list[dict[str, Any]],
        *,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        if account_id:
            clean = str(account_id).strip().lstrip("@").lower()
            comp = self.catalog_comparison(registry.for_account(clean), gateway_tools_schema)
            bucket = self._buckets.get(clean) or _AccountBucket(max_events=self._max_events)
            search_filter = bucket.search_filter_calls
            search_code = bucket.search_code_calls
            execute_calls = bucket.execute_calls
            save_action = bucket.save_action_calls
            reload_calls = bucket.reload_calls
            total_rest = bucket.total_rest_calls
            rt_saved = bucket.llm_roundtrips_saved
            search_spent = bucket.actual_search_tokens_spent
            schema_saved = bucket.schema_overhead_saved_tokens
            rt_tokens_saved = bucket.roundtrip_overhead_saved_tokens
            events = list(bucket.events)
        else:
            clean = None
            comp = self.catalog_comparison(registry, gateway_tools_schema)
            search_filter = self.search_filter_calls
            search_code = self.search_code_calls
            execute_calls = self.execute_calls
            save_action = self.save_action_calls
            reload_calls = self.reload_calls
            total_rest = self.total_rest_calls
            rt_saved = self.llm_roundtrips_saved
            search_spent = self.actual_search_tokens_spent
            schema_saved = self.schema_overhead_saved_tokens
            rt_tokens_saved = self.roundtrip_overhead_saved_tokens
            events = list(self._global_events)

        naive_session_tokens = total_rest * comp["naive_tokens"]
        gateway_rounds = search_filter + search_code + execute_calls
        gateway_session_tokens = gateway_rounds * comp["gateway_tokens"] + search_spent
        net_saved = max(0, naive_session_tokens - gateway_session_tokens)
        total_mcp_calls = gateway_rounds + save_action

        out: dict[str, Any] = {
            "comparison": comp,
            "totals": {
                "total_mcp_calls": total_mcp_calls,
                "search_filter_calls": search_filter,
                "search_code_calls": search_code,
                "execute_calls": execute_calls,
                "save_action_calls": save_action,
                "reload_calls": reload_calls,
                "total_rest_calls": total_rest,
                "llm_roundtrips_saved": rt_saved,
                "naive_session_tokens": naive_session_tokens,
                "gateway_session_tokens": gateway_session_tokens,
                "schema_overhead_saved_tokens": schema_saved,
                "roundtrip_overhead_saved_tokens": rt_tokens_saved,
                "actual_search_tokens_spent": search_spent,
                "net_tokens_saved": net_saved,
            },
            "formula_note": (
                "Токены считаются по BPE-модели (~4 латинских символа или ~2 кириллических на токен; групповая пунктуация JSON — 1 токен). "
                "Без шлюза (naive_session_tokens) на каждый из N REST-вызовов LLM отправляет весь tools/list (N × naive_tokens). "
                "Со шлюзом (gateway_session_tokens) LLM видит только 3 инструмента в каждом раунде search/execute + ответы search. "
                "Чистая экономия (net_tokens_saved) = naive_session_tokens − gateway_session_tokens."
            ),
            "events": events,
        }
        if clean is not None:
            out["account_id"] = clean
        return out
