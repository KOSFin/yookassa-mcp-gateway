"""Compile a supported subset of OpenAPI 3 into in-memory tool definitions."""

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import yaml
from jsonschema import Draft202012Validator

METHODS = {"get", "post", "put", "patch", "delete", "head", "options", "trace"}
PATH_PARAMETER = re.compile(r"\{([^{}]+)\}")


class OpenAPILoader(yaml.SafeLoader):
    """Preserve YAML dates as JSON strings."""


OpenAPILoader.add_constructor("tag:yaml.org,2002:timestamp", OpenAPILoader.construct_scalar)


class Unsupported(ValueError):
    """An operation uses an OpenAPI feature outside the supported subset."""


@dataclass(frozen=True)
class Parameter:
    argument: str
    name: str
    location: str
    explode: bool = True


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    method: str
    path: str
    parameters: tuple[Parameter, ...]
    has_body: bool
    input_schema: dict[str, Any]
    response_schema: dict[str, Any] | bool | None


@dataclass(frozen=True)
class Compilation:
    tools: tuple[Tool, ...]
    skipped: dict[str, str]


async def load_openapi(source: str, http: httpx.AsyncClient) -> dict:
    if source.startswith(("http://", "https://")):
        response = await http.get(source)
        response.raise_for_status()
        raw = response.content
    else:
        raw = await asyncio.to_thread(Path(source).read_bytes)
    document = await asyncio.to_thread(yaml.load, raw, Loader=OpenAPILoader)
    if not isinstance(document, dict) or not re.fullmatch(
        r"3\.[01]\.\d+", str(document.get("openapi", ""))
    ):
        raise ValueError("Expected an OpenAPI 3.0 or 3.1 document")
    if not isinstance(document.get("paths"), dict):
        raise ValueError("Expected a paths object")
    return document


def pointer(document: dict, ref: str) -> Any:
    if not ref.startswith("#/"):
        raise Unsupported(f"Only local JSON pointers are supported: {ref}")
    target = document
    try:
        for token in unquote(ref[2:]).split("/"):
            key = token.replace("~1", "/").replace("~0", "~")
            target = target[int(key)] if isinstance(target, list) else target[key]
    except (KeyError, ValueError, IndexError, TypeError) as exc:
        raise ValueError(f"Unresolved reference: {ref}") from exc
    return target


def resolve(document: dict, value: dict) -> dict:
    seen = set()
    while "$ref" in value:
        ref = value["$ref"]
        if ref in seen:
            raise ValueError(f"Circular OpenAPI object reference: {ref}")
        seen.add(ref)
        value = pointer(document, ref)
    return value


class Schemas:
    """Collect just the schema definitions reachable from a tool schema."""

    def __init__(self, document: dict):
        self.document = document
        self.openapi_30 = document["openapi"].startswith("3.0.")
        self.definitions: dict[str, Any] = {}
        self.names: dict[str, str] = {}

    def convert(self, schema: dict | bool) -> dict | bool:
        if isinstance(schema, bool):
            return schema
        result = dict(schema)
        if "$ref" in result:
            ref = result["$ref"]
            if ref not in self.names:
                key = re.sub(r"[^a-zA-Z0-9_-]", "_", unquote(ref.rsplit("/", 1)[-1]))
                if key in self.names.values():
                    key = f"{key}_{len(self.names)}"
                    while key in self.names.values():
                        key += "_"
                self.names[ref] = key
                self.definitions[key] = self.convert(pointer(self.document, ref))
            key = self.names[ref].replace("~", "~0").replace("/", "~1")
            if self.openapi_30:
                return {"$ref": f"#/$defs/{key}"}
            result["$ref"] = f"#/$defs/{key}"
        for key in ("properties", "patternProperties", "dependentSchemas", "$defs"):
            if key in result:
                result[key] = {name: self.convert(item) for name, item in result[key].items()}
        for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
            if key in result:
                result[key] = [self.convert(item) for item in result[key]]
        for key in ("items", "additionalProperties", "not", "contains", "if", "then", "else",
                    "propertyNames", "unevaluatedProperties", "unevaluatedItems"):
            if key in result:
                result[key] = self.convert(result[key])
        if self.openapi_30:
            if result.pop("nullable", False) and isinstance(result.get("type"), str):
                result["type"] = [result["type"], "null"]
            for limit, exclusive in (("minimum", "exclusiveMinimum"), ("maximum", "exclusiveMaximum")):
                if result.pop(exclusive, False) and limit in result:
                    result[exclusive] = result.pop(limit)
        return result

    def finish(self, schema: dict | bool) -> dict | bool:
        if self.definitions:
            schema = {**schema, "$defs": {**schema.get("$defs", {}), **self.definitions}}
        return schema


