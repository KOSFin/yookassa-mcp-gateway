"""Manage catalog reloads, change detection, dynamic OpenAPI overlay, upstream MCP sync, and polling."""

import asyncio
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml
from jsonschema.exceptions import SchemaError

from gateway.compiler import PATH_PARAMETER, compile_openapi, fetch_openapi
from gateway.registry import ToolRegistry
from gateway.upstream import UpstreamMCPBridge

LOGGER = logging.getLogger(__name__)
OVERLAY_OP_ID_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$")
UPSTREAM_RETRY_SECS = 45.0
OVERLAY_METHODS = frozenset({"get", "post", "put", "patch", "delete"})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_overlay_operation(
    *,
    method: str,
    path: str,
    operation_id: str,
    summary: str,
    tag: str,
    query_params: list[dict[str, Any]] | None = None,
    body_fields: list[dict[str, Any]] | None = None,
    raw_operation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if raw_operation is not None:
        if not isinstance(raw_operation, dict):
            raise ValueError("raw_operation должен быть JSON-объектом OpenAPI Operation")
        op = dict(raw_operation)
        op.setdefault("operationId", operation_id)
        op.setdefault("summary", summary or operation_id)
        op.setdefault("tags", [tag or "Dynamic OpenAPI"])
        op.setdefault("responses", {"200": {"description": "OK"}})
        return op

    path_params = [
        {"name": p, "in": "path", "required": True, "schema": {"type": "string"}}
        for p in PATH_PARAMETER.findall(path)
    ]
    q_params: list[dict[str, Any]] = []
    for qp in query_params or ():
        if isinstance(qp, dict) and isinstance(qp.get("name"), str) and qp["name"].strip():
            q_params.append(
                {
                    "name": qp["name"].strip(),
                    "in": "query",
                    "required": bool(qp.get("required", False)),
                    "schema": {"type": str(qp.get("type") or "string")},
                    **({"description": str(qp["description"])} if qp.get("description") else {}),
                }
            )

    op: dict[str, Any] = {
        "operationId": operation_id,
        "summary": summary.strip() or f"{method.upper()} {path}",
        "tags": [tag.strip() or "Dynamic OpenAPI"],
        "parameters": [*path_params, *q_params],
        "responses": {
            "200": {
                "description": "OK",
                "content": {"application/json": {"schema": {"type": "object"}}},
            }
        },
    }
    if method in {"post", "put", "patch"} and body_fields is not None:
        props: dict[str, Any] = {}
        req: list[str] = []
        for bf in body_fields:
            if isinstance(bf, dict) and isinstance(bf.get("name"), str) and bf["name"].strip():
                fname = bf["name"].strip()
                props[fname] = {
                    "type": str(bf.get("type") or "string"),
                    **({"description": str(bf["description"])} if bf.get("description") else {}),
                }
                if bf.get("required"):
                    req.append(fname)
        op["requestBody"] = {
            "required": bool(req or props),
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": props,
                        **({"required": req} if req else {}),
                    }
                }
            },
        }
    elif method in {"post", "put", "patch"}:
        op["requestBody"] = {
            "required": False,
            "content": {"application/json": {"schema": {"type": "object"}}},
        }
    return op


