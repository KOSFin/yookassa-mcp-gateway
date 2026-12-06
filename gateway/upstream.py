"""Streamable HTTP bridge to an upstream MCP server (e.g., Official YooKassa MCP)."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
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
        self._client: Client | None = None
        self._lock = asyncio.Lock()

    async def close(self) -> None:
        async with self._lock:
            await self._disconnect()

    async def _disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.__aexit__(None, None, None)

    @asynccontextmanager
    async def _session(self):
        # Serialize exchanges so a reconnect cannot close another caller's session.
        async with self._lock:
            try:
                if self._client is None:
                    client = Client(self._transport(), timeout=self.timeout_secs)
                    self._client = await client.__aenter__()
                yield self._client
            except (Exception, asyncio.CancelledError):
                await self._disconnect()
                raise

    def _transport(self) -> StreamableHttpTransport:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        return StreamableHttpTransport(url=self.url, headers=headers)

    async def sync_tools(self) -> tuple[tuple[Tool, ...], dict[str, str]]:
        """Fetch remote MCP tool list and convert into local Tool definitions."""
        async with self._session() as client:
            remote_tools = await client.list_tools()

        tools: list[Tool] = []
        remote_names: dict[str, str] = {}
        for item in remote_tools:
            local_name = f"{self.prefix}{item.name}"
            description = item.description or f"Upstream MCP tool {item.name}"
            schema = item.inputSchema or {"type": "object", "properties": {}}
            if item.name == "create_payment" and "receipt" not in schema.get("properties", {}):
                description += (
                    " [54-ФЗ: схема не принимает receipt. Для платежа с чеком "
                    "используйте REST post_payments с body.receipt.]"
                )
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
        hint = (
            "Inspect exact input schema via search(names=[...], include_schemas=True); "
            "do not blindly retry mutating operations."
        )
        try:
            async with self._session() as client:
                result = await client.call_tool(remote_name, arguments, raise_on_error=False)
        except Exception as exc:
            # The outcome of a mutation may be unknown after a transport failure.
            # Reconnect on the next call without replaying this request.
            raise ValueError(f"Upstream MCP request failed ({type(exc).__name__}). {hint}") from None

        text_parts = [
            block.text for block in result.content if hasattr(block, "text") and isinstance(block.text, str)
        ]
        joined_text = "\n".join(text_parts).strip()

        if result.is_error:
            msg = joined_text or "Unknown tool error"
            raise ValueError(f"Upstream MCP error: {msg}. {hint}")

        if result.structured_content is not None:
            return result.structured_content
        if joined_text:
            try:
                parsed: Any = json.loads(joined_text)
                return parsed
            except ValueError:
                return joined_text
        return None
