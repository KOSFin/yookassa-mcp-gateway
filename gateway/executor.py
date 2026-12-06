"""Validate declarative multi-action plans and resolve references, templates, loops, inputs, and conditions."""

from __future__ import annotations

import json
import re
from typing import Callable, TYPE_CHECKING, Annotated, Any, Iterator, Literal

from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, ValidationInfo, field_validator, model_validator

if TYPE_CHECKING:
    from gateway.policy import ApprovalPolicy
    from gateway.compiler import Tool
    from gateway.registry import ToolRegistry

MAX_STEPS = 50
MAX_FOREACH_ITEMS = 50
MAX_TOTAL_CALLS = 100
MAX_ACTION_DEPTH = 4
READ_ONLY_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_SIMULATED_PREFIX = "<simulated:"

StepID = Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$")]
_TEMPLATE_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
_UNRESOLVED = object()


def _parse_dotted_path(path: str, label: str = "$ref") -> list[str]:
    if not isinstance(path, str) or not path or not all(path.split(".")):
        raise ValueError(f'A {label} expression must be a non-empty dotted path like "step.field"')
    return path.split(".")


def _parse_template_placeholders(template: str) -> Iterator[tuple[str, str]]:
    """Yield ('item'|'input'|'step', path) for each placeholder in template."""
    for match in _TEMPLATE_PLACEHOLDER.finditer(template):
        expr = match.group(1)
        if expr == "@item":
            yield ("item", "")
        elif expr.startswith("@item."):
            sub = expr[len("@item.") :]
            _parse_dotted_path(sub, "@item")
            yield ("item", sub)
        elif expr.startswith("@input."):
            sub = expr[len("@input.") :]
            _parse_dotted_path(sub, "@input")
            yield ("input", sub)
        else:
            _parse_dotted_path(expr, "$template")
            yield ("step", expr)


