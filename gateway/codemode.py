"""Catalog discovery via server-side regex/filtering and Monty Code Mode."""

import json
import re
from typing import Any

from pydantic import JsonValue, TypeAdapter
from pydantic_monty import AsyncMonty, MontyError, MontyRuntimeError, MontySyntaxError

from gateway.registry import ToolRegistry

MAX_CODE_BYTES = 4096
MAX_QUERY_CHARS = 200
MAX_RESULT_BYTES = 16_384
JSON_VALUE = TypeAdapter(JsonValue)


def compact_schema(schema: dict[str, Any], max_depth: int = 5) -> dict[str, Any]:
    """Produce a concise JSON Schema resolving local $defs and stripping verbose prose."""
    defs = schema.get("$defs", {}) if isinstance(schema, dict) else {}

    def walk(node: Any, depth: int, seen: frozenset[str]) -> Any:
        if not isinstance(node, dict):
            return node
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            key = ref[len("#/$defs/") :]
            target = defs.get(key)
            if key in seen or depth >= max_depth:
                stub_type = target.get("type", "object") if isinstance(target, dict) else "object"
                return {"type": stub_type}
            if isinstance(target, dict):
                merged = {k: v for k, v in node.items() if k != "$ref"}
                return walk({**target, **merged}, depth, seen | {key})

        out: dict[str, Any] = {}
        for k in ("type", "required", "enum", "format", "default", "additionalProperties"):
            if k in node:
                out[k] = node[k]

        if "properties" in node and isinstance(node["properties"], dict):
            if depth >= max_depth:
                out["properties"] = list(node["properties"].keys())[:15]
            else:
                out["properties"] = {
                    pk: walk(pv, depth + 1, seen)
                    for pk, pv in node["properties"].items()
                }
        if "items" in node and isinstance(node["items"], dict):
            out["items"] = (
                walk(node["items"], depth + 1, seen)
                if depth < max_depth
                else {"type": node["items"].get("type", "object")}
            )
        for comb in ("allOf", "oneOf", "anyOf"):
            if comb in node and isinstance(node[comb], list):
                if comb == "allOf":
                    merged_props: dict[str, Any] = {}
                    merged_req: list[str] = []
                    merged_type = None
                    for sub in node[comb]:
                        w = walk(sub, depth, seen)
                        if isinstance(w, dict):
                            if "type" in w and not merged_type:
                                merged_type = w["type"]
                            if isinstance(w.get("properties"), dict):
                                merged_props.update(w["properties"])
                            if isinstance(w.get("required"), list):
                                merged_req.extend(w["required"])
                    if merged_type and "type" not in out:
                        out["type"] = merged_type
                    if merged_props:
                        out.setdefault("properties", {}).update(merged_props)
                    if merged_req:
                        out["required"] = list(dict.fromkeys([*out.get("required", []), *merged_req]))
                elif depth >= max_depth:
                    out[comb] = f"<{len(node[comb])} variants>"
                else:
                    out[comb] = [walk(v, depth + 1, seen) for v in node[comb][:2]]
                    if len(node[comb]) > 2:
                        out[f"{comb}_truncated"] = len(node[comb]) - 2
        return out

    return walk(schema, 0, frozenset())


def filter_catalog(
    registry: ToolRegistry,
    *,
    query: str | None = None,
    names: list[str] | None = None,
    tag: str | None = None,
    method: str | None = None,
    include_schemas: bool = False,
    compact: bool = False,
    include_response_schema: bool = False,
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
        coverage = registry.official_mcp_coverage(tool)
        if pattern is not None:
            haystack = f"{tool.name} {tool.method} {tool.path} {' '.join(tool.tags)} {tool.description}"
            official_name = coverage.get("official_mcp_tool")
            if not (pattern.search(haystack) or (official_name and pattern.search(str(official_name)))):
                continue

        entry: dict[str, JsonValue] = {
            "name": tool.name,
            "method": tool.method,
            "path": tool.path,
            "tags": list(tool.tags),
            "description": tool.description,
            "required_args": list(tool.input_schema.get("required", [])),
            "source": tool.source,
            **coverage,
        }
        if include_schemas:
            entry["input_schema"] = compact_schema(tool.input_schema) if compact else tool.input_schema
            if include_response_schema:
                entry["response_schema"] = tool.response_schema
        matches.append(entry)

    encoded = json.dumps(matches, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > MAX_RESULT_BYTES:
        raise ValueError(
            f"Search result exceeds {MAX_RESULT_BYTES} bytes. "
            "Pass compact=True with include_schemas=True for compact parameter schemas, "
            "narrow filters, or use search(code=...) to select specific schema fields."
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
            **registry.official_mcp_coverage(tool),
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
