"""Streamable HTTP MCP gateway with automatic OpenAPI watching and manual reload."""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from dataclasses import replace

import httpx
import yaml
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from jsonschema.exceptions import SchemaError
from pydantic import JsonValue
from pydantic_monty import AsyncMonty
from starlette.requests import Request
from starlette.responses import JSONResponse

from gateway.codemode import filter_catalog, search_catalog
from gateway.config import GatewayConfig
from gateway.executor import Plan, execute_plan
from gateway.registry import ToolRegistry
from gateway.watcher import CatalogManager

LOGGER = logging.getLogger(__name__)


def create_gateway(
    source: str | None = None,
    base_url: str | None = None,
    *,
    config: GatewayConfig | None = None,
    poll_interval_secs: float | None = None,
):
    base_cfg = config or GatewayConfig.from_env()
    cfg = replace(
        base_cfg,
        openapi_source=source if source is not None else base_cfg.openapi_source,
        rest_base_url=base_url if base_url is not None else base_cfg.rest_base_url,
        poll_interval_secs=(
            poll_interval_secs if poll_interval_secs is not None else base_cfg.poll_interval_secs
        ),
    )

    @asynccontextmanager
    async def lifespan(_: FastMCP):
        nonlocal http, registry, monty, manager
        watch_task: asyncio.Task | None = None
        async with (
            httpx.AsyncClient(timeout=cfg.http_timeout_secs, trust_env=False) as http,
            AsyncMonty(max_processes=1, checkout_timeout=2, request_timeout=2) as monty,
        ):
            registry = ToolRegistry(
                cfg.rest_base_url,
                http,
                default_headers=cfg.build_auth_headers(),
            )
            manager = CatalogManager(
                cfg.openapi_source,
                registry,
                http,
                poll_interval_secs=cfg.poll_interval_secs,
            )
            report = await manager.reload(force=True)
            LOGGER.info("Catalog loaded: %s", report)
            if cfg.poll_interval_secs > 0:
                watch_task = asyncio.create_task(manager.watch_loop())
            try:
                yield
            finally:
                if watch_task is not None:
                    watch_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watch_task

    http: httpx.AsyncClient
    registry: ToolRegistry
    monty: AsyncMonty
    manager: CatalogManager
    mcp = FastMCP("REST MCP Gateway", lifespan=lifespan)

    @mcp.tool
    async def search(
        query: str | None = None,
        names: list[str] | None = None,
        tag: str | None = None,
        method: str | None = None,
        include_schemas: bool = False,
        code: str | None = None,
    ) -> dict[str, JsonValue]:
        """Discover REST operations in the catalog. Two modes (do not combine both):
        1. Structured/regex filter (recommended for fast lookup):
           - search(query="payment|receipt") — regex search over name, path, tags, description (or search() to list all)
           - search(tag="Payments", method="GET") — filter by OpenAPI tag or HTTP method
           - search(names=["get_payment", "get_receipt"], include_schemas=True) — get full input/response schemas
        2. Code Mode (Python in Monty sandbox over `tools` list):
           - search(code='[t["name"] for t in tools if "Payments" in t["tags"]]')
           Use Code Mode when a schema is larger than 16 KiB or you need custom field projection.
        """
        try:
            if code is not None:
                if any(v is not None for v in (query, names, tag, method)) or include_schemas:
                    raise ValueError(
                        "Pass either 'code' or structured filter parameters (query/names/tag/method/include_schemas), not both."
                    )
                return {"result": await search_catalog(code, registry, monty)}
            return {
                "result": filter_catalog(
                    registry,
                    query=query,
                    names=names,
                    tag=tag,
                    method=method,
                    include_schemas=include_schemas,
                )
            }
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool
    async def execute(plan: Plan) -> dict[str, JsonValue]:
        """Run a declarative REST action plan:
        {"steps":[{"id":"p","tool":"discovered_name","arguments":{}}],"return":["p"]}.
        Use the selected tool's input_schema for arguments. Supports:
        - {"$ref":"step.field"} (optional "default") to reference earlier step results
        - {"$template":"text {step.field}"} or "{@item.field}" for string formatting
        - Batch loop (`for_each` is a property on the step, NEVER a tool name):
          {"id":"r","tool":"get_receipt","for_each":{"$ref":"payments"},"arguments":{"receipt_id":{"$item":"receipt_id"}}}
        - "when":{"ref":"step.status","eq":"pending"} (eq, neq, in, exists)
        - "on_error":"stop" (default) or "continue" on the plan or individual step.
        """
        try:
            return await execute_plan(plan, registry)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse(manager.status())

    @mcp.custom_route("/catalog", methods=["GET"])
    async def catalog(_: Request) -> JSONResponse:
        return JSONResponse(manager.catalog_view())

    @mcp.custom_route("/reload", methods=["POST"])
    async def reload(_: Request) -> JSONResponse:
        try:
            return JSONResponse(await manager.reload(force=True))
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
        ):
            LOGGER.exception("Catalog reload failed")
            return JSONResponse({"error": "Reload failed. See gateway logs."}, status_code=422)

    return mcp.http_app(path="/mcp", transport="streamable-http", stateless_http=True, json_response=True)


app = create_gateway(config=GatewayConfig.from_env())
