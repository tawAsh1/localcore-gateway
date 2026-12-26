"""OpenAPI gateway target: a REST API exposed as MCP tools.

AgentCore-faithful: the MCP tool name is the operation's ``operationId``
**verbatim** (operationId is required on every operation), and the spec's own
security schemes are ignored -- outbound auth is configured here (an API key
in a header/query, a bearer token, or SigV4), the AgentCore credential-provider
analog.

Tool schemas and requests are built here, not by FastMCP's ``OpenAPIProvider``,
because AWS does both differently: schemas are inlined and lose ``default`` and
``nullable``, a parameter and a body property of the same name are one
argument, and arrays in a query are comma-joined. See
docs/aws-observed-behavior.md for what was measured.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote, unquote

import httpx
from fastmcp.utilities.openapi.director import RequestDirector

from localcore_gateway.config import (
    GatewayConfig,
    OpenAPIAuthConfig,
    OpenAPITargetConfig,
)
from localcore_gateway.propagation import Exchange, instrument
from localcore_gateway.sigv4 import build_signer
from localcore_gateway.targets.base import Target, ToolDef, ToolOutcome, data_outcome

log = logging.getLogger("lcgw")

HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")

# Where subschemas live inside a schema object. Everything else (`example`,
# `enum`, extensions) is data, and must not be read as schema.
SUBSCHEMA_MAPS = ("properties", "patternProperties", "dependentSchemas", "$defs", "definitions")
SUBSCHEMA_LISTS = ("oneOf", "anyOf", "allOf", "prefixItems")
SUBSCHEMAS = (
    "items",
    "additionalProperties",
    "unevaluatedProperties",
    "unevaluatedItems",
    "propertyNames",
    "contains",
    "not",
    "if",
    "then",
    "else",
)

# Not in the tool schemas AWS makes of a spec.
_DROPPED = frozenset({"default", "readOnly", "nullable"})
# Inlined references per operation; heavily cross-referenced specs would grow without end.
_MAX_REFS = 5000

_DELIMITERS = {"spaceDelimited": " ", "pipeDelimited": "|"}

# For its path building, which refuses values that would lead to another route.
_paths = RequestDirector(None)  # type: ignore[arg-type]


class _ApiKeyAuth(httpx.Auth):
    """Injects a static API key (header or query) on every request.

    Applied by ``httpx.AsyncClient.send()``, so query-param keys work too
    (client default params would not, since the request is pre-built).
    """

    def __init__(self, where: str, name: str, value: str) -> None:
        self._where, self._name, self._value = where, name, value

    def auth_flow(self, request: httpx.Request):
        if self._where == "header":
            request.headers[self._name] = self._value
        else:
            request.url = request.url.copy_merge_params({self._name: self._value})
        yield request


def _build_auth(a: OpenAPIAuthConfig) -> httpx.Auth | None:
    """Every auth type but sigv4, which signs in the transport (see `sigv4.build_signer`)."""
    if a.type == "bearer":
        return _ApiKeyAuth("header", "Authorization", f"Bearer {a.value}")
    if a.type == "apikey":
        return _ApiKeyAuth(a.in_, a.name, a.value or "")
    return None


def param_text(value: Any) -> str:
    """The text form of a value in a path, query, header or form."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)