def _walk_expressions(value: JsonValue) -> Iterator[tuple[str, Any]]:
    """Yield ('ref'|'item'|'input'|'template', payload)."""
    if isinstance(value, dict):
        if "$ref" in value:
            if not set(value).issubset({"$ref", "default"}):
                raise ValueError('A $ref object may only contain "$ref" and optional "default"')
            yield ("ref", _parse_dotted_path(value["$ref"], "$ref"))
            if "default" in value:
                yield from _walk_expressions(value["default"])
        elif "$item" in value:
            if not set(value).issubset({"$item", "default"}):
                raise ValueError('An $item object may only contain "$item" and optional "default"')
            item_path = value["$item"]
            if not isinstance(item_path, str):
                raise ValueError('"$item" must be a string path (or "" for the current element)')
            if item_path != "":
                _parse_dotted_path(item_path, "$item")
            yield ("item", item_path)
            if "default" in value:
                yield from _walk_expressions(value["default"])
        elif "$input" in value:
            if not set(value).issubset({"$input", "default"}):
                raise ValueError('An $input object may only contain "$input" and optional "default"')
            input_path = value["$input"]
            _parse_dotted_path(input_path, "$input")
            yield ("input", input_path)
            if "default" in value:
                yield from _walk_expressions(value["default"])
        elif "$template" in value:
            if set(value) != {"$template"} or not isinstance(value["$template"], str):
                raise ValueError('A $template object must have the form {"$template": "..."}')
            yield ("template", value["$template"])
        else:
            for item in value.values():
                yield from _walk_expressions(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_expressions(item)


class RefExpr(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ref: str = Field(alias="$ref")

    @field_validator("ref")
    @classmethod
    def check_ref(cls, value: str) -> str:
        _parse_dotted_path(value, "$ref")
        return value


class WhenCondition(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ref: str
    eq: JsonValue = None
    neq: JsonValue = None
    in_values: list[JsonValue] | None = Field(default=None, alias="in")
    exists: bool | None = None

    @field_validator("ref")
    @classmethod
    def check_ref(cls, value: str) -> str:
        _parse_dotted_path(value, "when.ref")
        return value

    @model_validator(mode="after")
    def check_operator(self) -> "WhenCondition":
        ops = self.model_fields_set & {"eq", "neq", "in_values", "exists"}
        if len(ops) != 1:
            raise ValueError('when must specify exactly one operator: "eq", "neq", "in", or "exists"')
        if "in_values" in ops and self.in_values is None:
            raise ValueError("when.in must be a list of values")
        if "exists" in ops and not isinstance(self.exists, bool):
            raise ValueError("when.exists must be a boolean")
        return self


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: StepID
    tool: Annotated[str, Field(min_length=1)]
    arguments: dict[str, JsonValue] = Field(
        default_factory=dict,
        description=(
            'Arguments from the tool input schema. Supports {"$ref":"step.field"}, '
            '{"$item":"field"} inside for_each, {"$input":"param"} in custom actions, '
            'and {"$template":"text {step.field}"}.'
        ),
    )
    when: WhenCondition | None = None
    for_each: RefExpr | None = None
    on_error: Literal["stop", "continue"] | None = None


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    steps: list[Step] = Field(min_length=1, max_length=MAX_STEPS)
    return_steps: list[StepID] = Field(alias="return", min_length=1, max_length=MAX_STEPS)
    on_error: Literal["stop", "continue"] = "stop"

    @model_validator(mode="after")
    def check_dependencies(self, info: ValidationInfo) -> "Plan":
        input_keys: set[str] | None = (info.context or {}).get("input_keys")
        completed: set[str] = set()
        for step in self.steps:
            if step.id in completed:
                raise ValueError(f"Duplicate step id: {step.id}")
            if step.when is not None:
                step_ref = step.when.ref.split(".")[0]
                if step_ref not in completed:
                    raise ValueError(f"when.ref must name an earlier step: {step_ref}")
            if step.for_each is not None:
                loop_ref = step.for_each.ref.split(".")[0]
                if loop_ref not in completed:
                    raise ValueError(f"for_each.$ref must name an earlier step: {loop_ref}")
            for kind, payload in _walk_expressions(step.arguments):
                if kind == "ref":
                    if payload[0] not in completed:
                        raise ValueError(f"Reference must name an earlier step: {payload[0]}")
                elif kind == "item":
                    if step.for_each is None:
                        raise ValueError("$item can only be used in a step with for_each")
                elif kind == "input":
                    if input_keys is None:
                        raise ValueError("$input is only allowed inside custom action plans")
                    root_key = payload.split(".")[0]
                    if root_key not in input_keys:
                        raise ValueError(f"Unknown $input parameter: {root_key}")
                elif kind == "template":
                    for ph_kind, ph_val in _parse_template_placeholders(payload):
                        if ph_kind == "item" and step.for_each is None:
                            raise ValueError("{@item} in $template can only be used in a step with for_each")
                        if ph_kind == "input":
                            if input_keys is None:
                                raise ValueError("{@input} in $template is only allowed inside custom action plans")
                            root_key = ph_val.split(".")[0]
                            if root_key not in input_keys:
                                raise ValueError(f"Unknown @input parameter in $template: {root_key}")
                        if ph_kind == "step":
                            target_step = ph_val.split(".")[0]
                            if target_step not in completed:
                                raise ValueError(f"Template reference must name an earlier step: {target_step}")
            completed.add(step.id)
        if len(set(self.return_steps)) != len(self.return_steps) or set(self.return_steps) - completed:
            raise ValueError("return must contain unique ids of steps in the plan")
        return self


def validate_plan(raw_plan: Any, *, context: dict[str, Any] | None = None) -> Plan:
    try:
        return Plan.model_validate(raw_plan, context=context)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(map(str, error['loc'])) or 'plan'}: {error['msg']}"
            for error in exc.errors(include_url=False, include_input=False, include_context=False)
        )
        raise ValueError(
            f"Plan validation error: {details}. Required format: "
            '{"steps": [{"id": "s1", "tool": "...", "arguments": {}}], "return": ["s1"]}'
        ) from None


def _traverse(root: JsonValue, segments: list[str]) -> Any:
    current = root
    for segment in segments:
        if isinstance(current, dict) and segment in current:
            current = current[segment]
        elif isinstance(current, list) and segment.isascii() and segment.isdecimal() and len(segment) <= 9:
            index = int(segment)
            if index >= len(current):
                return _UNRESOLVED
            current = current[index]
        else:
            return _UNRESOLVED
    return current


def _resolve_ref(path: str, results: dict[str, JsonValue]) -> Any:
    step_id, *segments = path.split(".")
    if step_id not in results:
        return _UNRESOLVED
    return _traverse(results[step_id], segments)


def _format_template_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False)


