"""Streamable HTTP MCP gateway with automatic OpenAPI watching, custom actions, and merchant skill."""

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import httpx
import yaml
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from jsonschema.exceptions import SchemaError
from pydantic import JsonValue
from pydantic_monty import AsyncMonty
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

from gateway.actions import ActionStore, CustomAction
from gateway.codemode import filter_catalog, search_catalog
from gateway.config import GatewayConfig
from gateway.executor import Plan, execute_plan
from gateway.policy import ApprovalPolicy, ApprovalStore
from gateway.registry import ToolRegistry
from gateway.upstream import UpstreamMCPBridge
from gateway.watcher import CatalogManager

LOGGER = logging.getLogger(__name__)
SKILL_PATH = Path(__file__).resolve().parents[1] / "skills" / "yookassa-mcp-gateway" / "SKILL.md"


def _read_skill_markdown() -> str:
    return SKILL_PATH.read_text(encoding="utf-8")


def create_gateway(
    source: str | None = None,
    base_url: str | None = None,
    *,
    config: GatewayConfig | None = None,
    poll_interval_secs: float | None = None,
    custom_actions_dir: str | None = None,
):
    base_cfg = config or GatewayConfig.from_env()
    cfg = replace(
        base_cfg,
        openapi_source=source if source is not None else base_cfg.openapi_source,
        rest_base_url=base_url if base_url is not None else base_cfg.rest_base_url,
        poll_interval_secs=(
            poll_interval_secs if poll_interval_secs is not None else base_cfg.poll_interval_secs
        ),
        custom_actions_dir=(
            custom_actions_dir if custom_actions_dir is not None else base_cfg.custom_actions_dir
        ),
    )

    @asynccontextmanager
    async def lifespan(_: FastMCP):
        nonlocal http, registry, monty, manager, store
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
            upstream_bridge = (
                UpstreamMCPBridge(
                    cfg.upstream_mcp_url,
                    cfg.upstream_mcp_token,
                    prefix=cfg.upstream_mcp_prefix,
                    timeout_secs=cfg.http_timeout_secs,
                )
                if cfg.upstream_mcp_url
                else None
            )
            manager = CatalogManager(
                cfg.openapi_source,
                registry,
                http,
                poll_interval_secs=cfg.poll_interval_secs,
                upstream_bridge=upstream_bridge,
            )
            report = await manager.reload(force=True, include_upstream=True)
            LOGGER.info("Catalog loaded: %s", report)

            store = ActionStore(cfg.custom_actions_dir) if cfg.custom_actions_dir else None
            if store is not None:
                loaded_actions = 0
                for action in store.load_all():
                    try:
                        registry.register_action(action)
                        loaded_actions += 1
                    except ValueError as exc:
                        LOGGER.warning("Skipping invalid persisted custom action %s: %s", action.name, exc)
                if loaded_actions:
                    LOGGER.info("Loaded %d custom actions from %s", loaded_actions, cfg.custom_actions_dir)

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
    store: ActionStore | None = None
    policy = ApprovalPolicy(
        enabled=cfg.require_approval,
        amount_threshold=cfg.approval_amount_threshold,
    )
    approvals = ApprovalStore()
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
        """Discover REST operations and saved custom actions in the catalog. Two modes (do not combine both):
        1. Structured/regex filter (recommended for fast lookup):
           - search(query="payment|receipt") — regex search over name, path, tags, description (or search() to list all)
           - search(tag="Payments", method="GET") or search(tag="Custom") — filter by tag or HTTP method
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

    async def _run_execute(plan: Plan, approval_id: str | None = None) -> dict[str, JsonValue]:
        plan_dict = plan.model_dump(by_alias=True)
        approved_item = None
        if policy.enabled:
            if approval_id is not None:
                approved_item = approvals.consume_for_plan(approval_id, plan_dict)
            else:
                findings = policy.inspect_plan(plan, registry)
                if findings:
                    pending = approvals.create(plan_dict, findings)
                    return {
                        "status": "approval_required",
                        "approval_id": pending.id,
                        "message": "Операция требует подтверждения человеком в панели /ui или через POST /approvals/{id}/approve.",
                        "risky_steps": pending.risky_steps,
                    }
        result = await execute_plan(plan, registry)
        if approved_item is not None:
            approved_item.status = "executed"
            approved_item.result = result
        return result

    @mcp.tool
    async def execute(plan: Plan, approval_id: str | None = None) -> dict[str, JsonValue]:
        """Run a declarative REST action plan:
        {"steps":[{"id":"p","tool":"discovered_name","arguments":{}}],"return":["p"]}.
        Works with both OpenAPI REST tools and saved custom actions. Supports:
        - {"$ref":"step.field"} (optional "default") to reference earlier step results
        - {"$template":"text {step.field}"} or "{@item.field}" for string formatting
        - Batch loop (`for_each` is a property on the step, NEVER a tool name):
          {"id":"r","tool":"get_receipt","for_each":{"$ref":"payments"},"arguments":{"receipt_id":{"$item":"receipt_id"}}}
        - "when":{"ref":"step.status","eq":"pending"} (eq, neq, in, exists)
        - "on_error":"stop" (default) or "continue" on the plan or individual step.
        If Human-in-the-Loop approval is enabled and the plan is risky, returns
        {"status":"approval_required","approval_id":...} until approved.
        """
        try:
            return await _run_execute(plan, approval_id=approval_id)
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @mcp.tool
    async def save_action(
        name: str,
        description: str,
        input_schema: dict[str, JsonValue],
        plan: dict[str, JsonValue],
        tags: list[str] | None = None,
    ) -> dict[str, JsonValue]:
        """Create and persist a reusable custom merchant action composed of existing tools.
        Once saved, any connected agent can discover it via search() and run it via execute().
        Inside `plan` arguments, use {"$input":"param"} or {"$template":"{@input.param}"}
        to inject parameters defined in `input_schema.properties`.
        """
        try:
            clean_tags = tuple(dict.fromkeys([*(tags or []), "Custom"]))
            action = CustomAction(
                name=name,
                description=description,
                tags=clean_tags,
                input_schema=dict(input_schema),
                plan=dict(plan),
            )
            tool = registry.register_action(action)
            if store is not None:
                store.save(action)
            return {
                "saved": True,
                "name": tool.name,
                "source": tool.source,
                "tags": list(tool.tags),
                "required_args": list(tool.input_schema.get("required", [])),
            }
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @mcp.resource("gateway://skill", mime_type="text/markdown")
    def merchant_skill_resource() -> str:
        """Downloadable Agent Skill guide for working with this gateway."""
        return _read_skill_markdown()

    @mcp.custom_route("/skill", methods=["GET"])
    async def skill(_: Request) -> PlainTextResponse:
        return PlainTextResponse(
            _read_skill_markdown(),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'inline; filename="SKILL.md"'},
        )

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse(manager.status())

    @mcp.custom_route("/catalog", methods=["GET"])
    async def catalog(_: Request) -> JSONResponse:
        return JSONResponse(manager.catalog_view())

    @mcp.custom_route("/actions", methods=["GET"])
    async def list_actions(_: Request) -> JSONResponse:
        actions = [action.to_dict() for action in registry.list_actions()]
        return JSONResponse({"actions": actions, "count": len(actions)})

    @mcp.custom_route("/actions/{name}", methods=["DELETE"])
    async def delete_action(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            removed_mem = registry.remove_action(name)
            removed_disk = store.delete(name) if store is not None else False
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not (removed_mem or removed_disk):
            return JSONResponse({"error": f"Unknown custom action: {name}"}, status_code=404)
        return JSONResponse({"deleted": name})

    @mcp.custom_route("/policy", methods=["GET", "POST"])
    async def policy_route(request: Request) -> JSONResponse:
        if request.method == "POST":
            try:
                body = await request.json()
            except ValueError:
                return JSONResponse({"error": "Expected JSON object"}, status_code=400)
            if not isinstance(body, dict):
                return JSONResponse({"error": "Expected JSON object"}, status_code=400)
            if "enabled" in body:
                if not isinstance(body["enabled"], bool):
                    return JSONResponse({"error": "enabled must be boolean"}, status_code=400)
                policy.enabled = body["enabled"]
            if "amount_threshold" in body:
                thr = body["amount_threshold"]
                if not isinstance(thr, int) or isinstance(thr, bool) or thr < 0:
                    return JSONResponse({"error": "amount_threshold must be a non-negative integer"}, status_code=400)
                policy.amount_threshold = thr
        return JSONResponse({"enabled": policy.enabled, "amount_threshold": policy.amount_threshold})

    @mcp.custom_route("/approvals", methods=["GET"])
    async def list_approvals(_: Request) -> JSONResponse:
        return JSONResponse({"approvals": approvals.list_all(), "pending_count": approvals.pending_count()})

    @mcp.custom_route("/approvals/{approval_id}/approve", methods=["POST"])
    async def approve_action(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        run_now = True
        raw = await request.body()
        if raw:
            try:
                body = await request.json()
                if isinstance(body, dict) and "execute" in body:
                    run_now = bool(body["execute"])
            except ValueError:
                return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        try:
            item = approvals.approve(approval_id)
        except ValueError as exc:
            status = 404 if "Unknown" in str(exc) else 409
            return JSONResponse({"error": str(exc)}, status_code=status)
        if not run_now:
            return JSONResponse({"approval": item.to_dict(), "result": None})
        try:
            plan_obj = Plan.model_validate(item.plan)
            result = await execute_plan(plan_obj, registry)
            item.status = "executed"
            item.result = result
            return JSONResponse({"approval": item.to_dict(), "result": result})
        except ValueError as exc:
            item.error = str(exc)
            return JSONResponse({"approval": item.to_dict(), "error": str(exc)}, status_code=422)

    @mcp.custom_route("/approvals/{approval_id}/reject", methods=["POST"])
    async def reject_action(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        try:
            item = approvals.reject(approval_id)
        except ValueError as exc:
            status = 404 if "Unknown" in str(exc) else 409
            return JSONResponse({"error": str(exc)}, status_code=status)
        return JSONResponse({"approval": item.to_dict()})

    @mcp.custom_route("/reload", methods=["POST"])
    async def reload(_: Request) -> JSONResponse:
        try:
            return JSONResponse(await manager.reload(force=True, include_upstream=True))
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
