"""Look up compiled OpenAPI tools, upstream MCP tools, and custom actions, and execute them safely."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from contextlib import contextmanager, nullcontext
from copy import copy
from dataclasses import replace
from threading import Lock
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import quote
from uuid import uuid4

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import JsonValue
from referencing import Registry

from gateway.actions import ACTION_NAME_RE, DEFAULT_ACCOUNT_ID, CustomAction
from gateway.compiler import PATH_PARAMETER, Tool
from gateway.executor import Plan, execute_plan, validate_plan
from gateway.policy import is_read_only_tool

if TYPE_CHECKING:
    from gateway.upstream import UpstreamMCPBridge

OFFICIAL_MCP_OPERATIONS = {
    ("POST", "/payments"): "create_payment",
    ("GET", "/payments"): "get_payments",
    ("GET", "/payments/{payment_id}"): "get_payment",
    ("POST", "/refunds"): "create_refund",
    ("GET", "/refunds"): "get_refunds",
    ("GET", "/refunds/{refund_id}"): "get_refund",
    ("GET", "/receipts"): "get_receipts",
    ("POST", "/invoices"): "create_invoice",
    ("GET", "/invoices/{invoice_id}"): "get_invoice",
}

_MCP_LIST_ALIASES = {
    "get_payments": "get_payments_list",
    "get_payments_list": "get_payments",
    "get_refunds": "get_refunds_list",
    "get_refunds_list": "get_refunds",
}

LOCAL_SCHEMAS = Registry()

MAX_QUERY_CHARS = 200
_SEARCH_SYNONYMS = {
    "payment": ("платёж", "платеж", "оплат"),
    "refund": ("возврат",),
    "receipt": ("чек", "фискал", "54-фз"),
    "invoice": ("счёт", "счет", "инвойс"),
    "me": ("магазин", "настройк", "аккаунт"),
    "webhook": ("вебхук", "уведомл"),
    "deal": ("сделк",),
    "payout": ("выплат",),
    "cancel": ("отмен",),
    "capture": ("подтвержд", "списан"),
    "payment_method": ("автоплат", "карт"),
    "list": ("список",),
    "create": ("созда", "сделать", "оформ"),
}


def _search_terms(query: str) -> set[tuple[str, str]]:
    return {
        (token, next((term for term, roots in _SEARCH_SYNONYMS.items() if token.startswith(roots)), token))
        for token in re.findall(r"\w+(?:-\w+)*", query.casefold())
        if len(token) >= 2
    }


def _search_score(tool: Tool, terms: set[tuple[str, str]]) -> tuple[int, int, bool, bool]:
    identity = f"{tool.name} {tool.path}".casefold()
    prose = f"{tool.summary} {tool.description}".casefold()
    identity_words = re.split(r"[^a-z0-9]+", identity)
    identity_matches = {
        token for token, alias in terms
        if token in identity or (alias in identity_words if alias == "me" else alias in identity)
    }
    prose_matches = {
        token for token, alias in terms if token in prose or (alias != "me" and alias in prose)
    }
    wants_list = any(alias == "list" for _, alias in terms)
    return (
        len(identity_matches | prose_matches),
        len(identity_matches),
        wants_list and is_read_only_tool(tool) and tool.name.endswith("s"),
        tool.source == "upstream_mcp",
    )


def scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    raise ValueError("Expected a string, number or boolean HTTP parameter")


SAFE_RETRY_METHODS = frozenset({"GET", "HEAD"})
MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
RETRYABLE_STATUSES = frozenset({502, 503, 504})
_GET_RETRY_DELAYS = (0.15, 0.35)


def format_rest_error(tool_name: str, status_code: int, response: httpx.Response) -> str:
    """Format upstream HTTP error with concrete next-step guidance for LLM agents."""
    detail = ""
    code = ""
    parameter = ""
    try:
        payload = response.json()
    except ValueError:
        text = response.text.strip()
        detail = text[:200] if text else ""
        payload = None

    if isinstance(payload, dict):
        for key in ("description", "detail", "message", "error"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                detail = val.strip()[:200]
                break
        if isinstance(payload.get("code"), str):
            code = payload["code"].strip().lower()
        if isinstance(payload.get("parameter"), str):
            parameter = payload["parameter"].strip()[:80]

    base = f"REST API returned HTTP {status_code}"
    if detail:
        base = f"{base}: {detail}"
    if parameter:
        base = f"{base} [parameter={parameter}]"

    if code == "insufficient_funds" or status_code == 409:
        hint = "Конфликт состояния или недостаточно средств — проверьте текущий статус/баланс перед повторным действием."
    elif status_code in (400, 422):
        hint = f'Проверьте схему через search(names=["{tool_name}"], include_schemas=True) и исправьте параметры.'
    elif status_code == 401:
        hint = "Ошибка авторизации шлюза в API — не повторяйте запрос, сообщите продавцу проверить учётные данные."
    elif status_code == 403:
        hint = "Доступ запрещён для текущего магазина/ключа — не повторяйте запрос, уточните права у продавца."
    elif status_code == 404:
        hint = "Ресурс не найден — проверьте корректность ID через GET/list операцию перед повтором."
    elif status_code == 429:
        hint = "Превышен лимит запросов API — сделайте паузу и не отправляйте частые повторы."
    elif status_code >= 500:
        hint = "Временная ошибка внешнего API — можно безопасно повторить чтение или сообщить пользователю."
    else:
        hint = "Проверьте параметры вызова и документацию метода."

    return f"{base} — {hint}"


class DuplicateGuard:
    """Prevents accidental duplicate mutating calls (e.g. LLM retry loops) within a time window."""

    def __init__(self, window_secs: float = 0.0, max_entries: int = 256) -> None:
        self.window_secs = max(0.0, float(window_secs))
        self.max_entries = max_entries
        self._recent: dict[str, tuple[float, str]] = {}
        self._in_flight: set[str] = set()
        self._lock = Lock()

    @staticmethod
    def _fingerprint(tool_name: str, arguments: dict[str, Any]) -> str:
        canonical = json.dumps(
            {"tool": tool_name, "arguments": arguments},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _prune(self, now: float) -> None:
        if self.window_secs <= 0:
            self._recent.clear()
            return
        cutoff = now - self.window_secs
        expired = [k for k, (ts, _) in self._recent.items() if ts < cutoff]
        for k in expired:
            self._recent.pop(k, None)

    @contextmanager
    def reserve(self, tool_name: str, arguments: dict[str, Any], *, remember: bool = True):
        key = self._fingerprint(tool_name, arguments)
        with self._lock:
            self._prune(time.monotonic())
            hit = self._recent.get(key)
            if key in self._in_flight or (remember and hit is not None):
                prev_id = hit[1] if hit else ""
                id_note = f" (предыдущий результат id={prev_id})" if prev_id else ""
                raise ValueError(f"Обнаружен повторный изменяющий вызов {tool_name}{id_note}.")
            self._in_flight.add(key)

        def record(result: Any) -> None:
            if not remember or self.window_secs <= 0:
                return
            prev_id = ""
            if isinstance(result, dict) and isinstance(result.get("id"), (str, int)):
                prev_id = str(result["id"])
            with self._lock:
                now = time.monotonic()
                self._prune(now)
                if len(self._recent) >= self.max_entries:
                    oldest_key = min(self._recent, key=lambda item: self._recent[item][0])
                    self._recent.pop(oldest_key)
                self._recent[key] = (now, prev_id)

        try:
            yield record
        finally:
            with self._lock:
                self._in_flight.remove(key)


def _truncate_response_payload(
    raw_bytes: bytes, max_bytes: int, *, payload: JsonValue = None,
) -> JsonValue:
    if len(raw_bytes) <= max_bytes:
        return payload
    hint = "Ответ API превысил лимит размера — используйте параметры фильтрации/limit."
    items = payload.get("items") if isinstance(payload, dict) else payload
    if isinstance(items, list):
        kept: list[JsonValue] = []
        output = {"_truncated": True, "_hint": hint, "total_items": len(items), "items": kept}
        # Allow room for whitespace added by JSON encoders.
        used = len(json.dumps(output, ensure_ascii=False).encode("utf-8")) + 16
        if isinstance(payload, dict):
            for key, value in payload.items():
                if key == "items" or key in output:
                    continue
                size = len(json.dumps({key: value}, ensure_ascii=False).encode("utf-8")) + 2
                if used + size <= max_bytes:
                    output[key] = value
                    used += size
        for item in items:
            size = len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 2
            if used + size > max_bytes:
                break
            kept.append(item)
            used += size
        return output

    # Escaping quotes, slashes and control characters can expand the preview.
    preview = raw_bytes[: max(0, (max_bytes - 256) // 6)].decode("utf-8", errors="ignore")
    return {"_truncated": True, "_hint": hint, "raw_bytes": len(raw_bytes), "preview": preview}


def _action_as_tool(action: CustomAction) -> Tool:
    return Tool(
        name=action.name,
        description=action.description,
        method="ACTION",
        path=f"custom://{action.name}",
        parameters=(),
        has_body=False,
        input_schema=action.input_schema,
        response_schema=None,
        summary=action.description,
        tags=action.tags,
        source="custom",
        operation_id_explicit=True,
    )


class ToolRegistry:
    def __init__(
        self,
        base_url: str,
        http: httpx.AsyncClient,
        default_headers: dict[str, str] | None = None,
        *,
        dedup_window_secs: float = 0.0,
        max_response_bytes: int = 262144,
    ):
        url = httpx.URL(base_url)
        if url.scheme not in {"http", "https"} or not url.host or url.query or url.fragment or url.userinfo:
            raise ValueError("REST_BASE_URL must be an HTTP(S) base URL without credentials, query or fragment")
        self.base_url = str(url).rstrip("/")
        self.http = http
        self._default_headers = dict(default_headers or {})
        self.max_response_bytes = max(4096, int(max_response_bytes))
        self._dup_guard = DuplicateGuard(dedup_window_secs)
        self.spec_hash: str | None = None
        self.upstream_signature = ""
        self._openapi_tools: dict[str, Tool] = {}
        self._upstream_tools: dict[str, Tool] = {}
        self._upstream_remote_names: dict[str, str] = {}
        self._upstream_bridge: UpstreamMCPBridge | None = None
        self._custom_actions: dict[tuple[str, str], CustomAction] = {}

    def replace(self, tools: tuple[Tool, ...], *, spec_hash: str | None = None) -> None:
        """Atomically replace compiled OpenAPI tools while preserving upstream MCP tools and custom actions."""
        self._openapi_tools = {tool.name: tool for tool in tools}
        self.spec_hash = spec_hash

    def replace_upstream(
        self,
        tools: tuple[Tool, ...],
        remote_names: dict[str, str],
        bridge: UpstreamMCPBridge | None,
    ) -> None:
        """Atomically replace upstream MCP tools, prefixing any name that collides with OpenAPI."""
        new_upstream: dict[str, Tool] = {}
        new_remote: dict[str, str] = {}
        for tool in tools:
            local_name = tool.name
            remote_name = remote_names.get(tool.name, tool.name)
            if local_name in self._openapi_tools or local_name in new_upstream:
                local_name = f"mcp_{local_name}"
                while local_name in self._openapi_tools or local_name in new_upstream:
                    local_name = f"mcp_{local_name}"
                tool = replace(tool, name=local_name)
            new_upstream[local_name] = replace(tool, upstream_name=remote_name)
            new_remote[local_name] = remote_name
        self._upstream_tools = new_upstream
        self._upstream_remote_names = new_remote
        self._upstream_bridge = bridge
        payload = [(t.name, new_remote[t.name], t.description, t.input_schema) for t in new_upstream.values()]
        self.upstream_signature = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

    def snapshot(self) -> "ToolRegistry":
        snap = copy(self)
        snap._openapi_tools = dict(self._openapi_tools)
        snap._upstream_tools = dict(self._upstream_tools)
        snap._upstream_remote_names = dict(self._upstream_remote_names)
        snap._custom_actions = dict(self._custom_actions)
        return snap

    def filtered(self, predicate) -> "ToolRegistry":
        """Return a shallow snapshot containing only tools matching `predicate(tool)`."""
        snap = self.snapshot()
        snap._upstream_tools = {k: v for k, v in self._upstream_tools.items() if predicate(v)}
        snap._upstream_remote_names = {
            k: v for k, v in self._upstream_remote_names.items() if k in snap._upstream_tools
        }
        snap._openapi_tools = {k: v for k, v in self._openapi_tools.items() if predicate(v)}
        snap._custom_actions = {
            k: v for k, v in self._custom_actions.items() if predicate(_action_as_tool(v))
        }
        return snap

    def for_account(self, account_id: str, *, include_shared: bool = True) -> "ToolRegistry":
        """Return a snapshot containing OpenAPI/MCP tools, account actions, and optionally shared actions."""
        snap = self.snapshot()
        snap._custom_actions = {
            k: v
            for k, v in self._custom_actions.items()
            if v.account_id == account_id or (include_shared and v.account_id == "*")
        }
        return snap

    def _lookup_action(self, name: str) -> CustomAction | None:
        if (DEFAULT_ACCOUNT_ID, name) in self._custom_actions:
            return self._custom_actions[(DEFAULT_ACCOUNT_ID, name)]
        for (_, act_name), act in self._custom_actions.items():
            if act_name == name:
                return act
        return None

    def list(self) -> tuple[Tool, ...]:
        return (
            tuple(self._upstream_tools.values())
            + tuple(self._openapi_tools.values())
            + tuple(_action_as_tool(action) for action in self._custom_actions.values())
        )

    def list_openapi(self) -> tuple[Tool, ...]:
        return tuple(self._openapi_tools.values())

    def list_upstream(self) -> tuple[Tool, ...]:
        return tuple(self._upstream_tools.values())

    def list_actions(self, account_id: str | None = None) -> tuple[CustomAction, ...]:
        if account_id is None:
            return tuple(self._custom_actions.values())
        return tuple(
            act for act in self._custom_actions.values() if act.account_id in {account_id, "*"}
        )

    def get(self, name: str) -> Tool:
        if name in self._upstream_tools:
            return self._upstream_tools[name]
        if name in self._openapi_tools:
            return self._openapi_tools[name]
        act = self._lookup_action(name)
        if act is not None:
            return _action_as_tool(act)
        raise ValueError(
            f"Unknown tool: {name}. Call search(query='...') first to discover exact tool names "
            "(Official MCP tools use the 'yk_' prefix)."
        )

    def register_action(self, action: CustomAction) -> Tool:
        if not ACTION_NAME_RE.fullmatch(action.name):
            raise ValueError(f"Invalid action name: {action.name}")
        if action.name in self._openapi_tools or action.name in self._upstream_tools:
            raise ValueError(f"Cannot overwrite OpenAPI or upstream MCP tool: {action.name}")
        if not isinstance(action.input_schema, dict) or action.input_schema.get("type") != "object":
            raise ValueError('Action input_schema must be a JSON Schema object with "type": "object"')
        try:
            Draft202012Validator.check_schema(action.input_schema)
        except SchemaError as exc:
            raise ValueError(f"Invalid input_schema: {exc.message}") from None

        props = action.input_schema.get("properties", {})
        if not isinstance(props, dict):
            raise ValueError("Action input_schema.properties must be an object")
        input_keys = set(props.keys())

        plan_obj = validate_plan(action.plan, context={"input_keys": input_keys})

        account_actions = {
            act.name: act
            for act in self._custom_actions.values()
            if act.account_id in {action.account_id, "*"}
        }
        known_tools = set(self._openapi_tools) | set(self._upstream_tools) | set(account_actions)
        for step in plan_obj.steps:
            if step.tool == action.name:
                raise ValueError(f"Action {action.name} cannot call itself")
            if step.tool not in known_tools:
                raise ValueError(f"Action step references unknown tool: {step.tool}")

        adj: dict[str, set[str]] = {
            name: {
                s.tool
                for s in Plan.model_validate(
                    act.plan,
                    context={"input_keys": set((act.input_schema.get("properties") or {}).keys())},
                ).steps
                if s.tool in account_actions or s.tool == action.name
            }
            for name, act in account_actions.items()
        }
        adj[action.name] = {
            s.tool for s in plan_obj.steps if s.tool in account_actions or s.tool == action.name
        }

        visiting: set[str] = set()
        visited: set[str] = set()

        def dfs(node: str) -> None:
            if node in visited:
                return
            if node in visiting:
                raise ValueError("Circular custom action dependency detected")
            visiting.add(node)
            for dep in adj.get(node, ()):
                dfs(dep)
            visiting.remove(node)
            visited.add(node)

        dfs(action.name)

        self._custom_actions[(action.account_id, action.name)] = action
        return _action_as_tool(action)

    def remove_action(self, name: str, account_id: str | None = None) -> bool:
        if account_id is not None:
            return self._custom_actions.pop((account_id, name), None) is not None
        keys = [k for k in self._custom_actions if k[1] == name]
        for k in keys:
            self._custom_actions.pop(k, None)
        return bool(keys)

    def remove_actions_for_account(self, account_id: str) -> int:
        keys = [k for k, v in self._custom_actions.items() if v.account_id == account_id]
        for k in keys:
            self._custom_actions.pop(k, None)
        return len(keys)

    def clear_actions(self) -> int:
        count = len(self._custom_actions)
        self._custom_actions.clear()
        return count

    def upstream_tool_name(self, remote_name: str) -> str | None:
        requested = remote_name.removeprefix("yk_")
        for candidate in (requested, _MCP_LIST_ALIASES.get(requested)):
            if candidate is None:
                continue
            for name, remote in self._upstream_remote_names.items():
                if remote.removeprefix("yk_") == candidate:
                    return name
        return None

    def official_mcp_coverage(self, tool: Tool) -> dict[str, JsonValue]:
        if tool.source != "openapi":
            return {}
        remote = OFFICIAL_MCP_OPERATIONS.get((tool.method, tool.path))
        name = self.upstream_tool_name(remote) if remote else None
        return {"covered_by_official_mcp": True, "official_mcp_tool": name} if name else {}

    def search_tools(
        self,
        *,
        query: str | None = None,
        names: list[str] | None = None,
        tag: str | None = None,
        method: str | None = None,
    ) -> list[Tool]:
        if query is not None and not isinstance(query, str):
            raise ValueError("Search query must be a string")
        if query and len(query) > MAX_QUERY_CHARS:
            raise ValueError(f"Search query exceeds {MAX_QUERY_CHARS} characters")
        wanted_names = set(names) if names is not None else None
        wanted_tag = tag.lower() if tag else None
        wanted_method = method.upper() if method else None
        candidates = [
            tool for tool in self.list()
            if (wanted_names is None or tool.name in wanted_names)
            and (wanted_method is None or tool.method.upper() == wanted_method)
            and (wanted_tag is None or any(wanted_tag in value.lower() for value in tool.tags))
        ]
        if not query:
            return candidates
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(query), re.IGNORECASE)
        matches = [
            tool for tool in candidates
            if pattern.search(tool.name)
            or pattern.search(
                f"{tool.name} {tool.method} {tool.path} {' '.join(tool.tags)} "
                f"{tool.summary} {tool.description}"
            )
            or (
                (official_name := self.official_mcp_coverage(tool).get("official_mcp_tool"))
                and pattern.search(str(official_name))
            )
        ]
        if matches or len(query.split()) < 2 or any(char in query for char in r"\.^$*+?{}[]|()"):
            return matches

        terms = _search_terms(query)
        scored = [(_search_score(tool, terms), tool) for tool in candidates]
        scored.sort(key=lambda item: item[0], reverse=True)
        return [tool for score, tool in scored if score[0]]

    def catalog_summary(self) -> list[dict[str, Any]]:
        return [
            {
                "name": tool.name,
                "method": tool.method,
                "path": tool.path,
                "tags": list(tool.tags),
                "summary": tool.summary or tool.description,
                "required_args": list(tool.input_schema.get("required", [])),
                "source": tool.source,
                **self.official_mcp_coverage(tool),
            }
            for tool in self.list()
        ]

    async def call(
        self,
        name: str,
        arguments: dict[str, JsonValue],
        *,
        _depth: int = 0,
        _call_budget: list[int] | None = None,
        _before_call: Callable[[Tool, dict[str, JsonValue]], None] | None = None,
    ) -> JsonValue:
        tool = self.get(name)
        error = next(Draft202012Validator(tool.input_schema, registry=LOCAL_SCHEMAS).iter_errors(arguments), None)
        if error is not None:
            raise ValueError(
                f"Invalid arguments at {error.json_path} ({error.validator}): {error.message}. "
                f'Проверьте аргументы через search(names=["{name}"], include_schemas=True).'
            )

        if _before_call is not None:
            _before_call(tool, arguments)

        if name in self._upstream_tools:
            if self._upstream_bridge is None:
                raise ValueError(f"Upstream MCP bridge is not configured for {name}")
            remote_name = self._upstream_remote_names.get(name, name)
            reservation = (
                nullcontext() if is_read_only_tool(tool) else self._dup_guard.reserve(tool.name, arguments)
            )
            with reservation as record:
                result = await self._upstream_bridge.call_tool(remote_name, arguments)
                if record is not None:
                    record(result)
            raw = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            return _truncate_response_payload(raw, self.max_response_bytes, payload=result)

        action = self._lookup_action(name)
        if action is not None:
            input_keys = set((action.input_schema.get("properties") or {}).keys())
            plan_obj = validate_plan(action.plan, context={"input_keys": input_keys})
            return await execute_plan(
                plan_obj,
                self if action.account_id == "*" else self.for_account(action.account_id),
                action_inputs=arguments,
                _depth=_depth + 1,
                _call_budget=_call_budget,
                _before_call=_before_call,
            )

        path_values: dict[str, str] = {}
        query: list[tuple[str, str]] = []
        headers: dict[str, str] = {}
        explicit_idempotence = False

        for parameter in tool.parameters:
            if parameter.location == "header":
                if parameter.argument in arguments:
                    header_val = scalar(arguments[parameter.argument])
                    if "\r" in header_val or "\n" in header_val:
                        raise ValueError(f"Invalid newline in header {parameter.name}")
                    headers[parameter.name] = header_val
                    if parameter.auto_idempotence:
                        explicit_idempotence = True
                elif parameter.auto_idempotence:
                    headers[parameter.name] = str(uuid4())
                continue

            if parameter.argument not in arguments:
                continue
            value = arguments[parameter.argument]

            if parameter.location == "path":
                segment = scalar(value)
                if segment in {"", ".", ".."} or "/" in segment or chr(92) in segment:
                    raise ValueError(f"Invalid path segment for {parameter.name}")
                path_values[parameter.name] = quote(segment, safe="")
            elif parameter.style == "deepObject":
                if not isinstance(value, dict):
                    raise ValueError(f"Expected object for deepObject parameter {parameter.name}")
                for key, item in value.items():
                    query.append((f"{parameter.name}[{key}]", scalar(item)))
            elif isinstance(value, list):
                items = [scalar(item) for item in value]
                if parameter.explode:
                    query.extend((parameter.name, item) for item in items)
                else:
                    query.append((parameter.name, ",".join(items)))
            else:
                query.append((parameter.name, scalar(value)))

        # Default headers (e.g. Authorization) are applied last so tool arguments cannot override them.
        headers.update(self._default_headers)
        headers["Accept-Encoding"] = "identity"

        is_mutating = tool.method in MUTATING_METHODS

        path = PATH_PARAMETER.sub(lambda match: path_values[match[1]], tool.path)
        options: dict[str, Any] = {}
        if tool.has_body and "body" in arguments:
            if arguments["body"] is None:
                options = {"content": b"null", "headers": {**headers, "Content-Type": "application/json"}}
            else:
                options = {"json": arguments["body"], "headers": headers}
        else:
            options = {"headers": headers}

        can_retry = tool.method in SAFE_RETRY_METHODS
        max_attempts = 1 + (len(_GET_RETRY_DELAYS) if can_retry else 0)
        read_limit = self.max_response_bytes + 1
        response: httpx.Response | None = None

        reservation = (
            self._dup_guard.reserve(tool.name, arguments, remember=not explicit_idempotence)
            if is_mutating else nullcontext()
        )
        with reservation as record:
            for attempt in range(max_attempts):
                try:
                    async with self.http.stream(
                        tool.method, self.base_url + path, params=query, follow_redirects=False, **options
                    ) as upstream:
                        retry_status = (
                            can_retry and upstream.status_code in RETRYABLE_STATUSES and attempt < max_attempts - 1
                        )
                        if not retry_status:
                            body = bytearray()
                            if upstream.is_stream_consumed:
                                body.extend(upstream.content[:read_limit])
                            else:
                                # Identity encoding keeps a wire chunk from expanding before the byte cap.
                                if upstream.headers.get("content-encoding", "identity").lower() != "identity":
                                    raise ValueError("REST API returned an unsupported content encoding")
                                async for chunk in upstream.aiter_raw():
                                    body.extend(chunk[:read_limit - len(body)])
                                    if len(body) == read_limit:
                                        break
                            response = httpx.Response(
                                upstream.status_code, request=upstream.request,
                                default_encoding=upstream.encoding or "utf-8",
                                content=bytes(body),
                            )
                except (httpx.ConnectError, httpx.ReadTimeout) as exc:
                    if can_retry and attempt < max_attempts - 1:
                        await asyncio.sleep(_GET_RETRY_DELAYS[attempt])
                        continue
                    raise ValueError(
                        f"Внешний API недоступен или превышен таймаут ({exc.__class__.__name__}) — повторите позже."
                    ) from None
                except httpx.RequestError:
                    raise ValueError("REST API request failed — проверьте доступность REST_BASE_URL.") from None

                if retry_status:
                    await asyncio.sleep(_GET_RETRY_DELAYS[attempt])
                    continue
                break

            assert response is not None
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise ValueError(format_rest_error(tool.name, exc.response.status_code, exc.response)) from None

            if not response.content:
                parsed: JsonValue = None
            elif len(response.content) > self.max_response_bytes:
                parsed = _truncate_response_payload(response.content, self.max_response_bytes)
            else:
                try:
                    parsed = response.json()
                except ValueError:
                    parsed = response.text
            if record is not None:
                record(parsed)
        return parsed
