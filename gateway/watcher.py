"""Manage catalog reloads, change detection, upstream MCP sync, and automatic OpenAPI polling."""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

import httpx
import yaml
from jsonschema.exceptions import SchemaError

from gateway.compiler import compile_openapi, fetch_openapi
from gateway.registry import ToolRegistry
from gateway.upstream import UpstreamMCPBridge

LOGGER = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class CatalogManager:
    """Coordinates manual and periodic OpenAPI + upstream MCP reloads with atomic registry swaps."""

    def __init__(
        self,
        source: str,
        registry: ToolRegistry,
        http: httpx.AsyncClient,
        *,
        poll_interval_secs: float = 5.0,
        upstream_bridge: UpstreamMCPBridge | None = None,
    ) -> None:
        self.source = source
        self.registry = registry
        self.http = http
        self.poll_interval_secs = poll_interval_secs
        self.upstream_bridge = upstream_bridge
        self._lock = asyncio.Lock()

        self.spec_hash: str | None = None
        self.etag: str | None = None
        self.last_modified: str | None = None
        self.reload_count: int = 0
        self.last_reload_at: str | None = None
        self.last_checked_at: str | None = None
        self.last_error: str | None = None
        self.upstream_error: str | None = None
        self.skipped: dict[str, str] = {}
        self.last_diff: dict[str, Any] = {
            "added": [],
            "removed": [],
            "previous_hash": None,
            "current_hash": None,
        }

    async def sync_upstream(self) -> dict[str, Any]:
        if self.upstream_bridge is None:
            return {"enabled": False, "tools": 0, "error": None}
        try:
            tools, remote_names = await self.upstream_bridge.sync_tools()
            self.registry.replace_upstream(tools, remote_names, self.upstream_bridge)
            self.upstream_error = None
            LOGGER.info("Synced %d upstream MCP tools from %s", len(tools), self.upstream_bridge.url)
            return {"enabled": True, "tools": len(tools), "error": None}
        except Exception as exc:
            self.upstream_error = str(exc)
            LOGGER.warning("Upstream MCP sync failed (%s): %s", self.upstream_bridge.url, exc)
            return {"enabled": True, "tools": len(self.registry.list_upstream()), "error": str(exc)}

    async def reload(self, *, force: bool = True, include_upstream: bool = False) -> dict[str, Any]:
        async with self._lock:
            loaded = await fetch_openapi(
                self.source,
                self.http,
                etag=None if force else self.etag,
                last_modified=None if force else self.last_modified,
            )
            self.last_checked_at = _utc_now_iso()

            if not force and (
                loaded.not_modified or (self.spec_hash is not None and loaded.sha256 == self.spec_hash)
            ):
                if loaded.etag is not None:
                    self.etag = loaded.etag
                if loaded.last_modified is not None:
                    self.last_modified = loaded.last_modified
                self.last_error = None
                return {
                    "changed": False,
                    "tools": len(self.registry.list_openapi()),
                    "skipped": self.skipped,
                }

            assert loaded.document is not None
            compilation = await asyncio.to_thread(compile_openapi, loaded.document)
            if not compilation.tools:
                raise ValueError(f"No supported operations found: {compilation.skipped}")

            previous_names = {tool.name for tool in self.registry.list_openapi()}
            new_names = {tool.name for tool in compilation.tools}
            added = sorted(new_names - previous_names)
            removed = sorted(previous_names - new_names)
            prev_hash = self.spec_hash

            self.registry.replace(compilation.tools)
            self.spec_hash = loaded.sha256
            self.etag = loaded.etag
            self.last_modified = loaded.last_modified
            self.skipped = compilation.skipped
            self.reload_count += 1
            self.last_reload_at = self.last_checked_at
            self.last_error = None
            self.last_diff = {
                "added": added,
                "removed": removed,
                "previous_hash": prev_hash,
                "current_hash": loaded.sha256,
            }

            if include_upstream:
                await self.sync_upstream()

            if added or removed:
                LOGGER.info("Catalog updated: added=%s removed=%s total=%d", added, removed, len(compilation.tools))

            return {
                "changed": True,
                "tools": len(compilation.tools),
                "skipped": compilation.skipped,
                "spec_hash": loaded.sha256,
                "added": added,
                "removed": removed,
            }

    async def watch_loop(self) -> None:
        """Periodically check the OpenAPI source and reload if its contents changed."""
        while True:
            try:
                await asyncio.sleep(self.poll_interval_secs)
                await self.reload(force=False)
            except asyncio.CancelledError:
                raise
            except (
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                OSError,
                httpx.HTTPError,
                yaml.YAMLError,
                SchemaError,
                RecursionError,
            ) as exc:
                self.last_checked_at = _utc_now_iso()
                self.last_error = str(exc)
                LOGGER.warning("Automatic OpenAPI poll failed (keeping previous catalog): %s", exc)

    def status(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "source": self.source,
            "base_url": self.registry.base_url,
            "tools": len(self.registry.list()),
            "openapi_tools": len(self.registry.list_openapi()),
            "upstream_mcp_tools": len(self.registry.list_upstream()),
            "custom_actions": len(self.registry.list_actions()),
            "skipped": len(self.skipped),
            "spec_hash": self.spec_hash,
            "reload_count": self.reload_count,
            "poll_interval_secs": self.poll_interval_secs,
            "last_reload_at": self.last_reload_at,
            "last_checked_at": self.last_checked_at,
            "last_error": self.last_error,
            "last_diff": self.last_diff,
            "upstream_mcp_url": self.upstream_bridge.url if self.upstream_bridge else None,
            "upstream_error": self.upstream_error,
        }

    def catalog_view(self) -> dict[str, Any]:
        tools = self.registry.catalog_summary()
        return {
            "tools": tools,
            "count": len(tools),
            "skipped": self.skipped,
            "spec_hash": self.spec_hash,
            "last_diff": self.last_diff,
        }
