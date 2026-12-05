"""Compile a supported subset of OpenAPI 3 into in-memory tool definitions."""

import asyncio
import hashlib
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
BLOCKED_HEADERS = frozenset(
    {
        "host",
        "authorization",
        "proxy-authorization",
        "cookie",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
    }
)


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
    style: str = "form"
    required: bool = False
    auto_idempotence: bool = False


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
    summary: str = ""
    tags: tuple[str, ...] = ()
    source: str = "openapi"
    operation_id_explicit: bool = True


@dataclass(frozen=True)
class Compilation:
    tools: tuple[Tool, ...]
    skipped: dict[str, str]


@dataclass(frozen=True)
class LoadedSpec:
    raw: bytes
    sha256: str
    document: dict | None
    etag: str | None = None
    last_modified: str | None = None
    not_modified: bool = False


def _parse_openapi_bytes(raw: bytes) -> dict:
    document = yaml.load(raw, Loader=OpenAPILoader)
    if not isinstance(document, dict) or not re.fullmatch(
        r"3\.[01]\.\d+", str(document.get("openapi", ""))
    ):
        raise ValueError("Expected an OpenAPI 3.0 or 3.1 document")
    if not isinstance(document.get("paths"), dict):
        raise ValueError("Expected a paths object")
    return document


async def fetch_openapi(
    source: str,
    http: httpx.AsyncClient,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
) -> LoadedSpec:
    """Fetch and parse an OpenAPI spec from HTTP(S) or a local file path."""
    resp_etag = etag
    resp_last_modified = last_modified
    if source.startswith(("http://", "https://")):
        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        response = await http.get(source, headers=headers)
        if response.status_code == 304:
            return LoadedSpec(
                raw=b"",
                sha256="",
                document=None,
                etag=response.headers.get("etag") or etag,
                last_modified=response.headers.get("last-modified") or last_modified,
                not_modified=True,
            )
        response.raise_for_status()
        raw = response.content
        resp_etag = response.headers.get("etag")
        resp_last_modified = response.headers.get("last-modified")
    else:
        raw = await asyncio.to_thread(Path(source).read_bytes)

    sha256 = hashlib.sha256(raw).hexdigest()
    document = await asyncio.to_thread(_parse_openapi_bytes, raw)
    return LoadedSpec(
        raw=raw,
        sha256=sha256,
        document=document,
        etag=resp_etag,
        last_modified=resp_last_modified,
        not_modified=False,
    )


async def load_openapi(source: str, http: httpx.AsyncClient) -> dict:
    """Load and validate an OpenAPI 3.0/3.1 document from file or HTTP(S)."""
    loaded = await fetch_openapi(source, http)
    if loaded.document is None:
        raise ValueError("OpenAPI document was not returned")
    return loaded.document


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
        for key in (
            "items",
            "additionalProperties",
            "not",
            "contains",
            "if",
            "then",
            "else",
            "propertyNames",
            "unevaluatedProperties",
            "unevaluatedItems",
        ):
            if key in result:
                result[key] = self.convert(result[key])
        if "pattern" in result and isinstance(result["pattern"], str):
            try:
                re.compile(result["pattern"])
            except re.error:
                result["x-original-pattern"] = result.pop("pattern")
        if self.openapi_30:
            if result.pop("nullable", False):
                if isinstance(result.get("type"), str):
                    result["type"] = [result["type"], "null"]
                else:
                    for key in ("oneOf", "anyOf"):
                        if key in result and isinstance(result[key], list):
                            if {"type": "null"} not in result[key]:
                                result[key] = [*result[key], {"type": "null"}]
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
    summary = str(operation.get("summary") or "")
    tags = tuple(str(tag) for tag in operation.get("tags", []) if isinstance(tag, str))
    description = summary or operation.get("description") or f"{method.upper()} {path}"

    schemas = Schemas(document)
    properties: dict[str, Any] = {}
    required: list[str] = []
    parameters: list[Parameter] = []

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
        if location not in {"path", "query", "header"}:
            if parameter.get("required"):
                raise Unsupported(f"Required {location} parameter: {key}")
            continue

        if location == "header" and key.lower() in BLOCKED_HEADERS:
            if parameter.get("required"):
                raise Unsupported(f"Blocked required header parameter: {key}")
            continue

        default_style = "form" if location == "query" else "simple"
        style = parameter.get("style", default_style)
        if "content" in parameter or parameter.get("allowReserved"):
            raise Unsupported(f"Unsupported serialization for {location} parameter: {key}")

        schema = parameter.get("schema", {})
        resolved = resolve(document, schema) if isinstance(schema, dict) else {}
        resolved_type = resolved.get("type")

        if location == "query":
            explode = parameter.get("explode", style in {"form", "deepObject"})
            if style == "form":
                if resolved_type == "object":
                    raise Unsupported(f"Unsupported type for {location} parameter: {key}")
            elif style == "deepObject":
                if not explode or resolved_type != "object":
                    raise Unsupported(f"Unsupported serialization for {location} parameter: {key}")
            else:
                raise Unsupported(f"Unsupported serialization for {location} parameter: {key}")
        else:
            explode = parameter.get("explode", False)
            if style != "simple":
                raise Unsupported(f"Unsupported serialization for {location} parameter: {key}")
            if resolved_type in {"object", "array"}:
                raise Unsupported(f"Unsupported type for {location} parameter: {key}")

        argument = key
        while argument in properties:
            argument = f"{location}_{argument}"

        auto_idempotence = location == "header" and key.lower() == "idempotence-key"
        converted = schemas.convert(schema)
        if isinstance(converted, dict):
            desc = parameter.get("description") or converted.get("description") or ""
            if auto_idempotence:
                suffix = "Auto-generated UUID if omitted."
                desc = f"{desc} ({suffix})" if desc else suffix
            if desc:
                converted = {**converted, "description": desc}

        properties[argument] = converted
        is_required = location == "path" or (bool(parameter.get("required")) and not auto_idempotence)
        if is_required:
            required.append(argument)
        parameters.append(
            Parameter(
                argument=argument,
                name=key,
                location=location,
                explode=bool(explode),
                style=style,
                required=is_required,
                auto_idempotence=auto_idempotence,
            )
        )

    placeholders = set(PATH_PARAMETER.findall(path))
    if placeholders != {p.name for p in parameters if p.location == "path"}:
        raise ValueError(f"Path parameters do not match {path}")
    input_schema = schemas.finish(
        {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        }
    )
    Draft202012Validator.check_schema(input_schema)
    return Tool(
        name=name,
        description=description,
        method=method.upper(),
        path=path,
        parameters=tuple(parameters),
        has_body=body is not None,
        input_schema=input_schema,
        response_schema=response_schema(document, operation),
        summary=summary,
        tags=tags,
        operation_id_explicit=bool(operation.get("operationId")),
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