class Spec:
    """An OpenAPI document: references resolved, schemas in the form AWS shows them."""

    def __init__(self, document: dict[str, Any]) -> None:
        self.document = document
        self._refs = 0

    def _lookup(self, ref: Any) -> Any:
        node: Any = self.document
        if not isinstance(ref, str) or not ref.startswith("#/"):
            raise ValueError(f"$ref {ref!r} is not supported: only references within the document are")
        try:
            for part in ref[2:].split("/"):
                key = unquote(part).replace("~1", "/").replace("~0", "~")
                node = node[int(key) if isinstance(node, list) else key]
        except (KeyError, IndexError, TypeError, ValueError):
            raise ValueError(f"$ref {ref!r} points to nothing in the document") from None
        return node

    def resolve(self, node: Any) -> dict[str, Any]:
        """``node`` as a mapping, its own reference followed."""
        seen: set[str] = set()
        while isinstance(node, dict) and "$ref" in node and node["$ref"] not in seen:
            seen.add(node["$ref"])
            node = {**self.resolve(self._lookup(node["$ref"])), **{k: v for k, v in node.items() if k != "$ref"}}
        return node if isinstance(node, dict) else {}

    def tool_schema(self, schema: Any) -> Any:
        self._refs = 0
        return self._inline(schema, frozenset())

    def _inline(self, schema: Any, active: frozenset[str]) -> Any:
        if not isinstance(schema, dict):
            return schema
        parts: list[Any] = []
        if (ref := schema.get("$ref")) is not None:
            target = self._lookup(ref)
            self._refs += 1
            if ref in active or self._refs > _MAX_REFS:
                return {}  # recursive: anything goes
            parts.append(self._inline(target, active | {ref}))

        out: dict[str, Any] = {}
        for key, value in schema.items():
            if key in _DROPPED or key in ("$ref", "allOf"):
                continue
            if key in SUBSCHEMA_MAPS and isinstance(value, dict):
                out[key] = {name: self._inline(sub, active) for name, sub in value.items()}
            elif key in SUBSCHEMA_LISTS and isinstance(value, list):
                out[key] = [self._inline(sub, active) for sub in value]
            elif key in SUBSCHEMAS:
                out[key] = self._inline(value, active)
            else:
                out[key] = value
        for exclusive, limit in (("exclusiveMinimum", "minimum"), ("exclusiveMaximum", "maximum")):
            # A boolean in OpenAPI 3.0, a number in JSON Schema.
            if isinstance(out.get(exclusive), bool) and out.pop(exclusive) and limit in out:
                out[exclusive] = out.pop(limit)

        parts += [self._inline(sub, active) for sub in schema.get("allOf") or []]
        merged: dict[str, Any] = {}
        for part in [*parts, out]:
            for key, value in part.items() if isinstance(part, dict) else ():
                if key == "properties":
                    merged[key] = {**merged.get(key, {}), **value}
                elif key == "required":
                    merged[key] = list(dict.fromkeys([*merged.get(key, []), *value]))
                else:
                    merged[key] = value
        return merged


