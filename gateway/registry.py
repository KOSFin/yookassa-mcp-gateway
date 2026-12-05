"""Look up compiled operations and invoke them against a fixed API base URL."""

from copy import copy
from typing import Any
from urllib.parse import quote

import httpx
from jsonschema import Draft202012Validator
from pydantic import JsonValue
from referencing import Registry

from gateway.compiler import PATH_PARAMETER, Tool

LOCAL_SCHEMAS = Registry()


def scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    raise ValueError("Expected a string, number or boolean HTTP parameter")


class ToolRegistry:
    def __init__(self, base_url: str, http: httpx.AsyncClient):
        url = httpx.URL(base_url)
        if url.scheme not in {"http", "https"} or not url.host or url.query or url.fragment or url.userinfo:
            raise ValueError("REST_BASE_URL must be an HTTP(S) base URL without credentials, query or fragment")
        self.base_url = str(url).rstrip("/")
        self.http = http
        self._catalog: dict[str, Tool] = {}

    def replace(self, tools: tuple[Tool, ...]) -> None:
        self._catalog = {tool.name: tool for tool in tools}

    def snapshot(self) -> "ToolRegistry":
        return copy(self)

    def list(self) -> tuple[Tool, ...]:
        return tuple(self._catalog.values())

    def get(self, name: str) -> Tool:
        try:
            return self._catalog[name]
        except KeyError:
            raise ValueError(f"Unknown tool: {name}") from None

    async def call(self, name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        tool = self.get(name)
        error = next(Draft202012Validator(tool.input_schema, registry=LOCAL_SCHEMAS).iter_errors(arguments), None)
        if error is not None:
            raise ValueError(f"Invalid arguments at {error.json_path}: {error.validator}")

        path_values = {}
        query = []
        for parameter in tool.parameters:
            if parameter.argument not in arguments:
                continue
            value = arguments[parameter.argument]
            if parameter.location == "path":
                segment = scalar(value)
                if segment in {"", ".", ".."} or "/" in segment or chr(92) in segment:
                    raise ValueError(f"Invalid path segment for {parameter.name}")
                path_values[parameter.name] = quote(segment, safe="")
            elif isinstance(value, list):
                items = [scalar(item) for item in value]
                if parameter.explode:
                    query.extend((parameter.name, item) for item in items)
                else:
                    query.append((parameter.name, ",".join(items)))
            else:
                query.append((parameter.name, scalar(value)))

        path = PATH_PARAMETER.sub(lambda match: path_values[match[1]], tool.path)
        options = {}
        if tool.has_body and "body" in arguments:
            if arguments["body"] is None:
                options = {"content": b"null", "headers": {"Content-Type": "application/json"}}
            else:
                options = {"json": arguments["body"]}
        try:
            response = await self.http.request(
                tool.method, self.base_url + path, params=query, follow_redirects=False, **options
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise ValueError(f"REST API returned HTTP {exc.response.status_code}") from None
        except httpx.RequestError:
            raise ValueError("REST API request failed") from None
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            return response.text