def _evaluate_when(when: WhenCondition, results: dict[str, JsonValue]) -> bool:
    resolved = _resolve_ref(when.ref, results)
    found = resolved is not _UNRESOLVED
    ops = when.model_fields_set
    if "exists" in ops:
        return found is bool(when.exists)
    if not found:
        return False
    if "eq" in ops:
        return resolved == when.eq
    if "neq" in ops:
        return resolved != when.neq
    if "in_values" in ops:
        return resolved in (when.in_values or [])
    return False


def substitute(
    value: JsonValue,
    results: dict[str, JsonValue],
    *,
    current_item: Any = _UNRESOLVED,
    action_inputs: dict[str, JsonValue] | None = None,
) -> JsonValue:
    if isinstance(value, list):
        return [
            substitute(item, results, current_item=current_item, action_inputs=action_inputs)
            for item in value
        ]
    if not isinstance(value, dict):
        return value

    if "$ref" in value:
        resolved = _resolve_ref(value["$ref"], results)
        if resolved is _UNRESOLVED:
            if "default" in value:
                return substitute(
                    value["default"], results, current_item=current_item, action_inputs=action_inputs
                )
            raise ValueError(f"Unresolved reference: {value['$ref']}")
        return resolved

    if "$item" in value:
        if current_item is _UNRESOLVED:
            raise ValueError("$item used outside for_each context")
        item_path = value["$item"]
        resolved = current_item if item_path == "" else _traverse(current_item, item_path.split("."))
        if resolved is _UNRESOLVED:
            if "default" in value:
                return substitute(
                    value["default"], results, current_item=current_item, action_inputs=action_inputs
                )
            raise ValueError(f"Unresolved $item reference: {item_path}")
        return resolved

    if "$input" in value:
        if action_inputs is None:
            raise ValueError("$input used without action inputs")
        resolved = _traverse(action_inputs, value["$input"].split("."))
        if resolved is _UNRESOLVED:
            if "default" in value:
                return substitute(
                    value["default"], results, current_item=current_item, action_inputs=action_inputs
                )
            raise ValueError(f"Unresolved $input reference: {value['$input']}")
        return resolved

    if "$template" in value:
        template = value["$template"]

        def replace_match(match: re.Match[str]) -> str:
            expr = match.group(1)
            if expr == "@item":
                if current_item is _UNRESOLVED:
                    raise ValueError("{@item} used outside for_each context")
                return _format_template_value(current_item)
            if expr.startswith("@item."):
                if current_item is _UNRESOLVED:
                    raise ValueError("{@item} used outside for_each context")
                sub = expr[len("@item.") :]
                resolved_val = _traverse(current_item, sub.split("."))
                if resolved_val is _UNRESOLVED:
                    raise ValueError(f"Unresolved template reference: {expr}")
                return _format_template_value(resolved_val)
            if expr.startswith("@input."):
                if action_inputs is None:
                    raise ValueError("{@input} used without action inputs")
                sub = expr[len("@input.") :]
                resolved_val = _traverse(action_inputs, sub.split("."))
                if resolved_val is _UNRESOLVED:
                    raise ValueError(f"Unresolved template reference: {expr}")
                return _format_template_value(resolved_val)
            resolved_val = _resolve_ref(expr, results)
            if resolved_val is _UNRESOLVED:
                raise ValueError(f"Unresolved template reference: {expr}")
            return _format_template_value(resolved_val)

        return _TEMPLATE_PLACEHOLDER.sub(replace_match, template)

    return {
        key: substitute(item, results, current_item=current_item, action_inputs=action_inputs)
        for key, item in value.items()
    }