class _Operation:
    """One operation: its tool schema, and the request for given arguments."""

    def __init__(self, spec: Spec, path: str, method: str, shared: list[Any], op: dict[str, Any]) -> None:
        self.name: str = op["operationId"]
        self.path, self.method = path, method.upper()
        self.description: str = op.get("description") or op.get("summary") or self.name
        parameters = [spec.resolve(p) for p in [*shared, *(op.get("parameters") or [])]]
        self.parameters = list({(p.get("name"), p.get("in")): p for p in parameters}.values())
        self.defaults: dict[str, Any] = {}

        properties: dict[str, Any] = {}
        required: list[str] = []
        self.input_schema: dict[str, Any] = {"type": "object", "properties": properties}
        for p in self.parameters:
            media = next(iter((p.get("content") or {}).values()), {})
            raw = p.get("schema") or media.get("schema") or {}
            schema = spec.tool_schema(raw)
            if p.get("description"):
                schema.setdefault("description", p["description"])
            properties[p["name"]] = schema
            if p.get("required"):
                required.append(p["name"])
            default = spec.resolve(raw).get("default")
            if p["in"] == "query" and default is not None:
                self.defaults[p["name"]] = default

        # The request body: its properties are arguments, anything but an object is the argument `body`.
        body = spec.resolve(op.get("requestBody"))
        self.media_type, media = next(iter((body.get("content") or {}).items()), (None, {}))
        self.body_names: list[str] = []
        self.whole_body = False
        if self.media_type is not None:
            schema = spec.tool_schema(media.get("schema") or {})
            self.whole_body = not schema.get("properties")
            fields = {"body": schema} if self.whole_body else schema["properties"]
            # A parameter of the same name becomes one argument with the body's schema, sent to both places.
            properties.update(fields)
            self.body_names = list(fields)
            if body.get("required"):
                required += ["body"] if self.whole_body else schema.get("required", [])
            if not self.whole_body and schema.get("additionalProperties") is False:
                self.input_schema["additionalProperties"] = False
        if required:
            self.input_schema["required"] = list(dict.fromkeys(required))

    def request(self, arguments: dict[str, Any], base_url: str) -> httpx.Request:
        path: dict[str, str] = {}
        query: list[str] = []
        headers: dict[str, str] = {}
        cookies: dict[str, str] = {}
        for p in self.parameters:
            name, where = p["name"], p["in"]
            value = arguments.get(name, self.defaults.get(name) if where == "query" else None)
            if value is None:
                continue
            if where == "query":
                query += _query(p, value)
            else:
                text = ",".join(map(param_text, value)) if isinstance(value, list) else param_text(value)
                {"path": path, "header": headers}.get(where, cookies)[name] = text
        url = httpx.URL(_paths._build_url(self.path, path, base_url))  # noqa: SLF001
        if query:
            url = url.copy_with(query="&".join(query).encode())
        body = self._body({n: arguments[n] for n in self.body_names if n in arguments}, headers)
        return httpx.Request(self.method, url, headers=headers, cookies=cookies or None, **body)

    def _body(self, fields: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        """The httpx arguments for the request body; adds its content type to ``headers``."""
        declared = self.media_type or ""
        media_type = declared.partition(";")[0].strip().lower()
        if not fields:
            if "json" in media_type:
                headers["content-type"] = declared
            return {}
        body = fields["body"] if self.whole_body else fields
        if isinstance(body, dict) and media_type == "multipart/form-data":
            return {"files": {k: (None, param_text(v)) for k, v in body.items()}}
        if isinstance(body, dict) and media_type == "application/x-www-form-urlencoded":
            return {
                "data": {
                    k: [param_text(i) for i in v] if isinstance(v, list) else param_text(v) for k, v in body.items()
                }
            }
        if isinstance(body, str) and "json" not in media_type:
            headers["content-type"] = declared
            return {"content": body}
        headers["content-type"] = declared if "json" in media_type else "application/json"
        return {"content": json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()}


def _query(parameter: dict[str, Any], value: Any) -> Iterator[str]:
    """The percent-encoded ``name=value`` parts of a query parameter."""
    name, style = parameter["name"], parameter.get("style")
    delimiter = _DELIMITERS.get(str(style), ",")
    if isinstance(value, dict) and (style == "deepObject" or parameter.get("explode", True)):
        for key, item in value.items():
            yield _pair(f"{name}[{key}]" if style == "deepObject" else key, param_text(item))
    elif isinstance(value, dict):
        yield _pair(name, delimiter.join(param_text(i) for item in value.items() for i in item))
    elif isinstance(value, list):
        # AWS joins them whatever `explode` says, and sends the bare name for an empty list.
        yield _pair(name, delimiter.join(map(param_text, value))) if value else quote(name, safe="")
    else:
        yield _pair(name, param_text(value))


def _pair(name: str, value: str) -> str:
    return f"{quote(name, safe='')}={quote(value, safe='')}"


def _error_outcome(response: httpx.Response) -> ToolOutcome:
    """An HTTP error status, in AWS's words."""
    failure = f"API request failed with status: {response.status_code}"
    if response.is_redirect:
        return ToolOutcome(payload=f"Client error: {failure}", is_error=True)
    if response.text:
        failure += f" - {response.text}"
    if not response.is_server_error:
        return ToolOutcome(payload=f"Client error: {failure}", is_error=True)
    return ToolOutcome(
        payload=f"OpenAPIClientException - Error executing HTTP request for {uuid.uuid4()}: Server error: {failure}",
        is_error=True,
        debug_meta=False,
    )


class OpenAPITarget(Target):
    def __init__(self, cfg: OpenAPITargetConfig, gw: GatewayConfig) -> None:
        self._cfg = cfg
        base_url = gw.openapi_base_url(cfg)
        if not base_url.lower().startswith(("http://", "https://")):
            raise ValueError(
                f"openapi target {cfg.name!r}: server URL {base_url!r} is not absolute; "
                "set base_url to where the API runs, like https://api.example.com/v1"
            )
        self._client = instrument(
            httpx.AsyncClient(base_url=base_url, timeout=cfg.timeout_sec, auth=_build_auth(cfg.auth)),
            base_url,
            signer=build_signer(cfg, "openapi"),
        )
        spec = Spec(gw.openapi_spec(cfg))
        self._ops: dict[str, _Operation] = {}
        missing: list[str] = []
        for path, node in (spec.document.get("paths") or {}).items():
            item = spec.resolve(node)
            for method in HTTP_METHODS:
                op = item.get(method)
                if not isinstance(op, dict):
                    continue
                op_id = op.get("operationId")
                if not op_id:
                    missing.append(f"{method.upper()} {path}")
                    continue
                if op_id in self._ops:
                    raise ValueError(f"openapi target {cfg.name!r}: duplicate operationId {op_id!r}")
                try:
                    operation = _Operation(spec, path, method, item.get("parameters") or [], op)
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    raise ValueError(
                        f"openapi target {cfg.name!r}: operation {op_id!r} cannot be read: {type(exc).__name__}: {exc}"
                    ) from exc
                self._ops[op_id] = operation
                cfg.metadata_configuration.reject_request_headers(
                    (p["name"] for p in operation.parameters if p["in"] == "header"),
                    f"is a parameter of operation {op_id!r} in the OpenAPI spec",
                )
        if missing:
            raise ValueError(
                f"openapi target {cfg.name!r}: operationId is required on every "
                f"operation (missing: {', '.join(missing)})"
            )

    @property
    def name(self) -> str:
        return self._cfg.name

    def list_tools(self) -> list[ToolDef]:
        return [
            ToolDef(name=op.name, description=op.description, input_schema=op.input_schema) for op in self._ops.values()
        ]

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> ToolOutcome:
        op = self._ops.get(tool_name)
        if op is None:
            return ToolOutcome(
                payload={
                    "errorMessage": f"unknown tool {tool_name!r} on target {self._cfg.name!r}",
                    "errorType": "ToolNotFound",
                },
                is_error=True,
            )
        try:
            with Exchange(self._cfg.metadata_configuration, self._cfg.name):
                response = await self._send(op, arguments)
        except Exception as exc:  # noqa: BLE001  # any failure -> tool error
            return ToolOutcome(
                payload={"errorMessage": str(exc), "errorType": type(exc).__name__},
                is_error=True,
            )
        if not response.is_success:
            return _error_outcome(response)
        try:
            return data_outcome(response.json())  # whatever content type it claims
        except ValueError:
            return ToolOutcome(payload={"content": response.text})

    async def _send(self, op: _Operation, arguments: dict[str, Any]) -> httpx.Response:
        try:
            request = op.request(arguments, str(self._client.base_url))
        except Exception as e:
            raise ValueError(f"Error building request for {op.method} {op.path}: {type(e).__name__}: {e}") from e
        for key, value in self._client.headers.items():
            request.headers.setdefault(key, value)
        try:
            return await self._client.send(request)
        except httpx.TimeoutException as e:
            raise ValueError(f"HTTP request timed out ({type(e).__name__})") from e
        except httpx.RequestError as e:
            raise ValueError(f"Request error ({type(e).__name__}): {e!s}") from e

    async def aclose(self) -> None:
        await self._client.aclose()
