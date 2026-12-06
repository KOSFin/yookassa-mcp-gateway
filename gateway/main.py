"""Streamable HTTP MCP gateway with automatic OpenAPI watching, custom actions, and merchant skill."""

import asyncio
import contextlib
import logging
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.middleware import Middleware
from jsonschema.exceptions import SchemaError
from pydantic import JsonValue
from pydantic_monty import AsyncMonty
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response

from gateway.accounts import AccountRegistry, normalize_account_id
from gateway.actions import DEFAULT_ACCOUNT_ID, ActionStore, CustomAction
from gateway.codemode import filter_catalog, search_catalog
from gateway.config import GatewayConfig
from gateway.demo import SCENARIOS, build_demo_plan
from gateway.executor import Plan, dry_run_plan, execute_plan_with_stats, validate_plan
from gateway.metrics import GatewayMetrics, estimate_tokens
from gateway.packs import install_pack, list_packs
from gateway.policy import ApprovalPolicy, ApprovalStore, is_read_only_tool
from gateway.registry import ToolRegistry
from gateway.scopes import (
    AgentContext, AgentRegistry, ScopeDenied, check_amount_scope, check_plan_scope, tool_allowed_for_role,
)
from gateway.security import (
    ProductionMiddleware,
    parse_allowed_cidrs,
    verify_admin_request,
    verify_webhook_request,
)
from gateway.storage import GatewayStorage
from gateway.upstream import UpstreamMCPBridge
from gateway.watcher import CatalogManager
from gateway.webhooks import WebhookEngine

LOGGER = logging.getLogger(__name__)
SKILL_PATH = Path(__file__).resolve().parents[1] / "skills" / "yookassa-mcp-gateway" / "SKILL.md"
UI_PATH = Path(__file__).resolve().parent / "ui" / "index.html"
ASSET_MEDIA_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


