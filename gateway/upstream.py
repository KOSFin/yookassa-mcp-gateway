"""Streamable HTTP bridge to an upstream MCP server (e.g., Official YooKassa MCP)."""

from __future__ import annotations

import json
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from pydantic import JsonValue

from gateway.compiler import Tool


class UpstreamMCPBridge:
    """Discovers and proxies tools from a remote Streamable HTTP MCP server."""

    def __init__(
        self,
        url: str,
        token: str = "",
        *,
        prefix: str = "",
        timeout_secs: float = 15.0,
    ) -> None:
        self.url = url.strip()
        self.token = token
        self.prefix = prefix
        self.timeout_secs = timeout_secs

    def _transport(self) -> StreamableHttpTransport:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        return StreamableHttpTransport(url=self.url, headers=headers)

    async def sync_tools(self) -> tuple[tuple[Tool, ...], dict[str, str]]:
        """Fetch remote MCP tool list and convert into local Tool definitions."""
        async with Client(self._transport(), timeout=self.timeout_secs) as client:
            remote_tools = await client.list_tools()

        tools: list[Tool] = []
        remote_names: dict[str, str] = {}
        for item in remote_tools:
            local_name = f"{self.prefix}{item.name}"
            description = item.description or f"Upstream MCP tool {item.name}"
            if item.name == "create_payment":
                description += (
                    " [54-ФЗ: не принимает поле receipt — для магазинов с онлайн-кассой "
                    "используйте yk_create_invoice (с cart и expires_at) или post_payments с body.receipt]"
                )
            schema = item.inputSchema or {"type": "object", "properties": {}}
            tools.append(
                Tool(
                    name=local_name,
                    description=description,
                    method="MCP",
                    path=self.url,
                    parameters=(),
                    has_body=False,
                    input_schema=dict(schema),
                    response_schema=None,
                    summary=description,
                    tags=("Official MCP",),
                    source="upstream_mcp",
                    operation_id_explicit=True,
                )
            )
            remote_names[local_name] = item.name
        return tuple(tools), remote_names

    async def call_tool(self, remote_name: str, arguments: dict[str, JsonValue]) -> JsonValue:
        """Invoke a tool on the upstream MCP server and return JSON-compatible data."""
        try:
            async with Client(self._transport(), timeout=self.timeout_secs) as client:
                result = await client.call_tool(remote_name, arguments, raise_on_error=False)
        except Exception as exc:
            raise ValueError(f"Upstream MCP request failed: {exc}") from None

        text_parts = [
            block.text for block in result.content if hasattr(block, "text") and isinstance(block.text, str)
        ]
        joined_text = "\n".join(text_parts).strip()

        if result.is_error:
            msg = joined_text or "Unknown tool error"
            if "receipt is missing or illegal" in msg.lower():
                raise ValueError(
                    "Upstream MCP error (54-ФЗ): этому магазину ЮKassa обязателен фискальный чек (`receipt`), "
                    "который инструмент `yk_create_payment` не принимает. Создайте счёт через `yk_create_invoice` "
                    "(передав `amount`, `cart` и `expires_at` в будущем ISO UTC) или используйте прямой REST-метод "
                    "`post_payments` с `body.receipt` и `body.confirmation`."
                )
            raise ValueError(f"Upstream MCP error: {msg}")

        if result.structured_content is not None:
            return result.structured_content
        if joined_text:
            try:
                parsed: Any = json.loads(joined_text)
                return parsed
            except ValueError:
                return joined_text
        return None