def response_schema(document: dict, operation: dict) -> dict | bool | None:
    for status, entry in sorted(operation.get("responses", {}).items(), key=lambda item: str(item[0])):
        if not re.fullmatch(r"2(?:\d\d|XX)", str(status)):
            continue
        response = resolve(document, entry)
        schema = response.get("content", {}).get("application/json", {}).get("schema")
        if schema is not None:
            schemas = Schemas(document)
            return schemas.finish(schemas.convert(schema))
    return None


def compile_operation(document: dict, path: str, method: str, item: dict, operation: dict) -> Tool:
    if not path.startswith("/") or path.startswith("//") or re.search(r"[?#\\]", path):
        raise ValueError(f"Invalid operation path: {path}")
    if any(unquote(part) in {".", ".."} for part in path.split("/")):
        raise ValueError(f"Invalid operation path: {path}")

    fallback_name = re.sub(r"[^a-zA-Z0-9]+", "_", f"{method}{path}").strip("_").lower()
    name = operation.get("operationId") or fallback_name
    description = operation.get("summary") or operation.get("description") or f"{method.upper()} {path}"
    schemas = Schemas(document)
    properties = {}
    required = []
    parameters = []
    body = operation.get("requestBody")
    if body is not None:
        body = resolve(document, body)
        media = body.get("content", {}).get("application/json")
        if media is None:
            raise Unsupported("Request body must support application/json")
        properties["body"] = schemas.convert(media.get("schema", {}))
        if body.get("required"):
            required.append("body")

    merged = {}
    for entry in [*item.get("parameters", []), *operation.get("parameters", [])]:
        parameter = resolve(document, entry)
        merged[parameter["in"], parameter["name"]] = parameter

    for (location, key), parameter in merged.items():
        if location not in {"path", "query"}:
            if parameter.get("required"):
                raise Unsupported(f"Required {location} parameter: {key}")
            continue
        style = "form" if location == "query" else "simple"
        if parameter.get("style", style) != style or "content" in parameter or parameter.get("allowReserved"):
            raise Unsupported(f"Unsupported serialization for {location} parameter: {key}")
        schema = parameter.get("schema", {})
        resolved = resolve(document, schema) if isinstance(schema, dict) else {}
        if resolved.get("type") == "object" or (
            location == "path" and resolved.get("type") == "array"
        ):
            raise Unsupported(f"Unsupported type for {location} parameter: {key}")
        argument = key
        while argument in properties:
            argument = f"{location}_{argument}"
        converted = schemas.convert(schema)
        if isinstance(converted, dict) and parameter.get("description"):
            converted = {**converted, "description": parameter["description"]}
        properties[argument] = converted
        if location == "path" or parameter.get("required"):
            required.append(argument)
        parameters.append(Parameter(argument, key, location, parameter.get("explode", style == "form")))

    placeholders = set(PATH_PARAMETER.findall(path))
    if placeholders != {p.name for p in parameters if p.location == "path"}:
        raise ValueError(f"Path parameters do not match {path}")
    input_schema = schemas.finish({
        "type": "object", "properties": properties, "required": required, "additionalProperties": False,
    })
    Draft202012Validator.check_schema(input_schema)
    return Tool(
        name, description, method.upper(), path, tuple(parameters), body is not None,
        input_schema, response_schema(document, operation),
    )


def compile_openapi(document: dict) -> Compilation:
    tools = {}
    skipped = {}
    for path, item in document["paths"].items():
        item = resolve(document, item)
        for method, operation in item.items():
            if method not in METHODS:
                continue
            try:
                tool = compile_operation(document, path, method, item, operation)
            except Unsupported as exc:
                skipped[f"{method.upper()} {path}"] = str(exc)
                continue
            if tool.name in tools:
                raise ValueError(f"Duplicate tool name: {tool.name}")
            tools[tool.name] = tool
    return Compilation(tuple(tools.values()), skipped)
