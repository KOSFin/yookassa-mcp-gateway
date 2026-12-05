"""Streamable HTTP MCP gateway with a manual catalog reload endpoint."""

import asyncio
import logging
import os
from contextlib import asynccontextmanager

import httpx
import yaml
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from jsonschema.exceptions import SchemaError
from pydantic import JsonValue
from pydantic_monty import AsyncMonty
from starlette.requests import Request
from starlette.responses import JSONResponse

from gateway.codemode import search_catalog
from gateway.compiler import compile_openapi, load_openapi
from gateway.executor import Plan, execute_plan
from gateway.registry import ToolRegistry

LOGGER = logging.getLogger(__name__)


def create_gateway(source: str, base_url: str):
    reload_lock = asyncio.Lock()

    async def reload_catalog() -> dict:
        async with reload_lock:
            document = await load_openapi(source, http)
            compilation = await asyncio.to_thread(compile_openapi, document)
            if not compilation.tools:
                raise ValueError(f"No supported operations found: {compilation.skipped}")
            registry.replace(compilation.tools)
            return {"tools": len(compilation.tools), "skipped": compilation.skipped}

    @asynccontextmanager
    async def lifespan(_: FastMCP):
        nonlocal http, registry, monty
        async with (
            httpx.AsyncClient(timeout=10, trust_env=False) as http,
            AsyncMonty(max_processes=1, checkout_timeout=2, request_timeout=2) as monty,
        ):
            registry = ToolRegistry(base_url, http)
            report = await reload_catalog()
            LOGGER.info("Catalog loaded: %s", report)
            yield

    http: httpx.AsyncClient
    registry: ToolRegistry
    monty: AsyncMonty
    mcp = FastMCP("REST MCP Gateway", lifespan=lifespan)

    @mcp.tool
    async def search(code: str) -> dict[str, JsonValue]:
        """Evaluate Python against `tools`, a list of dictionaries. Each dictionary has
        name, description, input_schema and response_schema keys. Return the final
        expression's JSON value in result. To list names use [t["name"] for t in tools].
        To discover matching schemas use [t for t in tools if "keyword" in t["name"]]
        with a relevant English keyword. Select fewer fields if the result is too large.
        Use execute to call discovered REST operations.
        """
        try:
            return {"result": await search_catalog(code, registry, monty)}
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool
    async def execute(plan: Plan) -> dict[str, JsonValue]:
        """Run a sequential plan: {"steps":[{"id":"p","tool":"discovered_name",
        "arguments":{}}],"return":["p"]}. Use the selected tool's input_schema for
        arguments. Replace any argument value with {"$ref":"step.field"} to use a
        previous result. Dotted paths traverse objects and numeric array indexes.
        A plan can have just one step. The result contains only the requested step IDs.
        An error stops subsequent calls. Earlier calls may already have taken effect.
        """
        try:
            return await execute_plan(plan, registry)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @mcp.custom_route("/reload", methods=["POST"])
    async def reload(_: Request) -> JSONResponse:
        try:
            return JSONResponse(await reload_catalog())
        except (
            ValueError, KeyError, TypeError, AttributeError, OSError,
            httpx.HTTPError, yaml.YAMLError, SchemaError, RecursionError,
        ):
            LOGGER.exception("Catalog reload failed")
            return JSONResponse({"error": "Reload failed. See gateway logs."}, status_code=422)

    return mcp.http_app(path="/mcp", transport="streamable-http", stateless_http=True, json_response=True)


app = create_gateway(
    os.environ.get("OPENAPI_SOURCE", "http://127.0.0.1:8001/openapi.json"),
    os.environ.get("REST_BASE_URL", "http://127.0.0.1:8001"),
)
