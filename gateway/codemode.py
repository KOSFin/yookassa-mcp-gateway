"""Catalog discovery via server-side regex/filtering and Monty Code Mode."""

import json
import re

from pydantic import JsonValue, TypeAdapter
from pydantic_monty import AsyncMonty, MontyError, MontyRuntimeError, MontySyntaxError

from gateway.registry import ToolRegistry

MAX_CODE_BYTES = 4096
MAX_QUERY_CHARS = 200
MAX_RESULT_BYTES = 16_384
JSON_VALUE = TypeAdapter(JsonValue)


def filter_catalog(
    registry: ToolRegistry,
    *,
    query: str | None = None,
    names: list[str] | None = None,
    tag: str | None = None,
    method: str | None = None,
    include_schemas: bool = False,
) -> list[dict[str, JsonValue]]:
    """Filter catalog tools using server-side regex and metadata filters."""
    pattern: re.Pattern[str] | None = None
    if query is not None and query != "":
        if len(query) > MAX_QUERY_CHARS:
            raise ValueError(f"Search query exceeds {MAX_QUERY_CHARS} characters")
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error:
            pattern = re.compile(re.escape(query), re.IGNORECASE)

    wanted_names = set(names) if names is not None else None
    wanted_tag = tag.lower() if tag is not None and tag != "" else None
    wanted_method = method.upper() if method is not None and method != "" else None

    matches: list[dict[str, JsonValue]] = []
    for tool in registry.list():
        if wanted_names is not None and tool.name not in wanted_names:
            continue
        if wanted_method is not None and tool.method.upper() != wanted_method:
            continue
        if wanted_tag is not None and not any(
            t.lower() == wanted_tag or wanted_tag in t.lower() for t in tool.tags
        ):
            continue
        if pattern is not None:
            haystack = f"{tool.name} {tool.method} {tool.path} {' '.join(tool.tags)} {tool.description}"
            if not pattern.search(haystack):
                continue

        entry: dict[str, JsonValue] = {
            "name": tool.name,
            "method": tool.method,
            "path": tool.path,
            "tags": list(tool.tags),
            "description": tool.description,
            "required_args": list(tool.input_schema.get("required", [])),
            "source": tool.source,
        }
        if include_schemas:
            entry["input_schema"] = tool.input_schema
            entry["response_schema"] = tool.response_schema
        matches.append(entry)

    encoded = json.dumps(matches, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > MAX_RESULT_BYTES:
        raise ValueError(
            f"Search result exceeds {MAX_RESULT_BYTES} bytes. "
            "Narrow filters or use search(code=...) to select specific schema fields."
        )
    return matches


async def search_catalog(code: str, registry: ToolRegistry, monty: AsyncMonty) -> JsonValue:
    """Evaluate read-only Python discovery code in an isolated Monty subprocess."""
    if len(code.encode()) > MAX_CODE_BYTES:
        raise ValueError(f"Search code exceeds {MAX_CODE_BYTES} bytes")
    tools = [
        {
            "name": tool.name,
            "description": tool.description,
            "method": tool.method,
            "path": tool.path,
            "tags": list(tool.tags),
            "required_args": list(tool.input_schema.get("required", [])),
            "source": tool.source,
            "input_schema": tool.input_schema,
            "response_schema": tool.response_schema,
        }
        for tool in registry.list()
    ]
    try:
        async with monty.checkout(
            limits={"max_duration_secs": 0.25, "max_memory": 16 * 1024**2, "max_suspensions": 16}
        ) as sandbox:
            result = await sandbox.feed_run(code, inputs={"tools": tools}, print_callback=lambda *_: None)
        result = JSON_VALUE.validate_python(result, strict=True)
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except MontyError as exc:
        detail = type(exc).__name__
        if isinstance(exc, (MontyRuntimeError, MontySyntaxError)):
            detail = exc.display("type-msg").splitlines()[0][:200]
        raise ValueError(
            f"Search failed ({detail}). To get an operation by name, use the Python expression "
            "[t for t in tools if t['name'] == 'exact_name'] and replace exact_name."
        ) from None
    except (ValueError, RecursionError):
        raise ValueError("Search must return a JSON-compatible value") from None
    if len(encoded) > MAX_RESULT_BYTES:
        raise ValueError(f"Search result exceeds {MAX_RESULT_BYTES} bytes. Select fewer fields or tools.")
    return result
