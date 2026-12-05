"""Validate plans and resolve references to completed steps."""

from typing import Annotated, Iterator

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from gateway.registry import ToolRegistry

StepID = Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$")]


def references(value: JsonValue) -> Iterator[list[str]]:
    if isinstance(value, dict):
        if "$ref" in value:
            ref = value["$ref"]
            if len(value) != 1 or not isinstance(ref, str) or not all(ref.split(".")):
                raise ValueError('A reference must have the form {"$ref": "step.field"}')
            yield ref.split(".")
        else:
            for item in value.values():
                yield from references(item)
    elif isinstance(value, list):
        for item in value:
            yield from references(item)


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: StepID
    tool: Annotated[str, Field(min_length=1)]
    arguments: dict[str, JsonValue] = Field(
        description='Arguments from the tool input schema. For a previous result field use a JSON object '
        'as the argument value, for example {"$ref":"previous.field"}.'
    )


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    steps: list[Step] = Field(min_length=1, max_length=20)
    return_steps: list[StepID] = Field(alias="return", min_length=1, max_length=20)

    @model_validator(mode="after")
    def check_dependencies(self) -> "Plan":
        completed = set()
        for step in self.steps:
            if step.id in completed:
                raise ValueError(f"Duplicate step id: {step.id}")
            for ref in references(step.arguments):
                if ref[0] not in completed:
                    raise ValueError(f"Reference must name an earlier step: {ref[0]}")
            completed.add(step.id)
        if len(set(self.return_steps)) != len(self.return_steps) or set(self.return_steps) - completed:
            raise ValueError("return must contain unique ids of steps in the plan")
        return self


def substitute(value: JsonValue, results: dict[str, JsonValue]) -> JsonValue:
    if isinstance(value, list):
        return [substitute(item, results) for item in value]
    if not isinstance(value, dict):
        return value
    if "$ref" not in value:
        return {key: substitute(item, results) for key, item in value.items()}
    step_id, *segments = value["$ref"].split(".")
    resolved = results[step_id]
    for segment in segments:
        if isinstance(resolved, dict) and segment in resolved:
            resolved = resolved[segment]
        elif isinstance(resolved, list) and segment.isascii() and segment.isdecimal() and len(segment) <= 9:
            index = int(segment)
            if index >= len(resolved):
                raise ValueError(f"Index out of range in reference: {value['$ref']}")
            resolved = resolved[index]
        else:
            raise ValueError(f"Unresolved reference: {value['$ref']}")
    return resolved


async def execute_plan(plan: Plan, registry: ToolRegistry) -> dict[str, JsonValue]:
    # Resolve all definitions before the first network call, even if a reload overlaps this plan.
    registry = registry.snapshot()
    for step in plan.steps:
        registry.get(step.tool)
    results = {}
    for step in plan.steps:
        try:
            arguments = substitute(step.arguments, results)
            results[step.id] = await registry.call(step.tool, arguments)
        except ValueError as exc:
            raise ValueError(f"Step {step.id} ({step.tool}): {exc}") from None
    return {step_id: results[step_id] for step_id in plan.return_steps}