async def execute_plan_with_stats(
    plan: Plan,
    registry: ToolRegistry,
    *,
    action_inputs: dict[str, JsonValue] | None = None,
    _depth: int = 0,
    _call_budget: list[int] | None = None,
    _before_call: Callable[[Tool, dict[str, JsonValue]], None] | None = None,
) -> tuple[dict[str, JsonValue], int]:
    if _depth > MAX_ACTION_DEPTH:
        raise ValueError(f"Custom action nesting exceeded maximum depth ({MAX_ACTION_DEPTH})")

    # Resolve all definitions before the first network call, even if a reload overlaps this plan.
    registry = registry.snapshot()
    for step in plan.steps:
        registry.get(step.tool)

    results: dict[str, JsonValue] = {}
    budget = _call_budget if _call_budget is not None else [0]

    for step in plan.steps:
        effective_on_error = step.on_error or plan.on_error

        if step.when is not None and not _evaluate_when(step.when, results):
            results[step.id] = {"skipped": True}
            continue

        if step.for_each is not None:
            items = _resolve_ref(step.for_each.ref, results)
            if items is _UNRESOLVED:
                raise ValueError(
                    f"Step {step.id} ({step.tool}): Unresolved for_each reference: {step.for_each.ref}"
                )
            if not isinstance(items, list):
                raise ValueError(f"Step {step.id} ({step.tool}): for_each target must be a list")
            if len(items) > MAX_FOREACH_ITEMS:
                raise ValueError(
                    f"Step {step.id} ({step.tool}): for_each length {len(items)} exceeds limit {MAX_FOREACH_ITEMS}"
                )
            batch_results: list[JsonValue] = []
            for idx, item in enumerate(items):
                budget[0] += 1
                if budget[0] > MAX_TOTAL_CALLS:
                    raise ValueError(f"Plan exceeded maximum call budget ({MAX_TOTAL_CALLS})")
                try:
                    arguments = substitute(
                        step.arguments, results, current_item=item, action_inputs=action_inputs
                    )
                    if not isinstance(arguments, dict):
                        raise ValueError("Resolved arguments must be an object")
                    batch_results.append(
                        await registry.call(
                            step.tool, arguments, _depth=_depth, _call_budget=budget, _before_call=_before_call
                        )
                    )
                except ValueError as exc:
                    if effective_on_error == "continue":
                        batch_results.append({"error": str(exc)})
                    else:
                        raise ValueError(f"Step {step.id}[{idx}] ({step.tool}): {exc}") from None
            results[step.id] = batch_results
        else:
            budget[0] += 1
            if budget[0] > MAX_TOTAL_CALLS:
                raise ValueError(f"Plan exceeded maximum call budget ({MAX_TOTAL_CALLS})")
            try:
                arguments = substitute(step.arguments, results, action_inputs=action_inputs)
                if not isinstance(arguments, dict):
                    raise ValueError("Resolved arguments must be an object")
                results[step.id] = await registry.call(
                    step.tool, arguments, _depth=_depth, _call_budget=budget, _before_call=_before_call
                )
            except ValueError as exc:
                if effective_on_error == "continue":
                    results[step.id] = {"error": str(exc)}
                else:
                    raise ValueError(f"Step {step.id} ({step.tool}): {exc}") from None

    return {step_id: results[step_id] for step_id in plan.return_steps}, budget[0]


async def execute_plan(
    plan: Plan,
    registry: ToolRegistry,
    *,
    action_inputs: dict[str, JsonValue] | None = None,
    _depth: int = 0,
    _call_budget: list[int] | None = None,
    _before_call: Callable[[Tool, dict[str, JsonValue]], None] | None = None,
) -> dict[str, JsonValue]:
    result, _ = await execute_plan_with_stats(
        plan,
        registry,
        action_inputs=action_inputs,
        _depth=_depth,
        _call_budget=_call_budget,
        _before_call=_before_call,
    )
    return result


