"""Validate declarative multi-action plans and resolve references, templates, loops, inputs, and conditions."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Annotated, Any, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationInfo, field_validator, model_validator

if TYPE_CHECKING:
    from gateway.registry import ToolRegistry

MAX_STEPS = 50
MAX_FOREACH_ITEMS = 50
MAX_TOTAL_CALLS = 100
MAX_ACTION_DEPTH = 4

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
                            step.tool, arguments, _depth=_depth, _call_budget=budget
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
                    step.tool, arguments, _depth=_depth, _call_budget=budget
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
) -> dict[str, JsonValue]:
    result, _ = await execute_plan_with_stats(
        plan,
        registry,
        action_inputs=action_inputs,
        _depth=_depth,
        _call_budget=_call_budget,
    )
    return result