class PlanValidationMiddleware(Middleware):
    async def on_call_tool(self, context, call_next):
        if context.message.name == "execute":
            try:
                validate_plan((context.message.arguments or {}).get("plan"))
            except ValueError as exc:
                raise ToolError(str(exc)) from None
        return await call_next(context)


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
    resolved_actions_dir = cfg.custom_actions_dir or (
        str(Path(cfg.data_dir) / "custom_actions") if cfg.data_dir else ""
    )
    storage = GatewayStorage(Path(cfg.data_dir) / "gateway.db") if cfg.data_dir else None
    allowed_webhook_cidrs = parse_allowed_cidrs(cfg.webhook_allowed_cidrs)
    trusted_proxies = parse_allowed_cidrs(cfg.trusted_proxies)

    @asynccontextmanager
    async def lifespan(_: FastMCP):
        nonlocal http, registry, monty, manager, store, is_started
        watch_task: asyncio.Task | None = None
        http_limits = httpx.Limits(max_connections=100, max_keepalive_connections=20)
        async with (
            httpx.AsyncClient(timeout=cfg.http_timeout_secs, trust_env=False, limits=http_limits) as http,
            AsyncMonty(max_processes=cfg.monty_max_processes, checkout_timeout=3, request_timeout=2) as monty,
        ):
            registry = ToolRegistry(
                cfg.rest_base_url,
                http,
                default_headers=cfg.build_auth_headers(),
                dedup_window_secs=cfg.dedup_window_secs,
                max_response_bytes=cfg.max_response_bytes,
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
                overlay_path=Path(resolved_actions_dir) / "_openapi_overlay.json" if resolved_actions_dir else None,
            )
            report = await manager.reload(force=True, include_upstream=True)
            LOGGER.info("Catalog loaded: %s", report)

            store = ActionStore(resolved_actions_dir) if resolved_actions_dir else None
            if store is not None:
                pending_actions = list(store.load_all())
                loaded_actions = 0
                while pending_actions:
                    next_pending: list[CustomAction] = []
                    progress = False
                    last_errors: dict[str, str] = {}
                    for action in pending_actions:
                        try:
                            registry.register_action(action)
                            loaded_actions += 1
                            progress = True
                        except ValueError as exc:
                            next_pending.append(action)
                            last_errors[action.name] = str(exc)
                    if not progress:
                        for action in next_pending:
                            LOGGER.warning(
                                "Skipping invalid persisted custom action %s: %s",
                                action.name,
                                last_errors.get(action.name, "unknown error"),
                            )
                        break
                    pending_actions = next_pending
                if loaded_actions:
                    LOGGER.info("Loaded %d custom actions from %s", loaded_actions, resolved_actions_dir)

            is_started = True
            if cfg.poll_interval_secs > 0 or upstream_bridge is not None:
                watch_task = asyncio.create_task(manager.watch_loop())
            try:
                yield
            finally:
                is_started = False
                if watch_task is not None:
                    watch_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watch_task
                if upstream_bridge is not None:
                    await upstream_bridge.close()
                if storage is not None:
                    storage.close()

    http: httpx.AsyncClient
    registry: ToolRegistry
    monty: AsyncMonty
    manager: CatalogManager
    store: ActionStore | None = None
    is_started = False
    loaded_policy = storage.load_policy() if storage is not None else None
    policy = ApprovalPolicy(
        enabled=loaded_policy[0] if loaded_policy is not None else cfg.require_approval,
        amount_threshold=loaded_policy[1] if loaded_policy is not None else cfg.approval_amount_threshold,
    )
    approvals = ApprovalStore(storage=storage)
    accounts_reg = AccountRegistry(storage=storage)
    metrics = GatewayMetrics(storage=storage)
    agents = AgentRegistry(
        cfg.agent_tokens, storage=storage, strict_auth=cfg.strict_agent_auth, demo_mode=cfg.demo_mode,
    )
    webhooks = WebhookEngine(
        Path(resolved_actions_dir) / "_webhook_rules.json" if resolved_actions_dir else None,
        storage=storage,
    )
    cached_gateway_tools: list[dict[str, JsonValue]] | None = None
    mcp = FastMCP("REST MCP Gateway", lifespan=lifespan, middleware=[PlanValidationMiddleware()])

    rest_auth_configured = bool(cfg.auth_basic_user and cfg.auth_basic_password)

    def _has_admin_access(request: Request, *, allow_unconfigured: bool = True) -> bool:
        if cfg.admin_api_key:
            return verify_admin_request(request, cfg.admin_api_key)
        if allow_unconfigured and not (cfg.demo_mode or agents.strict_auth):
            return True
        try:
            ctx = agents.resolve_headers(dict(request.headers))
        except ValueError:
            return False
        return (
            ctx.agent_id is not None and ctx.account_id == DEFAULT_ACCOUNT_ID
            and ctx.policy == agents.get_role("admin")
        )

    def _require_admin(request: Request, *, allow_unconfigured: bool = True) -> JSONResponse | None:
        if not _has_admin_access(request, allow_unconfigured=allow_unconfigured):
            return JSONResponse(
                {"error": "Требуется ключ администратора (X-Admin-Key)", "admin_auth_required": True},
                status_code=401,
            )
        return None

    def _request_account_hint(request: Request, body: dict[str, Any] | None = None) -> str | None:
        raw = ""
        if body and body.get("account_id"):
            raw = str(body["account_id"])
        elif request.query_params.get("account_id"):
            raw = str(request.query_params.get("account_id"))
        elif request.headers.get("x-account-id"):
            raw = str(request.headers.get("x-account-id"))
        raw = raw.strip().lstrip("@").lower()
        return raw or None

    def _require_admin_or_account(request: Request, account_hint: str | None) -> JSONResponse | None:
        if _has_admin_access(request):
            return None
        try:
            ctx = agents.resolve_headers(dict(request.headers))
        except ValueError:
            return _require_admin(request)
        if ctx.agent_id is not None and ctx.policy.can_save_actions and account_hint == ctx.account_id:
            return None
        return _require_admin(request)

    def _http_admin_context(request: Request, account_id: str | None = None) -> AgentContext | None:
        if cfg.admin_api_key and verify_admin_request(request, cfg.admin_api_key):
            return AgentContext(name="admin", role="admin", account_id=account_id or DEFAULT_ACCOUNT_ID)
        return None

    def _account_registry(account_id: str) -> ToolRegistry:
        return registry.for_account(account_id)

    def _scoped_registry(ctx: AgentContext) -> ToolRegistry:
        acc_reg = _account_registry(ctx.account_id)
        role_policy = ctx.policy
        if role_policy.name == "admin" and not role_policy.denied_tools and not role_policy.allowed_tools:
            return acc_reg
        return acc_reg.filtered(lambda tool: tool_allowed_for_role(tool, role_policy, acc_reg)[0])

    async def _gateway_tools_schema() -> list[dict[str, JsonValue]]:
        nonlocal cached_gateway_tools
        if cached_gateway_tools is None:
            tools = await mcp.list_tools()
            cached_gateway_tools = [
                {
                    "name": tool.name,
                    "description": tool.description or "",
                    "inputSchema": tool.parameters,
                }
                for tool in tools
            ]
        return cached_gateway_tools

    async def _run_search(
        *,
        query: str | None = None,
        names: list[str] | None = None,
        tag: str | None = None,
        method: str | None = None,
        include_schemas: bool = False,
        compact: bool = False,
        include_response_schema: bool = False,
        code: str | None = None,
        headers: dict[str, str] | None = None,
        agent_override: AgentContext | None = None,
    ) -> dict[str, JsonValue]:
        t0 = time.perf_counter()
        gw_schema = await _gateway_tools_schema()
        mode = "code" if code is not None else "filter"
        if code is not None:
            preview = code.strip()
        else:
            parts = [
                f"{k}={v}"
                for k, v in (
                    ("query", query),
                    ("names", names),
                    ("tag", tag),
                    ("method", method),
                    ("schemas", include_schemas if include_schemas else None),
                    ("compact", compact if compact else None),
                )
                if v is not None
            ]
            preview = ", ".join(parts) or "all"
        ctx = AgentContext(name="default", role="admin")
        try:
            ctx = agent_override or agents.resolve_headers(headers)
            scoped = _scoped_registry(ctx)
            if code is not None:
                if any(v is not None for v in (query, names, tag, method)) or include_schemas:
                    raise ValueError(
                        "Pass either 'code' or structured filter parameters (query/names/tag/method/include_schemas), not both."
                    )
                res = {"result": await search_catalog(code, scoped, monty)}
            else:
                res = {
                    "result": filter_catalog(
                        scoped,
                        query=query,
                        names=names,
                        tag=tag,
                        method=method,
                        include_schemas=include_schemas,
                        compact=compact,
                        include_response_schema=include_response_schema,
                    )
                }
            if code is None and not res["result"]:
                account_registry = _account_registry(ctx.account_id)
                hidden_mutations = [
                    tool.name for tool in account_registry.search_tools(query=query, names=names, tag=tag, method=method)
                    if tool.source != "custom" and not is_read_only_tool(tool)
                    and not tool_allowed_for_role(tool, ctx.policy, account_registry)[0]
                ]
                if hidden_mutations:
                    res["_note"] = (
                        f"Роль '{ctx.role}' скрывает операции: {', '.join(hidden_mutations)}. "
                        "Подключите токен support или admin с нужными правами через Authorization: Bearer <token>."
                    )
                else:
                    res["_note"] = "Попробуйте короткие ключевые слова: payment, refund, invoice, receipt, get_me."
            metrics.record_search(
                mode,
                preview,
                res,
                duration_ms=(time.perf_counter() - t0) * 1000,
                status="ok",
                registry=registry,
                gateway_tools_schema=gw_schema,
                agent_name=ctx.name,
                agent_role=ctx.role,
                account_id=ctx.account_id,
            )
            return res
        except ValueError as exc:
            metrics.record_search(
                mode,
                preview,
                None,
                duration_ms=(time.perf_counter() - t0) * 1000,
                status="error",
                registry=registry,
                gateway_tools_schema=gw_schema,
                error=str(exc),
                agent_name=ctx.name,
                agent_role=ctx.role,
                account_id=ctx.account_id,
            )
            raise

    @mcp.tool
    async def search(
        query: str | None = None,
        names: list[str] | None = None,
        tag: str | None = None,
        method: str | None = None,
        include_schemas: bool = False,
        compact: bool = False,
        include_response_schema: bool = False,
        code: str | None = None,
    ) -> dict[str, JsonValue]:
        """Discover REST operations and saved custom actions in the catalog. Two modes (do not combine both):
        1. Structured/regex filter (recommended for fast lookup):
           - search(query="payment|receipt") — regex search over name, path, tags, description (or search() to list all)
           - search(tag="Payments", method="GET") or search(tag="Custom") — filter by tag or HTTP method
           - search(names=["get_payment", "get_receipt"], include_schemas=True) — get parameter schemas
           - Add `compact=True` with `include_schemas=True` for large schemas like `post_payments` (keeps structure compact under 16 KiB)
        2. Code Mode (Python in Monty sandbox over `tools` list):
           - search(code='[t["name"] for t in tools if "Payments" in t["tags"]]')
           Use Code Mode when you need custom field projection across many tools.
        """
        try:
            return await _run_search(
                query=query,
                names=names,
                tag=tag,
                method=method,
                include_schemas=include_schemas,
                compact=compact,
                include_response_schema=include_response_schema,
                code=code,
                headers=get_http_headers(include_all=True),
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    async def _run_execute(
        plan: Plan,
        approval_id: str | None = None,
        *,
        dry_run: bool = False,
        headers: dict[str, str] | None = None,
        agent_override: AgentContext | None = None,
        public_preview: bool = False,
        offline: bool = False,
    ) -> dict[str, JsonValue]:
        t0 = time.perf_counter()
        gw_schema = await _gateway_tools_schema()
        plan_dict = plan.model_dump(by_alias=True)
        ctx = agent_override or AgentContext(name="default", role="admin")
        acc_reg = registry
        try:
            if agent_override is None:
                ctx = agents.resolve_headers(headers)
            acc_reg = _account_registry(ctx.account_id)
            if not (dry_run and public_preview):
                check_plan_scope(plan, ctx.policy, acc_reg)
        except ValueError as exc:
            metrics.record_execute(
                plan_dict,
                None,
                rest_calls=0,
                duration_ms=(time.perf_counter() - t0) * 1000,
                status="error",
                registry=registry,
                gateway_tools_schema=gw_schema,
                error=str(exc),
                agent_name=ctx.name,
                agent_role=ctx.role,
                account_id=ctx.account_id,
            )
            raise

        if dry_run:
            try:
                report, read_calls = await dry_run_plan(
                    plan, acc_reg, policy=policy, offline=offline,
                    before_call=None if public_preview else lambda tool, args: check_amount_scope(tool, args, ctx.policy),
                )
                metrics.record_execute(
                    plan_dict,
                    report,
                    rest_calls=read_calls,
                    duration_ms=(time.perf_counter() - t0) * 1000,
                    status="dry_run",
                    registry=registry,
                    gateway_tools_schema=gw_schema,
                    agent_name=ctx.name,
                    agent_role=ctx.role,
                    account_id=ctx.account_id,
                )
                return report
            except ValueError as exc:
                metrics.record_execute(
                    plan_dict,
                    None,
                    rest_calls=0,
                    duration_ms=(time.perf_counter() - t0) * 1000,
                    status="error",
                    registry=registry,
                    gateway_tools_schema=gw_schema,
                    error=str(exc),
                    agent_name=ctx.name,
                    agent_role=ctx.role,
                    account_id=ctx.account_id,
                )
                raise

        approved_item = None
        if approval_id is not None:
            approved_item = approvals.consume_for_plan(approval_id, plan_dict, ctx.account_id)
        else:
            findings = policy.inspect_plan(plan, acc_reg, only_required=not policy.enabled)
            if findings:
                pending = approvals.create(plan_dict, findings, ctx.account_id, ctx.policy.max_amount_minor)
                res = {
                    "status": "approval_required",
                    "approval_id": pending.id,
                    "message": "Операция требует подтверждения человеком в панели /ui или через POST /approvals/{id}/approve.",
                    "risky_steps": pending.risky_steps,
                }
                metrics.record_execute(
                    plan_dict,
                    res,
                    rest_calls=0,
                    duration_ms=(time.perf_counter() - t0) * 1000,
                    status="approval_required",
                    registry=registry,
                    gateway_tools_schema=gw_schema,
                    agent_name=ctx.name,
                    agent_role=ctx.role,
                    account_id=ctx.account_id,
                )
                return res
        limits = [limit for limit in (
            ctx.policy.max_amount_minor, approved_item.max_amount_minor if approved_item else None,
        ) if limit is not None]
        runtime_role = replace(ctx.policy, max_amount_minor=min(limits)) if limits else ctx.policy
        try:
            def check_runtime(tool, args):
                check_amount_scope(tool, args, runtime_role)
                policy.check_runtime_amount(tool, args, approved=approved_item is not None)

            result, call_count = await execute_plan_with_stats(plan, acc_reg, _before_call=check_runtime)
            if approved_item is not None:
                approved_item.status = "executed"
                approved_item.result = result
                approvals.save(approved_item)
            metrics.record_execute(
                plan_dict,
                result,
                rest_calls=call_count,
                duration_ms=(time.perf_counter() - t0) * 1000,
                status="ok",
                registry=registry,
                gateway_tools_schema=gw_schema,
                agent_name=ctx.name,
                agent_role=ctx.role,
                account_id=ctx.account_id,
            )
            return result
        except (Exception, asyncio.CancelledError) as exc:
            if approved_item is not None and approved_item.status == "executing":
                approved_item.status = "failed"
                approved_item.error = str(exc) or type(exc).__name__
                approvals.save(approved_item)
            metrics.record_execute(
                plan_dict,
                None,
                rest_calls=0,
                duration_ms=(time.perf_counter() - t0) * 1000,
                status="error",
                registry=registry,
                gateway_tools_schema=gw_schema,
                error=str(exc),
                agent_name=ctx.name,
                agent_role=ctx.role,
                account_id=ctx.account_id,
            )
            raise

    @mcp.tool
    async def execute(
        plan: Plan,
        approval_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, JsonValue]:
        """Run a declarative REST action plan:
        {"steps":[{"id":"p","tool":"discovered_name","arguments":{}}],"return":["p"]}.
        Works with both OpenAPI REST tools and saved custom actions. Supports:
        - {"$ref":"step.field"} (optional "default") to reference earlier step results
        - {"$template":"text {step.field}"} or "{@item.field}" for string formatting
        - Batch loop (`for_each` is a property on the step, NEVER a tool name):
          {"id":"r","tool":"get_receipt","for_each":{"$ref":"payments"},"arguments":{"receipt_id":{"$item":"receipt_id"}}}
        - "when":{"ref":"step.status","eq":"pending"} (eq, neq, in, exists)
        - "on_error":"stop" (default) or "continue" on the plan or individual step.
        Pass `dry_run=true` before risky or batch operations to execute read-only GET steps,
        simulate mutations without changing state, and receive a full impact summary
        (affected IDs, planned mutations, total amount, and risk flags).
        If Human-in-the-Loop approval is enabled and the plan is risky, returns
        {"status":"approval_required","approval_id":...} until approved.
        """
        try:
            return await _run_execute(
                plan,
                approval_id=approval_id,
                dry_run=dry_run,
                headers=get_http_headers(include_all=True),
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    async def _run_save_action(
        name: str,
        description: str,
        input_schema: dict[str, JsonValue],
        plan: dict[str, JsonValue],
        tags: list[str] | None = None,
        account_id: str | None = None,
        *,
        headers: dict[str, str] | None = None,
        agent_override: AgentContext | None = None,
    ) -> dict[str, JsonValue]:
        t0 = time.perf_counter()
        ctx = AgentContext(name="default", role="admin")
        try:
            ctx = agent_override or agents.resolve_headers(headers)
            if cfg.admin_api_key and agent_override is None and ctx.agent_id is None:
                raise ValueError("Для save_action требуется токен агента или ключ администратора через HTTP API")
            if not ctx.policy.can_save_actions:
                raise ValueError(f"Роль '{ctx.role}' не имеет прав на создание кастомных действий (save_action)")
            target_account = str(account_id or ctx.account_id or DEFAULT_ACCOUNT_ID).strip() or DEFAULT_ACCOUNT_ID
            if ctx.agent_id is not None and target_account != ctx.account_id:
                raise ValueError("Ключ агента привязан к другому аккаунту")
            clean_tags = tuple(dict.fromkeys([*(tags or []), "Custom"]))
            action = CustomAction(
                name=name,
                description=description,
                tags=clean_tags,
                input_schema=dict(input_schema),
                plan=dict(plan),
                account_id=target_account,
            )
            tool = registry.register_action(action)
            if store is not None:
                store.save(action)
            res: dict[str, JsonValue] = {
                "saved": True,
                "name": tool.name,
                "source": tool.source,
                "account_id": action.account_id,
                "tags": list(tool.tags),
                "required_args": list(tool.input_schema.get("required", [])),
            }
            metrics.record_save_action(
                action.name,
                res,
                duration_ms=(time.perf_counter() - t0) * 1000,
                status="ok",
                agent_name=ctx.name,
                agent_role=ctx.role,
                account_id=action.account_id,
            )
            return res
        except ValueError as exc:
            metrics.record_save_action(
                name,
                None,
                duration_ms=(time.perf_counter() - t0) * 1000,
                status="error",
                error=str(exc),
                agent_name=ctx.name,
                agent_role=ctx.role,
                account_id=str(account_id or ctx.account_id or DEFAULT_ACCOUNT_ID),
            )
            raise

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
            return await _run_save_action(
                name,
                description,
                input_schema,
                plan,
                tags=tags,
                headers=get_http_headers(include_all=True),
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from None

    @mcp.resource("gateway://skill", mime_type="text/markdown")
    def merchant_skill_resource() -> str:
        """Downloadable Agent Skill guide for working with this gateway."""
        return _read_skill_markdown()

    @mcp.custom_route("/", methods=["GET"])
    async def index(_: Request) -> HTMLResponse:
        return HTMLResponse(UI_PATH.read_text(encoding="utf-8"))

    @mcp.custom_route("/assets/{asset_path:path}", methods=["GET"])
    async def assets(request: Request) -> Response:
        asset_path = request.path_params["asset_path"]
        parts = asset_path.split("/")
        if any(not part or part.startswith(".") or "\\" in part or "\x00" in part for part in parts):
            return Response(status_code=404)
        ui_dir = UI_PATH.parent.resolve()
        try:
            candidate = ui_dir.joinpath(*parts)
            if any(path.is_symlink() for path in (candidate, *candidate.parents) if path.is_relative_to(ui_dir)):
                return Response(status_code=404)
            target = candidate.resolve()
            if not target.is_relative_to(ui_dir):
                return Response(status_code=404)
            if any(part.startswith(".") for part in target.relative_to(ui_dir).parts):
                return Response(status_code=404)
            media_type = ASSET_MEDIA_TYPES.get(Path(asset_path).suffix)
            if not media_type or target.suffix != Path(asset_path).suffix or not target.is_file():
                return Response(status_code=404)
        except (OSError, RuntimeError, ValueError):
            return Response(status_code=404)
        headers = {
            "Cache-Control": "public, max-age=60",
            "X-Content-Type-Options": "nosniff",
        }
        if target.suffix == ".svg":
            headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
        return FileResponse(target, media_type=media_type, headers=headers)

    @mcp.custom_route("/ui", methods=["GET"])
    async def ui(_: Request) -> RedirectResponse:
        return RedirectResponse(url="/", status_code=307)

    @mcp.custom_route("/api/search", methods=["POST"])
    async def api_search(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Expected JSON object")
            acc_hint = _request_account_hint(request, body)
            if (not cfg.demo_mode and cfg.admin_api_key and not _has_admin_access(request)
                    and not request.headers.get("authorization")):
                return _require_admin(request)
            hdrs = dict(request.headers)
            if acc_hint:
                hdrs["x-account-id"] = acc_hint
            res = await _run_search(
                query=body.get("query"),
                names=body.get("names"),
                tag=body.get("tag"),
                method=body.get("method"),
                include_schemas=bool(body.get("include_schemas", False)),
                compact=bool(body.get("compact", False)),
                include_response_schema=bool(body.get("include_response_schema", False)),
                code=body.get("code"),
                headers=hdrs,
                agent_override=_http_admin_context(request, acc_hint),
            )
            return JSONResponse(res)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

    @mcp.custom_route("/api/execute", methods=["POST"])
    async def api_execute(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Expected JSON object")
            dry_run = body.get("dry_run") is True
            public_preview = (
                cfg.demo_mode and dry_run and not _has_admin_access(request)
                and not request.headers.get("authorization")
            )
            if not cfg.demo_mode:
                if (denied := _require_admin(request)) is not None:
                    return denied
            acc_hint = _request_account_hint(request, body)
            headers = dict(request.headers)
            requested_role = body.get("simulate_role") if dry_run else None
            if dry_run and requested_role is None:
                requested_role = headers.get("x-agent-role")
            if dry_run:
                headers.pop("x-agent-role", None)
            ctx = _http_admin_context(request, acc_hint)
            simulation = None
            if requested_role is not None:
                try:
                    if not isinstance(requested_role, str):
                        raise ValueError("simulate_role must be a string")
                    simulation = agents.get_role(requested_role)
                except ValueError as exc:
                    return JSONResponse({"error": str(exc)}, status_code=400)
                if acc_hint:
                    headers["x-account-id"] = acc_hint
                caller = ctx or agents.resolve_headers(headers)
                ctx = replace(caller, role=simulation.name, policy_obj=simulation)

            raw_plan = body["plan"] if "plan" in body else {
                key: value for key, value in body.items()
                if key not in {"dry_run", "approval_id", "account_id", "simulate_role"}
            }
            plan_obj = validate_plan(raw_plan)
            approval_id = body.get("approval_id")
            if approval_id is not None and not isinstance(approval_id, str):
                raise ValueError("approval_id must be a string")
            try:
                res = await _run_execute(
                    plan_obj,
                    approval_id=approval_id,
                    dry_run=dry_run,
                    agent_override=ctx,
                    public_preview=public_preview and simulation is None,
                    # A simulated policy can grant broader access than the caller has.
                    offline=simulation is not None,
                    headers=headers,
                )
            except ScopeDenied as exc:
                if simulation is None:
                    raise
                reason = str(exc)
                return JSONResponse({
                    "ok": False, "dry_run": True, "blocked_by_rbac": True, "error": reason,
                    "effective_role": simulation.name, "simulated_role": simulation.name,
                    "rbac_decision": {
                        "allowed": False, "reason": reason, "role_limit_minor": simulation.max_amount_minor,
                    },
                }, status_code=403)
            if simulation is not None:
                res.update({
                    "ok": True, "effective_role": simulation.name, "simulated_role": simulation.name,
                    "rbac_decision": {"allowed": True, "role_limit_minor": simulation.max_amount_minor},
                })
            return JSONResponse(res)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

    @mcp.custom_route("/api/demo/run", methods=["POST"])
    async def run_demo(request: Request) -> JSONResponse:
        if not cfg.demo_mode:
            if (denied := _require_admin(request, allow_unconfigured=False)) is not None:
                return denied
        try:
            body = await request.json()
            scenario = body.get("scenario") if isinstance(body, dict) else None
            if not isinstance(scenario, str) or scenario not in SCENARIOS:
                raise ValueError("Неизвестный сценарий")
            raw_account = request.headers.get("x-account-id", "").strip()
            account_id = normalize_account_id(raw_account) if raw_account else DEFAULT_ACCOUNT_ID
        except ValueError as exc:
            return JSONResponse({"error": str(exc), "available_scenarios": list(SCENARIOS)}, status_code=400)

        authorization = request.headers.get("authorization", "").strip()
        admin_bearer = bool(cfg.admin_api_key) and verify_admin_request(request, cfg.admin_api_key)
        if cfg.demo_mode and authorization.lower().startswith("bearer ") and not admin_bearer:
            try:
                agent = agents.resolve_headers(dict(request.headers))
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=401)
            if raw_account and account_id != agent.account_id:
                return JSONResponse({"error": "Ключ агента привязан к другому аккаунту"}, status_code=403)
            account_id = agent.account_id

        started = time.perf_counter()
        target = _account_registry(account_id)
        ctx = AgentContext(name="demo", role="analyst" if cfg.demo_mode else "admin", account_id=account_id)
        title, description = SCENARIOS[scenario]
        mode = "search" if scenario == "catalog_search" else "dry_run"
        steps = []
        raw: dict[str, Any] = {}
        amount_minor = 0
        requires_approval = False
        risk_flags = []
        ok = True
        try:
            if mode == "search":
                result = await _run_search(query="payment|refund|receipt", compact=True, agent_override=ctx)
                payload_bytes, _ = estimate_tokens(result)
                raw = {
                    **result,
                    "payload_bytes": payload_bytes,
                    "source_counts": {
                        label: sum(tool["source"] == source for tool in result["result"])
                        for label, source in (("official_mcp", "upstream_mcp"), ("openapi", "openapi"))
                    },
                }
            else:
                plan = build_demo_plan(scenario, target)
                raw["plan"] = plan
                report = await _run_execute(
                    validate_plan(plan), dry_run=True, agent_override=ctx,
                    public_preview=True, offline=True,
                )
                raw.update(report)
                impact = report["summary"]
                amount_minor = impact["total_amount_minor"]
                requires_approval = impact["would_require_approval"]
                risk_flags = list(dict.fromkeys(
                    reason for mutation in report["planned_mutations"] for reason in mutation["risk_reasons"]
                ))
                steps = [{
                    "id": step["step_id"],
                    "tool": step["tool"],
                    "source": target.get(step["tool"]).source,
                    "status": step["action"],
                    "detail": (
                        "Чтение пропущено в автономном предпросмотре."
                        if step["action"] == "skipped_offline_read" else step.get("error") or step.get("path", "")
                    ),
                } for step in report["step_trace"]]
                raw.update(
                    total_amount_minor=amount_minor, would_require_approval=requires_approval,
                    risk_flags=risk_flags, steps=steps,
                )
        except ValueError as exc:
            raw["error"] = str(exc)
            ok = False

        snapshot = metrics.snapshot(registry, await _gateway_tools_schema(), account_id=account_id)
        comparison = snapshot["comparison"]
        if mode == "search":
            raw["tokens_saved_round"] = comparison["per_round_saved_tokens"]
        return JSONResponse({
            "scenario": scenario,
            "title": title,
            "description": description,
            "mode": mode,
            "ok": ok,
            "duration_ms": round((time.perf_counter() - started) * 1000, 2),
            "summary": {
                "steps_count": len(steps),
                "amount_minor": amount_minor,
                "amount_rub": amount_minor / 100,
                "requires_approval": requires_approval,
                "risk_flags": risk_flags,
                "naive_tokens": comparison["naive_tokens"],
                "gateway_tokens": comparison["gateway_tokens"],
                "round_saved_tokens": comparison["per_round_saved_tokens"],
                "session_net_saved_tokens": snapshot["totals"]["net_tokens_saved"],
            },
            "steps": steps,
            "raw": raw,
        })

    @mcp.custom_route("/api/actions", methods=["POST"])
    async def api_save_action(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Expected JSON object")
            acc_hint = _request_account_hint(request, body)
            if (denied := _require_admin_or_account(request, acc_hint)) is not None:
                return denied
            target_acc = acc_hint or DEFAULT_ACCOUNT_ID
            res = await _run_save_action(
                name=str(body.get("name", "")),
                description=str(body.get("description", "")),
                input_schema=dict(body.get("input_schema") or {}),
                plan=dict(body.get("plan") or {}),
                tags=body.get("tags"),
                account_id=target_acc,
                headers=dict(request.headers),
                agent_override=_http_admin_context(request, target_acc),
            )
            return JSONResponse(res)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

    @mcp.custom_route("/skill", methods=["GET"])
    async def skill(_: Request) -> PlainTextResponse:
        return PlainTextResponse(
            _read_skill_markdown(),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'inline; filename="SKILL.md"'},
        )

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({
            **manager.status(),
            "demo_mode": cfg.demo_mode,
            "rest_auth_configured": rest_auth_configured,
        })

    @mcp.custom_route("/ready", methods=["GET"])
    async def ready(_: Request) -> JSONResponse:
        if not is_started or not registry.list_openapi():
            return JSONResponse({"ready": False, "tools": 0}, status_code=503)
        return JSONResponse(
            {
                "ready": True,
                "openapi_tools": len(registry.list_openapi()),
                "total_tools": len(registry.list()),
            }
        )

    @mcp.custom_route("/auth/status", methods=["GET"])
    async def auth_status(_: Request) -> JSONResponse:
        return JSONResponse(
            {
                "admin_auth_enabled": bool(cfg.admin_api_key),
                "strict_agent_auth": agents.strict_auth,
                "persistence_enabled": storage is not None,
                "dedup_window_secs": cfg.dedup_window_secs,
                "rate_limit_rpm": cfg.rate_limit_rpm,
                "webhook_secret_enabled": bool(cfg.webhook_secret),
                "webhook_cidr_restricted": bool(allowed_webhook_cidrs),
            }
        )

    @mcp.custom_route("/catalog", methods=["GET"])
    async def catalog(_: Request) -> JSONResponse:
        return JSONResponse(manager.catalog_view())

    @mcp.custom_route("/accounts", methods=["GET"])
    async def list_public_accounts(_: Request) -> JSONResponse:
        return JSONResponse({"accounts": accounts_reg.list_accounts(), "default_account_id": DEFAULT_ACCOUNT_ID})

    @mcp.custom_route("/accounts/login", methods=["POST"])
    async def passwordless_account_login(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Expected JSON object")
            acc, created = accounts_reg.login_or_create(
                str(body.get("nickname", "")),
                str(body.get("label", "")),
            )
            return JSONResponse(
                {"account": acc.to_dict(), "created": created},
                status_code=201 if created else 200,
            )
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

    @mcp.custom_route("/admin/accounts", methods=["GET", "POST"])
    async def admin_accounts(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            if cfg.demo_mode and request.method == "GET":
                return JSONResponse({"accounts": []})
            return denied
        if request.method == "POST":
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object")
                acc, created = accounts_reg.upsert_account(
                    str(body.get("nickname", "")),
                    str(body.get("label", "")),
                )
                return JSONResponse(
                    {"account": acc.to_dict(), "created": created},
                    status_code=201 if created else 200,
                )
            except (TypeError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)

        gw_schema = await _gateway_tools_schema()
        all_agents = agents.list_agents()
        enriched = []
        for acc_dict in accounts_reg.list_accounts():
            acc_id = acc_dict["id"]
            stats = metrics.account_stats(acc_id, registry, gw_schema)
            actions_count = sum(1 for a in registry.list_actions() if a.account_id == acc_id)
            agents_count = sum(1 for ag in all_agents if ag.get("account_id") == acc_id and not ag.get("from_env"))
            enriched.append(
                {
                    **acc_dict,
                    "actions_count": actions_count,
                    "agents_count": agents_count,
                    **stats,
                }
            )
        return JSONResponse({"accounts": enriched})

    @mcp.custom_route("/admin/accounts/{account_id}", methods=["DELETE"])
    async def admin_delete_account(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            return denied
        try:
            acc_id = normalize_account_id(request.path_params["account_id"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not accounts_reg.exists(acc_id):
            return JSONResponse({"error": f"Неизвестный аккаунт: {acc_id}"}, status_code=404)
        removed_actions = registry.remove_actions_for_account(acc_id)
        if store is not None:
            store.delete_for_account(acc_id)
        removed_agents = agents.delete_agents_for_account(acc_id)
        metrics.reset_account(acc_id)
        accounts_reg.delete_account(acc_id)
        return JSONResponse(
            {
                "deleted": acc_id,
                "removed_actions": removed_actions,
                "removed_agents": removed_agents,
            }
        )

    @mcp.custom_route("/admin/accounts/{account_id}/reset", methods=["POST"])
    async def admin_reset_single_account(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            return denied
        try:
            acc_id = normalize_account_id(request.path_params["account_id"])
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not accounts_reg.exists(acc_id):
            return JSONResponse({"error": f"Неизвестный аккаунт: {acc_id}"}, status_code=404)
        removed_actions = registry.remove_actions_for_account(acc_id)
        if store is not None:
            store.delete_for_account(acc_id)
        metrics.reset_account(acc_id)
        return JSONResponse({"reset": acc_id, "removed_actions": removed_actions})

    @mcp.custom_route("/actions", methods=["GET"])
    async def list_actions(request: Request) -> JSONResponse:
        acc_filter = _request_account_hint(request)
        all_actions = registry.list_actions()
        filtered_actions = [
            action.to_dict()
            for action in all_actions
            if not acc_filter or action.account_id in {acc_filter, "*"}
        ]
        return JSONResponse(
            {
                "actions": filtered_actions,
                "count": len(filtered_actions),
                "total_count": len(all_actions),
                "accounts": accounts_reg.list_accounts(),
            }
        )

    @mcp.custom_route("/actions/{name}", methods=["DELETE"])
    async def delete_action(request: Request) -> JSONResponse:
        acc_hint = _request_account_hint(request)
        if (denied := _require_admin_or_account(request, acc_hint)) is not None:
            return denied
        name = request.path_params["name"]
        acc_scope = acc_hint if acc_hint else None
        try:
            removed_mem = registry.remove_action(name, account_id=acc_scope)
            removed_disk = store.delete(name, account_id=acc_scope) if store is not None else False
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not (removed_mem or removed_disk):
            return JSONResponse({"error": f"Unknown custom action: {name}"}, status_code=404)
        return JSONResponse({"deleted": name, "account_id": acc_scope})

    @mcp.custom_route("/roles", methods=["GET", "POST"])
    async def list_roles(request: Request) -> JSONResponse:
        if request.method == "POST":
            if (denied := _require_admin(request)) is not None:
                return denied
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object")
                max_amt_raw = body.get("max_amount_minor")
                max_amt = int(max_amt_raw) if max_amt_raw not in (None, "") else None
                rp = agents.upsert_custom_role(
                    name=str(body.get("name", "")),
                    label=str(body.get("label", "")),
                    description=str(body.get("description", "")),
                    allowed_methods=body.get("allowed_methods") or ("GET",),
                    allowed_tools=body.get("allowed_tools") or (),
                    denied_tools=body.get("denied_tools") or (),
                    can_save_actions=bool(body.get("can_save_actions", False)),
                    max_amount_minor=max_amt,
                )
                return JSONResponse({"role": rp.to_dict()}, status_code=201)
            except (TypeError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)

        roles_out = []
        for policy_obj in agents.all_roles().values():
            allowed_count = sum(
                1 for tool in registry.list() if tool_allowed_for_role(tool, policy_obj, registry)[0]
            )
            roles_out.append({**policy_obj.to_dict(), "allowed_tools_count": allowed_count})
        return JSONResponse({"roles": roles_out, "strict_auth": agents.strict_auth})

    @mcp.custom_route("/roles/{role_name}", methods=["DELETE"])
    async def delete_custom_role(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            return denied
        role_name = request.path_params["role_name"]
        try:
            removed = agents.delete_custom_role(role_name)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not removed:
            return JSONResponse({"error": f"Unknown custom role: {role_name}"}, status_code=404)
        return JSONResponse({"deleted": role_name})

    @mcp.custom_route("/agents", methods=["GET", "POST"])
    async def manage_agents(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            if cfg.demo_mode and request.method == "GET":
                return JSONResponse({"agents": [], "strict_auth": agents.strict_auth})
            return denied
        if request.method == "POST":
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object")
                max_amt_raw = body.get("max_amount_minor")
                max_amt = int(max_amt_raw) if max_amt_raw not in (None, "") else None
                raw_acc = str(body.get("account_id") or DEFAULT_ACCOUNT_ID)
                acc_obj, _ = accounts_reg.login_or_create(raw_acc)
                ident = agents.create_agent(
                    str(body.get("name", "")),
                    str(body.get("role", "")),
                    account_id=acc_obj.id,
                    allowed_tools=body.get("allowed_tools"),
                    denied_tools=body.get("denied_tools"),
                    max_amount_minor=max_amt,
                )
                return JSONResponse({"agent": ident.public_dict(), "token": ident.token}, status_code=201)
            except (TypeError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
        return JSONResponse({"agents": agents.list_agents(), "strict_auth": agents.strict_auth})

    @mcp.custom_route("/agents/{agent_id}", methods=["DELETE"])
    async def revoke_agent(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            return denied
        agent_id = request.path_params["agent_id"]
        try:
            removed = agents.delete_agent(agent_id)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not removed:
            return JSONResponse({"error": f"Unknown agent_id: {agent_id}"}, status_code=404)
        return JSONResponse({"deleted": agent_id})

    @mcp.custom_route("/packs", methods=["GET"])
    async def get_packs(request: Request) -> JSONResponse:
        acc_id = _request_account_hint(request)
        return JSONResponse({"packs": list_packs(registry, account_id=acc_id)})

    @mcp.custom_route("/packs/{pack_id}/install", methods=["POST"])
    async def install_pack_route(request: Request) -> JSONResponse:
        pack_id = request.path_params["pack_id"]
        body: dict[str, Any] = {}
        raw = await request.body()
        if raw:
            try:
                parsed = await request.json()
                if isinstance(parsed, dict):
                    body = parsed
            except ValueError:
                pass
        acc_hint = _request_account_hint(request, body)
        public_demo = cfg.demo_mode and not _has_admin_access(request)
        if not public_demo and (denied := _require_admin_or_account(request, acc_hint)) is not None:
            return denied
        acc_id = acc_hint or DEFAULT_ACCOUNT_ID
        if public_demo and not accounts_reg.exists(acc_id):
            return JSONResponse({"error": "Unknown account"}, status_code=404)
        try:
            report = install_pack(pack_id, registry, store, account_id=acc_id, preserve_existing=public_demo)
            return JSONResponse(report)
        except ValueError as exc:
            status = 404 if "Неизвестный пакет" in str(exc) else 422
            return JSONResponse({"error": str(exc)}, status_code=status)

    @mcp.custom_route("/openapi/custom", methods=["GET", "POST"])
    async def custom_openapi_overlay(request: Request) -> JSONResponse:
        if request.method == "POST":
            if (denied := _require_admin(request)) is not None:
                return denied
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object")
                res = await manager.add_overlay_op(
                    method=str(body.get("method", "GET")),
                    path=str(body.get("path", "")),
                    operation_id=str(body.get("operation_id", "")),
                    summary=str(body.get("summary", "")),
                    tag=str(body.get("tag", "Dynamic OpenAPI")),
                    query_params=body.get("query_params"),
                    body_fields=body.get("body_fields"),
                    raw_operation=body.get("raw_operation"),
                )
                return JSONResponse(res, status_code=201)
            except (TypeError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
        return JSONResponse({"items": manager.list_overlay_ops()})

    @mcp.custom_route("/openapi/custom/{operation_id}", methods=["DELETE"])
    async def delete_custom_openapi_overlay(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            return denied
        op_id = request.path_params["operation_id"]
        res = await manager.remove_overlay_op(op_id)
        if res is None:
            return JSONResponse({"error": f"Unknown dynamic OpenAPI operation: {op_id}"}, status_code=404)
        return JSONResponse(res)

    @mcp.custom_route("/admin/reset", methods=["POST"])
    async def admin_reset(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            return denied
        manager.clear_overlay()
        registry.clear_actions()
        if store is not None:
            store.clear_all()
        agents.reset()
        accounts_reg.reset()
        webhooks.clear_all()
        approvals.clear_all()
        metrics.reset()
        if storage is not None:
            storage.reset_all()
            accounts_reg.reset()
        policy.enabled = cfg.require_approval
        policy.amount_threshold = cfg.approval_amount_threshold
        mock_reset = "skipped"
        mock_url = httpx.URL(cfg.rest_base_url)
        if mock_url.scheme == "http" and mock_url.host in {"127.0.0.1", "localhost", "mock_api"}:
            try:
                response = await http.post(f"{cfg.rest_base_url.rstrip('/')}/_demo/reset", timeout=2.0)
                response.raise_for_status()
                mock_reset = "ok"
            except (httpx.HTTPError, OSError):
                mock_reset = "error"
        await manager.reload(force=True, include_upstream=True)
        return JSONResponse(
            {
                "reset": True,
                "mock_reset": mock_reset,
                "tools": len(registry.list()),
                "openapi_tools": len(registry.list_openapi()),
                "upstream_mcp_tools": len(registry.list_upstream()),
            }
        )

    @mcp.custom_route("/webhooks/rules", methods=["GET", "POST"])
    async def webhook_rules(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            if cfg.demo_mode and request.method == "GET":
                return JSONResponse({"rules": []})
            return denied
        if request.method == "POST":
            try:
                body = await request.json()
                if not isinstance(body, dict):
                    raise ValueError("Expected JSON object")
                acc_id = _request_account_hint(request, body) or DEFAULT_ACCOUNT_ID
                action_name = str(body.get("action_name", "")).strip()
                _account_registry(acc_id).get(action_name)
                rule = webhooks.add_rule(
                    event=str(body.get("event", "")),
                    action_name=action_name,
                    argument_mapping=dict(body.get("argument_mapping") or {}),
                    dry_run=bool(body.get("dry_run", False)),
                    enabled=bool(body.get("enabled", True)),
                    account_id=acc_id,
                )
                return JSONResponse({"rule": rule.to_dict()}, status_code=201)
            except (TypeError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
        acc_filter = _request_account_hint(request)
        return JSONResponse({"rules": webhooks.list_rules(account_id=acc_filter)})

    @mcp.custom_route("/webhooks/rules/{rule_id}", methods=["DELETE"])
    async def delete_webhook_rule(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            return denied
        rule_id = request.path_params["rule_id"]
        if not webhooks.delete_rule(rule_id):
            return JSONResponse({"error": f"Unknown rule_id: {rule_id}"}, status_code=404)
        return JSONResponse({"deleted": rule_id})

    @mcp.custom_route("/webhooks/log", methods=["GET"])
    async def webhook_log(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            if cfg.demo_mode and request.method == "GET":
                return JSONResponse({"deliveries": []})
            return denied
        acc_filter = _request_account_hint(request)
        return JSONResponse({"deliveries": webhooks.list_deliveries(account_id=acc_filter)})

    @mcp.custom_route("/webhooks/simulate", methods=["POST"])
    async def simulate_webhook(request: Request) -> JSONResponse:
        """Admin-only webhook simulator: matching rules always run with dry_run=true.

        It never performs mutations, so it does not need the YooKassa CIDR/secret check
        and cannot be used to bypass it for live execution.
        """
        if (denied := _require_admin(request)) is not None:
            return denied
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected JSON payload"}, status_code=400)
        acc_filter = _request_account_hint(request)
        try:
            report = await webhooks.process_webhook(
                payload, run_execute_fn=_run_execute, force_dry_run=True, account_id=acc_filter,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return JSONResponse({**report, "simulated": True, "dry_run": True})

    @mcp.custom_route("/webhooks/yookassa", methods=["POST"])
    async def receive_yookassa_webhook(request: Request) -> JSONResponse:
        ok, reason = verify_webhook_request(
            request,
            secret=cfg.webhook_secret,
            allowed_cidrs=allowed_webhook_cidrs,
            trust_proxy_headers=cfg.trust_proxy_headers,
            trusted_proxies=trusted_proxies,
        )
        if not ok:
            return JSONResponse({"error": reason}, status_code=403)
        if cfg.demo_mode and not (cfg.webhook_secret or allowed_webhook_cidrs):
            if (denied := _require_admin(request)) is not None:
                return denied
        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected JSON payload"}, status_code=400)
        try:
            report = await webhooks.process_webhook(payload, run_execute_fn=_run_execute)
            return JSONResponse(report)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

    @mcp.custom_route("/policy", methods=["GET", "POST"])
    async def policy_route(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            if cfg.demo_mode and request.method == "GET":
                return JSONResponse({"enabled": policy.enabled, "amount_threshold": policy.amount_threshold})
            return denied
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
            if storage is not None:
                storage.save_policy(policy.enabled, policy.amount_threshold)
        return JSONResponse({"enabled": policy.enabled, "amount_threshold": policy.amount_threshold})

    @mcp.custom_route("/approvals", methods=["GET"])
    async def list_approvals(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            if cfg.demo_mode and request.method == "GET":
                return JSONResponse({"approvals": [], "pending_count": 0})
            return denied
        return JSONResponse({"approvals": approvals.list_all(), "pending_count": approvals.pending_count()})

    @mcp.custom_route("/approvals/{approval_id}/approve", methods=["POST"])
    async def approve_action(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            return denied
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
            result = await _run_execute(
                validate_plan(item.plan), approval_id=item.id,
                agent_override=AgentContext(name="admin", role="admin", account_id=item.account_id),
            )
            return JSONResponse({"approval": item.to_dict(), "result": result})
        except ValueError as exc:
            status = 422 if item.status == "failed" else 409
            return JSONResponse({"approval": item.to_dict(), "error": str(exc)}, status_code=status)

    @mcp.custom_route("/approvals/{approval_id}/reject", methods=["POST"])
    async def reject_action(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            return denied
        approval_id = request.path_params["approval_id"]
        try:
            item = approvals.reject(approval_id)
        except ValueError as exc:
            status = 404 if "Unknown" in str(exc) else 409
            return JSONResponse({"error": str(exc)}, status_code=status)
        return JSONResponse({"approval": item.to_dict()})

    @mcp.custom_route("/metrics", methods=["GET"])
    async def get_metrics(request: Request) -> JSONResponse:
        acc_id = _request_account_hint(request)
        gw_schema = await _gateway_tools_schema()
        return JSONResponse(metrics.snapshot(registry, gw_schema, account_id=acc_id))

    @mcp.custom_route("/api/dashboard", methods=["GET"])
    async def dashboard(request: Request) -> JSONResponse:
        account_id = _request_account_hint(request) or DEFAULT_ACCOUNT_ID
        admin = _has_admin_access(request)
        if request.headers.get("authorization") and not admin:
            try:
                ctx = agents.resolve_headers(dict(request.headers))
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=401)
            if _request_account_hint(request) and account_id != ctx.account_id:
                return JSONResponse({"error": "Ключ агента привязан к другому аккаунту"}, status_code=403)
            account_id = ctx.account_id

        def project(item: dict[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
            return {key: item[key] for key in fields if key in item}

        target = _account_registry(account_id)
        snapshot = metrics.snapshot(registry, await _gateway_tools_schema(), account_id=account_id)
        events = [
            project(event, ("id", "timestamp", "account_id", "kind", "status", "rest_calls",
                            "roundtrips_saved", "duration_ms", "returned_bytes", "returned_tokens", "saved_tokens"))
            for event in snapshot["events"]
        ]
        snapshot["events"] = events
        manager_status = manager.status()
        health_data = project(
            manager_status, ("status", "openapi_tools", "upstream_mcp_tools", "overlay_tools", "spec_hash",
                               "reload_count", "last_reload_at", "last_checked_at"),
        )
        tools = [
            project(item, ("name", "source", "method", "path", "summary", "tags", "required_args",
                           "covered_by_official_mcp", "official_mcp_tool"))
            for item in target.catalog_summary()
        ]
        health_data.update(
            rest_auth_configured=rest_auth_configured,
            demo_mode=cfg.demo_mode,
            tools=len(tools),
            custom_actions=len(target.list_actions()),
            openapi_error=bool(manager_status["last_error"]),
            upstream_configured=bool(cfg.upstream_mcp_url),
            upstream_unavailable=bool(manager_status["upstream_error"]),
            rest_base_v3=cfg.rest_base_url.rstrip("/").endswith("/v3"),
        )
        return JSONResponse({
            "status": health_data["status"],
            "health": health_data,
            "rest_auth_configured": rest_auth_configured,
            "admin_auth_enabled": bool(cfg.admin_api_key),
            "admin_unlocked": admin,
            "demo_mode": cfg.demo_mode,
            "account_id": account_id,
            "metrics": snapshot,
            "mapping_summary": {"count": len(tools), "spec_hash": manager.spec_hash, "tools": tools},
            "packs": list_packs(target, account_id=account_id),
            "actions": [
                project(action.to_dict(), ("name", "account_id", "tags")) for action in target.list_actions()
            ],
            "approvals": [
                project(item, ("id", "account_id", "status", "created_at", "resolved_at"))
                for item in approvals.list_all() if admin and item["account_id"] == account_id
            ],
            "policy": {"enabled": policy.enabled, "amount_threshold": policy.amount_threshold},
            "roles": [
                project(role.to_dict(), ("name", "label", "description", "allowed_methods", "allowed_tools",
                                         "can_save_actions", "max_amount_minor", "builtin"))
                for role in agents.all_roles().values()
            ],
            "agents": [
                project(item, ("id", "role", "account_id", "name", "created_at", "from_env",
                               "allowed_tools", "denied_tools", "max_amount_minor"))
                for item in agents.list_agents() if admin and item["account_id"] == account_id
            ],
            "webhooks_rules": [
                project(item, ("id", "event", "action_name", "account_id", "enabled", "dry_run"))
                for item in webhooks.list_rules(account_id=account_id)
            ] if admin else [],
            "webhooks_events": [
                project(item, ("id", "timestamp", "event", "rule_id", "action_name", "account_id", "status", "dry_run", "simulated"))
                for item in webhooks.list_deliveries(account_id=account_id)
            ] if admin else [],
            "overlay_ops": manager.list_overlay_ops(),
            "accounts": [item for item in accounts_reg.list_accounts() if item["id"] == account_id],
            "events": events,
        })

    @mcp.custom_route("/mapping", methods=["GET"])
    async def get_mapping(request: Request) -> JSONResponse:
        ctx = _http_admin_context(request, _request_account_hint(request))
        if ctx is None:
            try:
                agent = agents.resolve_headers(dict(request.headers))
            except ValueError:
                agent = None
            if agent is not None and agent.agent_id is not None:
                ctx = agent

        target_reg = (
            registry.for_account(ctx.account_id, include_shared=False)
            if ctx is not None else registry.filtered(lambda tool: tool.source != "custom")
        )
        actions_by_name = {action.name: action for action in target_reg.list_actions()}
        added_set = set(manager.last_diff.get("added", []))
        overlay_ids = {op["operation_id"] for op in manager.list_overlay_ops()}
        items: list[dict[str, JsonValue]] = []
        for tool in target_reg.list():
            schema_bytes, schema_tokens = metrics.tool_schema_size(target_reg, tool)
            entry: dict[str, JsonValue] = {
                "source": tool.source,
                **target_reg.official_mcp_coverage(tool),
                "name": tool.name,
                "method": tool.method,
                "path": tool.path,
                "operation_id_explicit": tool.operation_id_explicit,
                "tags": list(tool.tags),
                "description": tool.description,
                "required_args": list(tool.input_schema.get("required", [])),
                "has_body": tool.has_body,
                "parameters": [
                    {
                        "argument": p.argument,
                        "name": p.name,
                        "location": p.location,
                        "style": p.style,
                        "required": p.required,
                        "auto_idempotence": p.auto_idempotence,
                    }
                    for p in tool.parameters
                ],
                "schema_bytes": schema_bytes,
                "schema_tokens": schema_tokens,
                "input_schema": tool.input_schema,
                "response_schema": tool.response_schema,
                "is_new": tool.name in added_set,
                "is_overlay": tool.name in overlay_ids,
            }
            if tool.name in actions_by_name:
                entry["plan"] = actions_by_name[tool.name].plan
                entry["account_id"] = actions_by_name[tool.name].account_id
            items.append(entry)
        return JSONResponse(
            {
                "items": items,
                "count": len(items),
                "spec_hash": manager.spec_hash,
                "source_uri": manager.source,
                "last_diff": manager.last_diff,
                "overlay_ops": manager.list_overlay_ops(),
                "accounts": accounts_reg.list_accounts(),
            },
            headers={"Cache-Control": "no-store"},
        )

    @mcp.custom_route("/reload", methods=["POST"])
    async def reload(request: Request) -> JSONResponse:
        if (denied := _require_admin(request)) is not None:
            return denied
        t0 = time.perf_counter()
        try:
            report = await manager.reload(force=True, include_upstream=True)
            metrics.record_reload(report, duration_ms=(time.perf_counter() - t0) * 1000, status="ok")
            return JSONResponse(report)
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
            LOGGER.exception("Catalog reload failed")
            metrics.record_reload({}, duration_ms=(time.perf_counter() - t0) * 1000, status="error", error=str(exc))
            return JSONResponse({"error": "Reload failed. See gateway logs."}, status_code=422)

    http_app = mcp.http_app(path="/mcp", transport="streamable-http", stateless_http=True, json_response=True)
    secured_app = ProductionMiddleware(
        http_app,
        rate_limit_rpm=cfg.rate_limit_rpm,
        trust_proxy_headers=cfg.trust_proxy_headers,
        trusted_proxies=trusted_proxies,
    )
    return CORSMiddleware(
        secured_app,
        allow_origins=[origin.strip() for origin in cfg.cors_allow_origins.split(",") if origin.strip()],
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Admin-Key", "X-Account-Id", "X-Agent-Role",
                       "X-Agent-Name", "Mcp-Session-Id", "MCP-Protocol-Version", "Last-Event-ID"],
        expose_headers=["Mcp-Session-Id"],
    )


app = create_gateway(config=GatewayConfig.from_env())
