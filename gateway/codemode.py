"""Run read-only catalog searches in a Monty subprocess."""

import json

from pydantic import JsonValue, TypeAdapter
from pydantic_monty import AsyncMonty, MontyError, MontyRuntimeError, MontySyntaxError

from gateway.registry import ToolRegistry

MAX_CODE_BYTES = 4096
MAX_RESULT_BYTES = 16_384
JSON_VALUE = TypeAdapter(JsonValue)


async def search_catalog(code: str, registry: ToolRegistry, monty: AsyncMonty) -> JsonValue:
    if len(code.encode()) > MAX_CODE_BYTES:
        raise ValueError(f"Search code exceeds {MAX_CODE_BYTES} bytes")
    tools = [
        {
            "name": tool.name,
            "description": tool.description,
            "method": tool.method,
            "path": tool.path,
            "tags": list(tool.tags),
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