class CatalogManager:
    """Coordinates manual/periodic OpenAPI reloads, dynamic OpenAPI overlay, and upstream MCP sync."""

    def __init__(
        self,
        source: str,
        registry: ToolRegistry,
        http: httpx.AsyncClient,
        *,
        poll_interval_secs: float = 5.0,
        upstream_bridge: UpstreamMCPBridge | None = None,
        overlay_path: Path | str | None = None,
    ) -> None:
        self.source = source
        self.registry = registry
        self.http = http
        self.poll_interval_secs = poll_interval_secs
        self.upstream_bridge = upstream_bridge
        self.overlay_path = Path(overlay_path) if overlay_path else None
        self._lock = asyncio.Lock()
        self._upstream_lock = asyncio.Lock()

        self._overlay_ops: dict[str, dict[str, Any]] = {}
        self._load_overlay()

        self.base_spec_hash: str | None = None
        self.overlay_hash: str = self._compute_overlay_hash()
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

    def _compute_overlay_hash(self) -> str:
        if not self._overlay_ops:
            return ""
        raw = json.dumps(self._overlay_ops, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _load_overlay(self) -> None:
        if self.overlay_path is None or not self.overlay_path.exists():
            return
        try:
            raw = json.loads(self.overlay_path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for entry in raw:
                    if isinstance(entry, dict) and isinstance(entry.get("operation_id"), str):
                        self._overlay_ops[entry["operation_id"]] = entry
        except (OSError, ValueError, TypeError):
            LOGGER.warning("Failed to load OpenAPI overlay from %s", self.overlay_path)

    def _persist_overlay(self) -> None:
        if self.overlay_path is None:
            return
        if not self._overlay_ops:
            if self.overlay_path.exists():
                self.overlay_path.unlink()
            return
        self.overlay_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.overlay_path.with_suffix(".json.tmp")
        data = list(self._overlay_ops.values())
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.overlay_path)

    def list_overlay_ops(self) -> list[dict[str, Any]]:
        return sorted(self._overlay_ops.values(), key=lambda item: str(item.get("operation_id", "")))

    async def add_overlay_op(
        self,
        *,
        method: str,
        path: str,
        operation_id: str,
        summary: str = "",
        tag: str = "Dynamic OpenAPI",
        query_params: list[dict[str, Any]] | None = None,
        body_fields: list[dict[str, Any]] | None = None,
        raw_operation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_method = method.strip().lower()
        if clean_method not in OVERLAY_METHODS:
            raise ValueError(f"Недопустимый HTTP-метод '{method}'. Доступны: {', '.join(sorted(OVERLAY_METHODS))}")
        clean_path = path.strip()
        if not clean_path.startswith("/") or clean_path.startswith("//") or re.search(r"[?#\\]", clean_path):
            raise ValueError("Путь должен начинаться с '/' и не содержать '?', '#' или '\\'")
        clean_id = operation_id.strip()
        if not OVERLAY_OP_ID_RE.fullmatch(clean_id):
            raise ValueError("operation_id должен состоять из латиницы, цифр, '_' или '-' (1–64 символа)")

        for existing in self.registry.list_openapi():
            if (
                existing.method.lower() == clean_method
                and existing.path == clean_path
                and existing.name != clean_id
                and existing.name not in self._overlay_ops
            ):
                raise ValueError(
                    f"Маршрут {clean_method.upper()} {clean_path} уже занят встроенным OpenAPI-инструментом '{existing.name}'. "
                    "Укажите другой путь или имя существующей операции."
                )

        op_obj = _build_overlay_operation(
            method=clean_method,
            path=clean_path,
            operation_id=clean_id,
            summary=summary,
            tag=tag,
            query_params=query_params,
            body_fields=body_fields,
            raw_operation=raw_operation,
        )
        entry = {
            "operation_id": clean_id,
            "method": clean_method.upper(),
            "path": clean_path,
            "summary": op_obj.get("summary", clean_id),
            "tag": (op_obj.get("tags") or ["Dynamic OpenAPI"])[0],
            "operation": op_obj,
            "created_at": _utc_now_iso(),
        }
        prev = self._overlay_ops.get(clean_id)
        self._overlay_ops[clean_id] = entry
        try:
            report = await self.reload(force=True, include_upstream=False)
            self._persist_overlay()
            return {"entry": entry, "reload": report}
        except Exception:
            if prev is None:
                self._overlay_ops.pop(clean_id, None)
            else:
                self._overlay_ops[clean_id] = prev
            raise

    async def remove_overlay_op(self, operation_id: str) -> dict[str, Any] | None:
        if operation_id not in self._overlay_ops:
            return None
        prev = self._overlay_ops.pop(operation_id)
        try:
            self._persist_overlay()
            report = await self.reload(force=True, include_upstream=False)
            return {"deleted": operation_id, "reload": report}
        except Exception:
            self._overlay_ops[operation_id] = prev
            self._persist_overlay()
            raise

    def clear_overlay(self) -> int:
        count = len(self._overlay_ops)
        self._overlay_ops.clear()
        self._persist_overlay()
        return count

    async def sync_upstream(self) -> dict[str, Any]:
        async with self._upstream_lock:
            return await self._sync_upstream()

    async def _sync_upstream(self) -> dict[str, Any]:
        if self.upstream_bridge is None:
            return {"enabled": False, "tools": 0, "error": None}
        try:
            tools, remote_names = await self.upstream_bridge.sync_tools()
            self.registry.replace_upstream(tools, remote_names, self.upstream_bridge)
            self.upstream_error = None
            LOGGER.info("Synced %d upstream MCP tools from %s", len(tools), self.upstream_bridge.url)
            return {"enabled": True, "tools": len(tools), "error": None}
        except Exception as exc:
            self.upstream_error = f"Upstream MCP sync failed ({type(exc).__name__})"
            LOGGER.warning("Upstream MCP sync failed (%s): %s", self.upstream_bridge.url, exc)
            return {"enabled": True, "tools": len(self.registry.list_upstream()), "error": self.upstream_error}

    async def reload(self, *, force: bool = True, include_upstream: bool = False) -> dict[str, Any]:
        async with self._lock:
            loaded = await fetch_openapi(
                self.source,
                self.http,
                etag=None if force else self.etag,
                last_modified=None if force else self.last_modified,
            )
            self.last_checked_at = _utc_now_iso()
            ov_hash = self._compute_overlay_hash()

            if not force and ov_hash == self.overlay_hash and (
                loaded.not_modified or (self.base_spec_hash is not None and loaded.sha256 == self.base_spec_hash)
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
            doc = loaded.document
            if self._overlay_ops:
                merged_paths = dict(doc.get("paths") or {})
                for entry in self._overlay_ops.values():
                    p = entry["path"]
                    m = str(entry["method"]).lower()
                    existing_item = dict(merged_paths.get(p) or {}) if isinstance(merged_paths.get(p), dict) else {}
                    existing_item[m] = entry["operation"]
                    merged_paths[p] = existing_item
                doc = {**doc, "paths": merged_paths}

            compilation = await asyncio.to_thread(compile_openapi, doc)
            if not compilation.tools:
                raise ValueError(f"No supported operations found: {compilation.skipped}")

            previous_names = {tool.name for tool in self.registry.list_openapi()}
            new_names = {tool.name for tool in compilation.tools}
            added = sorted(new_names - previous_names)
            removed = sorted(previous_names - new_names)
            prev_hash = self.spec_hash
            effective_hash = (
                hashlib.sha256(f"{loaded.sha256}:{ov_hash}".encode("utf-8")).hexdigest()
                if ov_hash
                else loaded.sha256
            )

            self.registry.replace(compilation.tools, spec_hash=effective_hash)
            self.base_spec_hash = loaded.sha256
            self.overlay_hash = ov_hash
            self.spec_hash = effective_hash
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
                "current_hash": effective_hash,
            }

            if include_upstream:
                await self.sync_upstream()

            if added or removed:
                LOGGER.info("Catalog updated: added=%s removed=%s total=%d", added, removed, len(compilation.tools))

            return {
                "changed": True,
                "tools": len(compilation.tools),
                "skipped": compilation.skipped,
                "spec_hash": effective_hash,
                "added": added,
                "removed": removed,
            }

    async def watch_loop(self) -> None:
        """Periodically check the OpenAPI source and reload if its contents changed."""
        loop = asyncio.get_running_loop()
        next_spec = loop.time() + self.poll_interval_secs if self.poll_interval_secs > 0 else float("inf")
        next_upstream = loop.time() + UPSTREAM_RETRY_SECS if self.upstream_bridge else float("inf")
        while True:
            await asyncio.sleep(max(0, min(next_spec, next_upstream) - loop.time()))
            if loop.time() >= next_upstream:
                if self.upstream_error or not self.registry.list_upstream():
                    await self.sync_upstream()
                next_upstream = loop.time() + UPSTREAM_RETRY_SECS
            if loop.time() < next_spec:
                continue
            next_spec = loop.time() + self.poll_interval_secs
            try:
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
            "overlay_tools": len(self._overlay_ops),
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
