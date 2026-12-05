"""Look up compiled OpenAPI tools, upstream MCP tools, and custom actions, and execute them safely."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from copy import copy
from dataclasses import replace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import uuid4

import httpx
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import JsonValue, ValidationError
from referencing import Registry

from gateway.actions import ACTION_NAME_RE, DEFAULT_ACCOUNT_ID, CustomAction
from gateway.compiler import PATH_PARAMETER, Tool
from gateway.executor import Plan, execute_plan

if TYPE_CHECKING:
    from gateway.upstream import UpstreamMCPBridge

LOCAL_SCHEMAS = Registry()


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

    def check(self, tool_name: str, arguments: dict[str, Any]) -> None:
        if self.window_secs <= 0:
            return
        now = time.monotonic()
        self._prune(now)
        key = self._fingerprint(tool_name, arguments)
        hit = self._recent.get(key)
        if hit is not None:
            _, prev_id = hit
            id_note = f" (предыдущий результат id={prev_id})" if prev_id else ""
            raise ValueError(
                f"Обнаружен повторный изменяющий вызов {tool_name} за последние {int(self.window_secs)}с"
                f"{id_note}. Чтобы избежать двойного списания/возврата, не дублируйте запрос; "
                "если это намеренно новая операция, передайте явный Idempotence-Key или измените параметры."
            )

    def record(self, tool_name: str, arguments: dict[str, Any], result: Any) -> None:
        if self.window_secs <= 0:
            return
        now = time.monotonic()
        self._prune(now)
        prev_id = ""
        if isinstance(result, dict) and isinstance(result.get("id"), (str, int)):
            prev_id = str(result["id"])
        if len(self._recent) >= self.max_entries:
            oldest_key = min(self._recent.items(), key=lambda item: item[1][0])[0]
            self._recent.pop(oldest_key, None)
        self._recent[self._fingerprint(tool_name, arguments)] = (now, prev_id)


def _truncate_response_payload(raw_bytes: bytes, max_bytes: int, response: httpx.Response) -> JsonValue:
    hint = "Ответ API превысил лимит размера — используйте параметры фильтрации/limit."
    try:
        payload = response.json()
    except ValueError:
        text = response.text
        return {
            "_truncated": True,
            "_hint": hint,
            "raw_bytes": len(raw_bytes),
            "preview": text[:4000],
        }

    if isinstance(payload, list):
        kept: list[Any] = []
        used = 128
        for item in payload:
            item_len = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 2
            if used + item_len > max_bytes and kept:
                break
            kept.append(item)
            used += item_len
        return {
            "_truncated": True,
            "_hint": hint,
            "total_items": len(payload),
            "items": kept,
        }

    if isinstance(payload, dict) and isinstance(payload.get("items"), list):
        orig_items = payload["items"]
        kept = []
        base_meta = {k: v for k, v in payload.items() if k != "items"}
        used = len(json.dumps(base_meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 160
        for item in orig_items:
            item_len = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 2
            if used + item_len > max_bytes and kept:
                break
            kept.append(item)
            used += item_len
        return {
            **base_meta,
            "_truncated": True,
            "_hint": hint,
            "total_items": len(orig_items),
            "items": kept,
        }

    preview_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))[:4000]
    return {
        "_truncated": True,
        "_hint": hint,
        "raw_bytes": len(raw_bytes),
        "preview": preview_text,
    }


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
        self._openapi_tools: dict[str, Tool] = {}
        self._upstream_tools: dict[str, Tool] = {}
        self._upstream_remote_names: dict[str, str] = {}
        self._upstream_bridge: UpstreamMCPBridge | None = None
        self._custom_actions: dict[tuple[str, str], CustomAction] = {}

    def replace(self, tools: tuple[Tool, ...]) -> None:
        """Atomically replace compiled OpenAPI tools while preserving upstream MCP tools and custom actions."""
        self._openapi_tools = {tool.name: tool for tool in tools}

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
            new_upstream[local_name] = tool
            new_remote[local_name] = remote_name
        self._upstream_tools = new_upstream
        self._upstream_remote_names = new_remote
        self._upstream_bridge = bridge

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

    def for_account(self, account_id: str) -> "ToolRegistry":
        """Return a shallow snapshot containing OpenAPI/upstream tools and only custom actions of `account_id`."""
        snap = self.snapshot()
        snap._custom_actions = {
            k: v
            for k, v in self._custom_actions.items()
            if v.account_id in {account_id, "*"}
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
        raise ValueError(f"Unknown tool: {name}")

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

        try:
            plan_obj = Plan.model_validate(action.plan, context={"input_keys": input_keys})
        except ValidationError as exc:
            raise ValueError(f"Invalid action plan: {exc}") from None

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
    ) -> JsonValue:
        tool = self.get(name)
        error = next(Draft202012Validator(tool.input_schema, registry=LOCAL_SCHEMAS).iter_errors(arguments), None)
        if error is not None:
            raise ValueError(
                f"Invalid arguments at {error.json_path} ({error.validator}): {error.message}. "
                f'Проверьте аргументы через search(names=["{name}"], include_schemas=True).'
            )

        if name in self._upstream_tools:
            if self._upstream_bridge is None:
                raise ValueError(f"Upstream MCP bridge is not configured for {name}")
            remote_name = self._upstream_remote_names.get(name, name)
            return await self._upstream_bridge.call_tool(remote_name, arguments)

        action = self._lookup_action(name)
        if action is not None:
            input_keys = set((action.input_schema.get("properties") or {}).keys())
            plan_obj = Plan.model_validate(action.plan, context={"input_keys": input_keys})
            return await execute_plan(
                plan_obj,
                self.for_account(action.account_id),
                action_inputs=arguments,
                _depth=_depth + 1,
                _call_budget=_call_budget,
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

        is_mutating = tool.method in MUTATING_METHODS
        if is_mutating and not explicit_idempotence:
            self._dup_guard.check(tool.name, arguments)

        path = PATH_PARAMETER.sub(lambda match: path_values[match[1]], tool.path)
        options: dict[str, Any] = {}
        if tool.has_body and "body" in arguments:
            if arguments["body"] is None:
                options = {"content": b"null", "headers": {**headers, "Content-Type": "application/json"}}
            else:
                options = {"json": arguments["body"], "headers": headers}
        elif headers:
            options = {"headers": headers}

        can_retry = tool.method in SAFE_RETRY_METHODS
        max_attempts = 1 + (len(_GET_RETRY_DELAYS) if can_retry else 0)
        response: httpx.Response | None = None

        for attempt in range(max_attempts):
            try:
                response = await self.http.request(
                    tool.method, self.base_url + path, params=query, follow_redirects=False, **options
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

            if can_retry and response.status_code in RETRYABLE_STATUSES and attempt < max_attempts - 1:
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
            parsed = _truncate_response_payload(response.content, self.max_response_bytes, response)
        else:
            try:
                parsed = response.json()
            except ValueError:
                parsed = response.text

        if is_mutating and not explicit_idempotence:
            self._dup_guard.record(tool.name, arguments, parsed)
        return parsed
