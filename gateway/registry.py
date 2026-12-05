"""Look up compiled OpenAPI tools, upstream MCP tools, and custom actions, and execute them safely."""

from __future__ import annotations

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

from gateway.actions import ACTION_NAME_RE, CustomAction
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


def _extract_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        text = response.text.strip()
        return text[:200] if text else ""
    if isinstance(payload, dict):
        for key in ("detail", "description", "message", "error"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:200]
    return ""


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
    ):
        url = httpx.URL(base_url)
        if url.scheme not in {"http", "https"} or not url.host or url.query or url.fragment or url.userinfo:
            raise ValueError("REST_BASE_URL must be an HTTP(S) base URL without credentials, query or fragment")
        self.base_url = str(url).rstrip("/")
        self.http = http
        self._default_headers = dict(default_headers or {})
        self._openapi_tools: dict[str, Tool] = {}
        self._upstream_tools: dict[str, Tool] = {}
        self._upstream_remote_names: dict[str, str] = {}
        self._upstream_bridge: UpstreamMCPBridge | None = None
        self._custom_actions: dict[str, CustomAction] = {}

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

    def list_actions(self) -> tuple[CustomAction, ...]:
        return tuple(self._custom_actions.values())

    def get(self, name: str) -> Tool:
        if name in self._upstream_tools:
            return self._upstream_tools[name]
        if name in self._openapi_tools:
            return self._openapi_tools[name]
        if name in self._custom_actions:
            return _action_as_tool(self._custom_actions[name])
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

        known_tools = set(self._openapi_tools) | set(self._upstream_tools) | set(self._custom_actions)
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
                if s.tool in self._custom_actions or s.tool == action.name
            }
            for name, act in self._custom_actions.items()
        }
        adj[action.name] = {
            s.tool for s in plan_obj.steps if s.tool in self._custom_actions or s.tool == action.name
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

        self._custom_actions[action.name] = action
        return _action_as_tool(action)

    def remove_action(self, name: str) -> bool:
        return self._custom_actions.pop(name, None) is not None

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
            raise ValueError(f"Invalid arguments at {error.json_path}: {error.validator}")

        if name in self._upstream_tools:
            if self._upstream_bridge is None:
                raise ValueError(f"Upstream MCP bridge is not configured for {name}")
            remote_name = self._upstream_remote_names.get(name, name)
            return await self._upstream_bridge.call_tool(remote_name, arguments)

        if name in self._custom_actions:
            action = self._custom_actions[name]
            input_keys = set((action.input_schema.get("properties") or {}).keys())
            plan_obj = Plan.model_validate(action.plan, context={"input_keys": input_keys})
            return await execute_plan(
                plan_obj,
                self,
                action_inputs=arguments,
                _depth=_depth + 1,
                _call_budget=_call_budget,
            )

        path_values: dict[str, str] = {}
        query: list[tuple[str, str]] = []
        headers: dict[str, str] = {}

        for parameter in tool.parameters:
            if parameter.location == "header":
                if parameter.argument in arguments:
                    header_val = scalar(arguments[parameter.argument])
                    if "\r" in header_val or "\n" in header_val:
                        raise ValueError(f"Invalid newline in header {parameter.name}")
                    headers[parameter.name] = header_val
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

        path = PATH_PARAMETER.sub(lambda match: path_values[match[1]], tool.path)
        options: dict[str, Any] = {}
        if tool.has_body and "body" in arguments:
            if arguments["body"] is None:
                options = {"content": b"null", "headers": {**headers, "Content-Type": "application/json"}}
            else:
                options = {"json": arguments["body"], "headers": headers}
        elif headers:
            options = {"headers": headers}

        try:
            response = await self.http.request(
                tool.method, self.base_url + path, params=query, follow_redirects=False, **options
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = _extract_error_detail(exc.response)
            msg = f"REST API returned HTTP {exc.response.status_code}"
            if detail:
                msg = f"{msg}: {detail}"
            raise ValueError(msg) from None
        except httpx.RequestError:
            raise ValueError("REST API request failed") from None

        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return response.text