def _contains_simulated(value: Any) -> bool:
    if isinstance(value, str):
        return value.startswith(_SIMULATED_PREFIX)
    if isinstance(value, list):
        return any(_contains_simulated(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_simulated(item) for item in value.values())
    return False


def _extract_affected_ids(arguments: dict[str, Any]) -> list[str]:
    found: list[str] = []

    def scan(obj: dict[str, Any]) -> None:
        for key, val in obj.items():
            if key == "id" or key.endswith("_id"):
                if isinstance(val, (str, int)) and not isinstance(val, bool):
                    sval = str(val)
                    if not sval.startswith(_SIMULATED_PREFIX) and sval not in found:
                        found.append(sval)
            elif key.endswith("_ids") and isinstance(val, list):
                for item in val:
                    if isinstance(item, (str, int)) and not isinstance(item, bool):
                        sval = str(item)
                        if not sval.startswith(_SIMULATED_PREFIX) and sval not in found:
                            found.append(sval)

    scan(arguments)
    body = arguments.get("body")
    if isinstance(body, dict):
        scan(body)
    return found


def _extract_step_dependencies(step: Step) -> list[str]:
    deps: list[str] = []

    def add(name: str) -> None:
        if name not in deps:
            deps.append(name)

    if step.when is not None:
        add(step.when.ref.split(".")[0])
    if step.for_each is not None:
        add(step.for_each.ref.split(".")[0])
    for kind, payload in _walk_expressions(step.arguments):
        if kind == "ref":
            add(payload[0])
        elif kind == "template":
            for ph_kind, ph_val in _parse_template_placeholders(payload):
                if ph_kind == "step":
                    add(ph_val.split(".")[0])
    return deps


def _simulate_mutation_response(step_id: str, arguments: dict[str, Any]) -> dict[str, JsonValue]:
    sim: dict[str, JsonValue] = {
        "_dry_run": True,
        "id": f"{_SIMULATED_PREFIX}{step_id}.id>",
        "receipt_id": f"{_SIMULATED_PREFIX}{step_id}.receipt_id>",
        "payment_id": f"{_SIMULATED_PREFIX}{step_id}.payment_id>",
        "status": "simulated",
    }
    body = arguments.get("body")
    if isinstance(body, dict):
        for k, v in body.items():
            if isinstance(v, (str, int, float, bool)) or v is None:
                sim[k] = v
    for k, v in arguments.items():
        if k != "body" and (isinstance(v, (str, int, float, bool)) or v is None):
            sim[k] = v
    return sim


def _format_resolved_path(path_template: str, arguments: dict[str, Any]) -> str:
    def repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in arguments:
            return str(arguments[key])
        return match.group(0)

    return re.sub(r"\{([^{}]+)\}", repl, path_template)


async def _dry_run_inner(
    plan: Plan,
    registry: ToolRegistry,
    *,
    amount_threshold: int,
    planned_mutations: list[dict[str, Any]],
    step_trace: list[dict[str, Any]],
    affected_ids: set[str],
    counters: dict[str, int],
    budget: list[int],
    before_call: Callable[[Tool, dict[str, JsonValue]], None] | None = None,
    offline: bool = False,
    action_inputs: dict[str, JsonValue] | None = None,
    prefix: str = "",
    _depth: int = 0,
) -> dict[str, JsonValue]:
    from gateway.policy import RISKY_NAME_PATTERN, _extract_amount_minor_units, format_rub, is_read_only_tool
    from gateway.scopes import ScopeDenied

    if _depth > MAX_ACTION_DEPTH:
        raise ValueError(f"Custom action nesting exceeded maximum depth ({MAX_ACTION_DEPTH})")

    registry = registry.snapshot()
    for step in plan.steps:
        registry.get(step.tool)

    custom_actions = {a.name: a for a in registry.list_actions()}
    results: dict[str, JsonValue] = {}

    async def run_one(
        step: Step,
        step_id_label: str,
        step_deps: list[str],
        arguments: dict[str, JsonValue],
    ) -> JsonValue:
        effective_on_error = step.on_error or plan.on_error
        tool = registry.get(step.tool)
        if before_call is not None:
            before_call(tool, arguments)

        if step.tool in custom_actions:
            action = custom_actions[step.tool]
            err = next(Draft202012Validator(action.input_schema).iter_errors(arguments), None)
            if err is not None:
                raise ValueError(f"Invalid arguments at {err.json_path}: {err.validator}")
            input_keys = set((action.input_schema.get("properties") or {}).keys())
            inner_plan = Plan.model_validate(action.plan, context={"input_keys": input_keys})
            inner_res = await _dry_run_inner(
                inner_plan,
                registry,
                amount_threshold=amount_threshold,
                planned_mutations=planned_mutations,
                step_trace=step_trace,
                affected_ids=affected_ids,
                counters=counters,
                budget=budget,
                before_call=before_call,
                offline=offline,
                action_inputs=arguments,
                prefix=f"{step_id_label}.",
                _depth=_depth + 1,
            )
            return {sid: inner_res[sid] for sid in inner_plan.return_steps if sid in inner_res}

        if is_read_only_tool(tool):
            err = next(Draft202012Validator(tool.input_schema).iter_errors(arguments), None)
            if err is not None:
                raise ValueError(f"Invalid arguments at {err.json_path}: {err.validator}")
            if _contains_simulated(arguments):
                step_trace.append(
                    {
                        "step_id": step_id_label,
                        "tool": step.tool,
                        "action": "simulated_dependent_read",
                        "method": tool.method,
                        "path": _format_resolved_path(tool.path, arguments),
                        "depends_on": step_deps,
                    }
                )
                return _simulate_mutation_response(step_id_label, arguments)
            if offline:
                step_trace.append({
                    "step_id": step_id_label,
                    "tool": step.tool,
                    "action": "skipped_offline_read",
                    "method": tool.method,
                    "path": _format_resolved_path(tool.path, arguments),
                    "depends_on": step_deps,
                })
                counters["skipped"] += 1
                return None
            budget[0] += 1
            if budget[0] > MAX_TOTAL_CALLS:
                raise ValueError(f"Plan exceeded maximum call budget ({MAX_TOTAL_CALLS})")
            counters["read_calls"] += 1
            try:
                res = await registry.call(step.tool, arguments, _depth=_depth, _call_budget=budget)
                step_trace.append(
                    {
                        "step_id": step_id_label,
                        "tool": step.tool,
                        "action": "executed_read",
                        "method": tool.method,
                        "path": _format_resolved_path(tool.path, arguments),
                        "depends_on": step_deps,
                    }
                )
                return res
            except ValueError as exc:
                if effective_on_error == "continue":
                    step_trace.append(
                        {
                            "step_id": step_id_label,
                            "tool": step.tool,
                            "action": "read_error_continued",
                            "error": str(exc),
                        }
                    )
                    return {"error": str(exc)}
                raise

        # Mutating operation (OpenAPI POST/PUT/PATCH/DELETE or Upstream MCP): validate, never send!
        err = next(Draft202012Validator(tool.input_schema).iter_errors(arguments), None)
        if err is not None:
            raise ValueError(f"Invalid arguments at {err.json_path}: {err.validator}")
        budget[0] += 1
        if budget[0] > MAX_TOTAL_CALLS:
            raise ValueError(f"Plan exceeded maximum call budget ({MAX_TOTAL_CALLS})")

        resolved_path = _format_resolved_path(tool.path, arguments)
        step_ids = _extract_affected_ids(arguments)
        affected_ids.update(step_ids)

        risk_reasons: list[str] = []
        if tool.method == "DELETE":
            risk_reasons.append("Удаляющая HTTP-операция (DELETE)")
        elif RISKY_NAME_PATTERN.search(tool.name) or RISKY_NAME_PATTERN.search(tool.path):
            risk_reasons.append(f"Финансово-рискованная операция ({tool.name})")

        amount_minor = _extract_amount_minor_units(arguments)
        if amount_minor is not None:
            counters["total_amount_minor"] += amount_minor
            if amount_minor >= amount_threshold:
                risk_reasons.append(
                    f"Крупная сумма операции ({format_rub(amount_minor)} ≥ порога {format_rub(amount_threshold)})"
                )

        mutation = {
            "step_id": step_id_label,
            "tool": step.tool,
            "source": tool.source,
            "method": tool.method,
            "path": resolved_path,
            "arguments": arguments,
            "depends_on": step_deps,
            "affected_ids": step_ids,
            "amount_minor": amount_minor,
            "risk_reasons": risk_reasons,
        }
        planned_mutations.append(mutation)
        step_trace.append(
            {
                "step_id": step_id_label,
                "tool": step.tool,
                "action": "planned_mutation",
                "method": tool.method,
                "path": resolved_path,
                "depends_on": step_deps,
                "risk_reasons": risk_reasons,
            }
        )
        return _simulate_mutation_response(step_id_label, arguments)

    for step in plan.steps:
        step_label = f"{prefix}{step.id}" if prefix else step.id
        deps = [f"{prefix}{d}" if prefix else d for d in _extract_step_dependencies(step)]
        effective_on_error = step.on_error or plan.on_error

        if step.when is not None and not _evaluate_when(step.when, results):
            counters["skipped"] += 1
            results[step.id] = {"skipped": True}
            tool_meta = registry.get(step.tool)
            step_trace.append(
                {
                    "step_id": step_label,
                    "tool": step.tool,
                    "action": "skipped_by_when",
                    "method": tool_meta.method,
                    "depends_on": deps,
                }
            )
            continue

        if step.for_each is not None:
            items = _resolve_ref(step.for_each.ref, results)
            if items is _UNRESOLVED:
                raise ValueError(
                    f"Step {step_label} ({step.tool}): Unresolved for_each reference: {step.for_each.ref}"
                )
            if not isinstance(items, list):
                raise ValueError(f"Step {step_label} ({step.tool}): for_each target must be a list")
            if len(items) > MAX_FOREACH_ITEMS:
                raise ValueError(
                    f"Step {step_label} ({step.tool}): for_each length {len(items)} exceeds limit {MAX_FOREACH_ITEMS}"
                )
            batch_res: list[JsonValue] = []
            for idx, item in enumerate(items):
                item_label = f"{step_label}[{idx}]"
                try:
                    arguments = substitute(
                        step.arguments, results, current_item=item, action_inputs=action_inputs
                    )
                    if not isinstance(arguments, dict):
                        raise ValueError("Resolved arguments must be an object")
                    batch_res.append(await run_one(step, item_label, deps, arguments))
                except ScopeDenied:
                    raise
                except ValueError as exc:
                    if effective_on_error == "continue":
                        batch_res.append({"error": str(exc)})
                    else:
                        raise ValueError(f"Step {item_label} ({step.tool}): {exc}") from None
            results[step.id] = batch_res
        else:
            try:
                arguments = substitute(step.arguments, results, action_inputs=action_inputs)
                if not isinstance(arguments, dict):
                    raise ValueError("Resolved arguments must be an object")
                results[step.id] = await run_one(step, step_label, deps, arguments)
            except ScopeDenied:
                raise
            except ValueError as exc:
                if effective_on_error == "continue":
                    results[step.id] = {"error": str(exc)}
                else:
                    raise ValueError(f"Step {step_label} ({step.tool}): {exc}") from None

    return results


async def dry_run_plan(
    plan: Plan,
    registry: ToolRegistry,
    *,
    offline: bool = False,
    policy: ApprovalPolicy | None = None,
    before_call: Callable[[Tool, dict[str, JsonValue]], None] | None = None,
) -> tuple[dict[str, JsonValue], int]:
    """Simulate a plan: execute read-only GET steps, intercept all mutations, and return an impact report."""
    amount_threshold = policy.amount_threshold if policy is not None else 10000
    planned_mutations: list[dict[str, Any]] = []
    step_trace: list[dict[str, Any]] = []
    affected_ids: set[str] = set()
    counters = {"read_calls": 0, "skipped": 0, "total_amount_minor": 0}
    budget = [0]

    results = await _dry_run_inner(
        plan,
        registry,
        amount_threshold=amount_threshold,
        planned_mutations=planned_mutations,
        step_trace=step_trace,
        affected_ids=affected_ids,
        counters=counters,
        budget=budget,
        before_call=before_call,
        offline=offline,
    )

    risky_count = sum(1 for m in planned_mutations if m["risk_reasons"])
    read_results: dict[str, JsonValue] = {}
    for sid in plan.return_steps:
        val = results.get(sid)
        if val is not None and not _contains_simulated(val):
            read_results[sid] = val

    report: dict[str, JsonValue] = {
        "dry_run": True,
        "summary": {
            "read_calls_executed": counters["read_calls"],
            "mutations_planned": len(planned_mutations),
            "steps_skipped": counters["skipped"],
            "affected_tools": sorted({m["tool"] for m in planned_mutations}),
            "affected_ids": sorted(affected_ids),
            "total_amount_minor": counters["total_amount_minor"],
            "risky_steps_count": risky_count,
            "would_require_approval": bool(policy and (
                (policy.enabled and risky_count > 0)
                or policy.inspect_plan(plan, registry, only_required=not policy.enabled)
            )),
        },
        "planned_mutations": planned_mutations,
        "read_results": read_results,
        "step_trace": step_trace,
    }
    return report, counters["read_calls"]
