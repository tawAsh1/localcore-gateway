"""Preflight: validate a config against real-AgentCore deploy constraints.

Catches "worked locally, rejected by CreateGateway / CreateGatewayTarget"
before you deploy. Three severities:

* ERROR  -- hard validation; the deploy WILL be rejected, or the target ends
  up in status FAILED (OpenAPI specs are validated asynchronously).
* WARN   -- service quotas (adjustable per account unless the message says
  otherwise), and constructs that deploy, or may, but do not work as here.
* NOTICE -- local-only constructs with no AWS analog, where there is nothing
  to deploy, defaults that differ from AWS's, and constructs AWS documents as
  unsupported but was measured to accept.

What was measured is in docs/aws-observed-behavior.md ("Creating targets").

Constraint sources (checked as of 2026-12):

* https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CreateGateway.html
* https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CreateGatewayTarget.html
* https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_MCPGatewayConfiguration.html
* https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_SchemaDefinition.html
* https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_McpServerTargetConfiguration.html
* https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-add-target-lambda.html
* https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-schema-openapi.html
* https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/bedrock-agentcore-limits.html

Deliberately config-only: ``preflight()`` constructs NO targets (no network,
no subprocesses -- MCP discovery must not fire). Tool sets that only exist
at runtime (MCP/aws-gateway upstream catalogs) are therefore not preflighted;
only what the config declares, or references as a local file, is.
"""

from __future__ import annotations

import ipaddress
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import yaml

from localcore_gateway.config import GatewayConfig, OpenAPITargetConfig, SmithyTargetConfig, ToolSpec
from localcore_gateway.targets.openapi_target import HTTP_METHODS, SUBSCHEMA_LISTS, SUBSCHEMA_MAPS, SUBSCHEMAS, Spec
from localcore_gateway.targets.smithy_target import differing_operations, namespace

# --- CreateGateway / CreateGatewayTarget name patterns (hard validation) ---
_GATEWAY_NAME_RE = re.compile(r"([0-9a-zA-Z][-]?){1,48}")
_TARGET_NAME_RE = re.compile(r"([0-9a-zA-Z][-]?){1,100}")

# --- MCPGatewayConfiguration.instructions length (hard validation) ---
_MAX_INSTRUCTIONS = 2048

# --- McpServerTargetConfiguration.endpoint pattern (hard validation) ---
_MCP_ENDPOINT_RE = re.compile(r"https://.*")

# --- SchemaDefinition: the JSON Schema subset of a Lambda tool schema ---
_SCHEMA_KEYWORDS = frozenset({"type", "description", "properties", "required", "items"})
_SCHEMA_TYPES = ("string", "number", "object", "array", "boolean", "integer")

# --- default service quotas (account-adjustable) ---
_MAX_TARGETS_PER_GATEWAY = 100
_MAX_TOOLS_PER_TARGET = 1000
_MAX_TOOL_NAME_LEN = 256
_MAX_INLINE_SCHEMA_BYTES = 1_000_000  # 1 MB inline toolSchema payload per target

# Gateway invocation timeout: 15 minutes, NOT adjustable. Still a WARN: a local
# timeout_sec is never deployed, so nothing is rejected -- longer calls just
# cannot complete on AWS.
_MAX_TIMEOUT_SEC = 900.0

# Hard documented limit for Smithy models (gateway-building-smithy-targets).
_MAX_SMITHY_MODEL_BYTES = 10_000_000

# One obvious place to classify local-only constructs (extend when adding
# target types): first matching rule wins, no match = deployable.
_LOCAL_ONLY_RULES: tuple[tuple[str, Callable[[Any], bool]], ...] = (
    ("mock target", lambda tc: tc.type == "mock"),
    ("aws-gateway passthrough target", lambda tc: tc.type == "aws-gateway"),
    ("MCP target in stdio `command` mode", lambda tc: tc.type == "mcp" and bool(tc.command)),
)

# --- OpenAPI targets (gateway-schema-openapi) ---
# The docs state requirements and an "unsupported" list, but not what happens
# on a violation. ERROR is kept to what AWS was measured to refuse. The
# unsupported list is NOTICE where a target was accepted all the same, else
# WARN. `securitySchemes` is on it too but not reported: accepted, in nearly
# every spec, and auth is configured outside the spec here as on AWS.
_ACCEPTED_CONSTRUCTS = frozenset({"anyOf", "allOf", "callbacks"})
_OPENAPI_VERSION_RE = re.compile(r"3\.[01](\..*)?")
_OPENAPI_MEDIA_TYPES = frozenset(
    {"application/json", "application/xml", "multipart/form-data", "application/x-www-form-urlencoded"}
)
_COMPOSITION_KEYWORDS = ("oneOf", "anyOf", "allOf")
# Default (style, explode) per parameter location; `explode` None = any value
# (a query array is plain `form` serialization either way).
_PARAM_DEFAULTS: dict[str, tuple[str, bool | None]] = {
    "path": ("simple", False),
    "query": ("form", None),
    "header": ("simple", False),
    "cookie": ("form", True),
}

# Documented maximum per metadataConfiguration list. WARN: AWS accepted 11 headers.
_MAX_PROPAGATED_NAMES = 10

# Paths listed per finding; the rest is summarized as "and N more".
_MAX_LISTED = 5

Severity = Literal["ERROR", "WARN", "NOTICE"]


@dataclass
class Finding:
    """One preflight finding: where, how bad, and what."""

    severity: Severity
    location: str
    message: str


def _declared_tools(cfg: GatewayConfig, tc: Any) -> list[ToolSpec]:
    """The config-declared tool specs of a target ([] when runtime-discovered)."""
    if tc.type == "lambda":
        return cfg.effective_tools(tc)
    if tc.type == "mock":
        return list(tc.tools)
    return []


def _target_timeout(tc: Any) -> float | None:
    if tc.type == "lambda":
        return tc.lambda_.timeout_sec
    return getattr(tc, "timeout_sec", None)


def _listed(items: list[str]) -> str:
    """The first few items, so one large schema cannot flood the output."""
    shown = ", ".join(items[:_MAX_LISTED])
    rest = len(items) - _MAX_LISTED
    return f"{shown} and {rest} more" if rest > 0 else shown


def _repeated(names: Iterable[str]) -> list[str]:
    return [name for name, count in Counter(names).items() if count > 1]


def _dict(node: Any) -> dict[Any, Any]:
    return node if isinstance(node, dict) else {}


def _list(node: Any) -> list[Any]:
    return node if isinstance(node, list) else []


def _schema_problems(schema: Any, path: str) -> Iterator[tuple[str, str, str]]:
    """``(kind, path, detail)`` for everything SchemaDefinition cannot express.

    Kinds: ``keyword`` (detail = the keyword), ``type`` and ``shape``.
    Contents of unsupported keywords are not walked: the keyword itself has to
    go, and what is inside follows other rules.
    """
    if not isinstance(schema, dict):
        yield "shape", path, "must be a schema object"
        return

    for key in schema:
        if key not in _SCHEMA_KEYWORDS:
            yield "keyword", f"{path}.{key}", str(key)

    if "type" not in schema:
        yield "type", f"{path}.type", "missing"
    elif schema["type"] not in _SCHEMA_TYPES:
        yield "type", f"{path}.type", json.dumps(schema["type"], default=str)

    if not isinstance(schema.get("description", ""), str):
        yield "shape", f"{path}.description", "must be a string"

    required = schema.get("required", [])
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
        yield "shape", f"{path}.required", "must be a list of property names"

    properties = schema.get("properties", {})
    if isinstance(properties, dict):
        for name, sub in properties.items():
            yield from _schema_problems(sub, f"{path}.properties.{name}")
    else:
        yield "shape", f"{path}.properties", "must be a mapping"

    if "items" in schema:
        yield from _schema_problems(schema["items"], f"{path}.items")


def _tool_schema_findings(tool: ToolSpec, loc: str) -> Iterator[Finding]:
    """At most one finding per kind of problem, over both schemas of a tool."""
    schemas = {"inputSchema": tool.input_schema}
    if tool.output_schema is not None:
        schemas["outputSchema"] = tool.output_schema
    problems = [p for field, schema in schemas.items() for p in _schema_problems(schema, field)]

    keywords = Counter(detail for kind, _, detail in problems if kind == "keyword")
    if keywords:
        counts = ", ".join(f"{k} (x{n})" if n > 1 else k for k, n in sorted(keywords.items()))
        yield Finding(
            "ERROR",
            loc,
            f"unsupported JSON Schema keywords: {counts}; AgentCore's SchemaDefinition only has "
            f"type, description, properties, required and items "
            f"-- at {_listed([path for kind, path, _ in problems if kind == 'keyword'])}",
        )

    types = [f"{path} ({detail})" for kind, path, detail in problems if kind == "type"]
    if types:
        yield Finding(
            "ERROR",
            loc,
            f"every schema needs a single `type` out of {', '.join(_SCHEMA_TYPES)} -- at {_listed(types)}",
        )

    shapes = [f"{path} ({detail})" for kind, path, detail in problems if kind == "shape"]
    if shapes:
        yield Finding("ERROR", loc, f"malformed schema for AgentCore's SchemaDefinition -- at {_listed(shapes)}")

    # A missing or invalid top-level type is already reported above.
    top = [
        f"{field}.type ({json.dumps(schema['type'])})"
        for field, schema in schemas.items()
        if schema.get("type") in _SCHEMA_TYPES and schema["type"] != "object"
    ]
    if top:
        # Documented as required, yet AWS accepted a top-level array.
        yield Finding(
            "WARN",
            loc,
            f"the top-level schema type should be `object`: arguments are always an object, so no call matches "
            f"another input type -- at {_listed(top)}",
        )


def _known_media_type(media_type: Any) -> bool:
    return str(media_type).partition(";")[0].strip().lower() in _OPENAPI_MEDIA_TYPES


class _OpenAPIScan:
    """Collects the constructs AWS lists as unsupported in an OpenAPI spec.

    Follows the OpenAPI object structure, so a property, example value or
    extension that is merely *named* like a construct is not reported.
    ``$ref`` is not followed: components are scanned once, where they are
    defined.
    """

    def __init__(self, spec: dict[str, Any]) -> None:
        self.found: dict[str, list[str]] = {}
        self._seen: set[int] = set()  # YAML aliases can make a schema cyclic

        if spec.get("webhooks"):
            self._add("webhooks", "webhooks")
        for path, item in _dict(spec.get("paths")).items():
            self._path_item(item, f"paths.{path}")

        components = _dict(spec.get("components"))
        for section, scan in (
            ("schemas", self._schema),
            ("parameters", self._parameter),
            ("requestBodies", self._body),
            ("responses", self._response),
            ("headers", self._content),
            ("pathItems", self._path_item),
        ):
            for name, node in _dict(components.get(section)).items():
                scan(node, f"components.{section}.{name}")
        for section in ("callbacks", "links"):
            if components.get(section):
                self._add(section, f"components.{section}")

    def _add(self, construct: str, path: str) -> None:
        self.found.setdefault(construct, []).append(path)

    def _path_item(self, item: Any, path: str) -> None:
        item = _dict(item)
        self._parameters(item, path)
        for method in HTTP_METHODS:
            op = _dict(item.get(method))
            op_path = f"{path}.{method}"
            self._parameters(op, op_path)
            self._body(op.get("requestBody"), f"{op_path}.requestBody")
            for status, response in _dict(op.get("responses")).items():
                self._response(response, f"{op_path}.responses.{status}")
            if op.get("callbacks"):
                self._add("callbacks", f"{op_path}.callbacks")

    def _parameters(self, owner: dict[Any, Any], path: str) -> None:
        for i, param in enumerate(_list(owner.get("parameters"))):
            self._parameter(param, f"{path}.parameters[{_dict(param).get('name', i)}]")

    def _parameter(self, param: Any, path: str) -> None:
        param = _dict(param)
        default = _PARAM_DEFAULTS.get(str(param.get("in")))
        if default:
            style, explode = default
            if param.get("style", style) != style or (
                explode is not None and param.get("explode", explode) is not explode
            ):
                self._add("complex parameter serialization (style/explode)", path)
        self._content(param, path)

    def _response(self, response: Any, path: str) -> None:
        response = _dict(response)
        self._content(response, path)
        for name, header in _dict(response.get("headers")).items():
            self._content(header, f"{path}.headers.{name}")
        if response.get("links"):
            self._add("links", f"{path}.links")

    def _body(self, body: Any, path: str) -> None:
        """A request body. `_operation_findings` reports its media types and a `oneOf` at its top."""
        for media_type, media in _dict(_dict(body).get("content")).items():
            self._schema(_dict(media).get("schema"), f"{path}.content.{media_type}.schema", reported="oneOf")

    def _content(self, owner: Any, path: str) -> None:
        """The `schema` and/or `content` of a parameter, header or response."""
        owner = _dict(owner)
        self._schema(owner.get("schema"), f"{path}.schema")
        for media_type, media in _dict(owner.get("content")).items():
            media_path = f"{path}.content.{media_type}"
            if not _known_media_type(media_type):
                self._add("media types other than JSON, XML and form data", media_path)
            self._schema(_dict(media).get("schema"), f"{media_path}.schema")

    def _schema(self, schema: Any, path: str, reported: str | None = None) -> None:
        if not isinstance(schema, dict) or id(schema) in self._seen:
            return
        self._seen.add(id(schema))
        for keyword in _COMPOSITION_KEYWORDS:
            if keyword in schema and keyword != reported:
                self._add(keyword, f"{path}.{keyword}")
        for keyword in SUBSCHEMA_MAPS:
            for name, sub in _dict(schema.get(keyword)).items():
                self._schema(sub, f"{path}.{keyword}.{name}")
        for keyword in SUBSCHEMA_LISTS:
            for i, sub in enumerate(_list(schema.get(keyword))):
                self._schema(sub, f"{path}.{keyword}[{i}]")
        for keyword in SUBSCHEMAS:
            self._schema(schema.get(keyword), f"{path}.{keyword}")


def _operation_findings(tc: OpenAPITargetConfig, spec: dict[str, Any], loc: str) -> Iterator[Finding]:
    """What AWS refuses, or cannot call, in the operations of a spec."""
    reader = Spec(spec)

    def resolve(node: Any) -> dict[str, Any]:
        try:
            return reader.resolve(node)
        except (ValueError, TypeError):
            return {}  # a broken reference: the gateway does not start with it

    ids: list[str] = []
    headers: set[str] = set()
    no_id, media_types, one_of, arrays = [], [], [], []
    for path, raw in _dict(spec.get("paths")).items():
        item = resolve(raw)
        for method in HTTP_METHODS:
            op = item.get(method)
            if not isinstance(op, dict):
                continue
            name = f"{method.upper()} {path}"
            if op.get("operationId"):
                ids.append(str(op["operationId"]))
            else:
                no_id.append(name)
            for parameter in map(resolve, _list(item.get("parameters")) + _list(op.get("parameters"))):
                if parameter.get("in") == "header":
                    headers.add(str(parameter.get("name")))
            for media_type, media in _dict(resolve(op.get("requestBody")).get("content")).items():
                if not _known_media_type(media_type):
                    media_types.append(f"{name} ({media_type})")
                schema = resolve(_dict(media).get("schema"))
                if "oneOf" in schema:
                    one_of.append(name)
                elif schema.get("type") == "array":
                    arrays.append(name)

    for places, problem in (
        (no_id, "operationId is required on every operation (it becomes the tool name) -- missing on"),
        (_repeated(ids), "every operationId must be unique -- used more than once:"),
        (media_types, "request bodies must be JSON, XML or form data -- others at"),
        (one_of, "a request body whose schema is a `oneOf` is rejected -- at"),
    ):
        if places:
            yield Finding("ERROR", loc, f"{problem} {_listed(places)}")
    try:
        tc.metadata_configuration.reject_request_headers(headers, "is a parameter in the OpenAPI spec")
    except ValueError as exc:
        yield Finding("ERROR", loc.removesuffix(".spec"), f"rejected by CreateGatewayTarget: {exc}")
    if arrays:
        yield Finding(
            "WARN",
            loc,
            "for an array as request body AWS advertises a tool schema without the `body` argument it then asks for, "
            f"so agents are likely to fail there -- at {_listed(arrays)}",
        )


def _resolved_url(server: dict[str, Any]) -> str:
    """The server URL with its variables' defaults filled in."""
    url = server["url"]
    for name, variable in _dict(server.get("variables")).items():
        url = url.replace(f"{{{name}}}", str(_dict(variable).get("default", "")))
    return url


def _server_problem(server: Any) -> str | None:
    """Why AgentCore cannot call this ``servers[]`` entry (None = usable)."""
    url = _dict(server).get("url")
    if not isinstance(url, str) or not url:
        return "has no url"
    try:
        parts = urlsplit(_resolved_url(server))
        host = parts.hostname
    except ValueError:
        return f"{url!r} is not a valid URL"
    if parts.scheme.lower() != "https" or not host:
        return f"{url!r} is not an absolute https:// URL"
    return None


def _is_private(server: dict[str, Any]) -> bool:
    host = urlsplit(_resolved_url(server)).hostname or ""
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:  # a host name (never resolved: preflight does no DNS)
        return host == "localhost" or host.endswith(".localhost")


def _openapi_findings(cfg: GatewayConfig, tc: OpenAPITargetConfig, loc: str) -> Iterator[Finding]:
    try:
        spec = cfg.openapi_spec(tc)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        yield Finding("ERROR", f"{loc}.spec_file", f"cannot read the OpenAPI spec: {exc}")
        return
    loc = f"{loc}.spec"

    version = spec.get("openapi")
    if not _OPENAPI_VERSION_RE.fullmatch(str(version)):
        supported = "AgentCore supports OpenAPI 3.0 and 3.1"
        if version is None:
            declared = f"Swagger {spec['swagger']} spec" if "swagger" in spec else "spec"
            yield Finding("ERROR", loc, f"{declared} without an `openapi` version is rejected: {supported}")
            # Not OpenAPI 3 structure; the checks below would mislead.
            return
        yield Finding("WARN", loc, f"OpenAPI {version} is not a supported version: {supported}")

    yield from _operation_findings(tc, spec, loc)

    # Checked even when the local-only `base_url` overrides it: AgentCore only
    # ever sees the spec.
    servers = _list(spec.get("servers"))
    problems = [_server_problem(s) for s in servers]
    if None in problems:
        usable = [s for s, problem in zip(servers, problems, strict=True) if problem is None]
        if all(_is_private(s) for s in usable):
            yield Finding(
                "WARN",
                f"{loc}.servers",
                f"AgentCore blocks requests to private addresses: {_listed([repr(s['url']) for s in usable])}",
            )
    else:
        why = _listed([p for p in problems if p]) if problems else "none declared"
        hint = " (`base_url` is a local override and is not deployed)" if tc.base_url else ""
        yield Finding(
            "ERROR",
            f"{loc}.servers",
            f"AgentCore takes the endpoint from the spec, which needs an absolute https:// server URL: {why}{hint}",
        )

    for construct, paths in _OpenAPIScan(spec).found.items():
        accepted = construct in _ACCEPTED_CONSTRUCTS
        effect = "though AWS was measured to accept it" if accepted else "the tool may not work on AWS"
        yield Finding(
            "NOTICE" if accepted else "WARN",
            loc,
            f"{construct}: documented as unsupported for OpenAPI targets, {effect} -- at {_listed(paths)}",
        )


def _smithy_findings(cfg: GatewayConfig, tc: SmithyTargetConfig, loc: str) -> Iterator[Finding]:
    model = cfg.smithy_model(tc)
    try:
        prefix, differing = namespace(model), differing_operations(tc.name, model)
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        yield Finding("ERROR", f"{loc}.model", f"cannot read the Smithy model: {exc}")
        return
    if not prefix.startswith("com.amazonaws."):
        yield Finding(
            "ERROR",
            f"{loc}.model",
            f"service namespace {prefix!r}: CreateGatewayTarget only takes models of AWS services "
            "(namespace com.amazonaws.*)",
        )
    if differing:
        yield Finding(
            "WARN",
            f"{loc}.model",
            "AWS was measured to ignore jsonName, httpQuery names, httpPrefixHeaders and httpQueryParams, which "
            f"requests here follow: these operations may work here and fail on AWS -- {_listed(differing)}",
        )


def _interceptor_findings(cfg: GatewayConfig) -> Iterator[Finding]:
    """The rest of what AWS rejects (number, points, HTTP-only settings) fails when the config is loaded."""
    for i, interceptor in enumerate(cfg.interceptor_configurations):
        loc = f"interceptor_configurations[{i}]"
        timeout = interceptor.lambda_.timeout_sec
        if timeout > _MAX_TIMEOUT_SEC:
            yield Finding(
                "WARN",
                f"{loc}.lambda.timeout_sec",
                f"{timeout:g}s exceeds Lambda's maximum timeout of {_MAX_TIMEOUT_SEC:g}s",
            )
        if "RESPONSE" in interceptor.interception_points and not cfg.server.stateless:
            local = "" if interceptor.streaming_mode == "measured" else " (`streaming_mode: documented` is local-only)"
            yield Finding(
                "NOTICE",
                loc,
                "on a gateway with response streaming, AWS was measured to give a RESPONSE interceptor no body for "
                "streamed tools/call results and to ignore the body it returns, against its documentation, "
                f"unless something was streamed before the result: do not rely on it for redaction there{local}",
            )


def preflight(cfg: GatewayConfig) -> list[Finding]:
    """All findings for ``cfg``, config-only (no targets are constructed)."""
    findings: list[Finding] = []

    if not _GATEWAY_NAME_RE.fullmatch(cfg.server.name):
        findings.append(
            Finding(
                "ERROR",
                "server.name",
                f"gateway name {cfg.server.name!r} is rejected by CreateGateway: "
                "must be alphanumeric with single hyphens in between, at most 48 characters "
                "(pattern ([0-9a-zA-Z][-]?){1,48})",
            )
        )

    instructions = cfg.server.instructions
    if instructions is not None and not 1 <= len(instructions) <= _MAX_INSTRUCTIONS:
        findings.append(
            Finding(
                "ERROR",
                "server.instructions",
                f"{len(instructions)} characters is rejected by CreateGateway: must be 1 to {_MAX_INSTRUCTIONS}",
            )
        )

    if cfg.server.supported_versions is None:
        findings.append(
            Finding(
                "NOTICE",
                "server.supported_versions",
                "not set: clients may use any protocol version here, but a gateway created without "
                "supportedVersions accepts 2025-03-26 only",
            )
        )

    if "stateless" not in cfg.server.model_fields_set:
        findings.append(
            Finding(
                "NOTICE",
                "server.stateless",
                "not set: sessions and response streaming are on here, but a gateway has them only with "
                "sessionConfiguration and streamingConfiguration.enableResponseStreaming. Without them no "
                "progress, log messages, elicitation or sampling reach the client",
            )
        )

    findings.extend(_interceptor_findings(cfg))

    if len(cfg.targets) > _MAX_TARGETS_PER_GATEWAY:
        findings.append(
            Finding(
                "WARN",
                "targets",
                f"{len(cfg.targets)} targets exceeds the default quota of "
                f"{_MAX_TARGETS_PER_GATEWAY} targets per gateway",
            )
        )

    repeated = _repeated(tc.name for tc in cfg.targets)
    if repeated:
        findings.append(Finding("ERROR", "targets", f"target names must be unique -- repeated: {_listed(repeated)}"))

    for tc in cfg.targets:
        loc = f"targets[{tc.name}]"

        for reason, matches in _LOCAL_ONLY_RULES:
            if matches(tc):
                findings.append(
                    Finding(
                        "NOTICE",
                        loc,
                        f"{reason}: local-only, no AWS analog -- will need replacement before deploying",
                    )
                )
                break

        if not _TARGET_NAME_RE.fullmatch(tc.name):
            findings.append(
                Finding(
                    "ERROR",
                    loc,
                    f"target name {tc.name!r} is rejected by CreateGatewayTarget: "
                    "must be alphanumeric with single hyphens in between, at most 100 characters "
                    "(pattern ([0-9a-zA-Z][-]?){1,100}) -- underscores are NOT allowed",
                )
            )

        timeout = _target_timeout(tc)
        if timeout is not None and timeout > _MAX_TIMEOUT_SEC:
            findings.append(
                Finding(
                    "WARN",
                    f"{loc}.timeout_sec",
                    f"{timeout:g}s exceeds the gateway invocation timeout of {_MAX_TIMEOUT_SEC:g}s "
                    "(15 minutes, not adjustable): longer calls work locally but are cut off on AWS",
                )
            )

        if tc.type != "mock":
            for field, names in tc.metadata_configuration:
                if len(names) > _MAX_PROPAGATED_NAMES:
                    findings.append(
                        Finding(
                            "WARN",
                            f"{loc}.metadata_configuration.{field}",
                            f"{len(names)} entries exceeds the documented maximum of {_MAX_PROPAGATED_NAMES}",
                        )
                    )

        if tc.type == "mcp" and tc.url and not _MCP_ENDPOINT_RE.fullmatch(tc.url):
            findings.append(
                Finding(
                    "ERROR",
                    f"{loc}.url",
                    # The URL itself is not echoed: `${VAR}` may have put a secret in it.
                    "MCP endpoint is rejected by CreateGatewayTarget: must match https://.*",
                )
            )

        if tc.type == "openapi":
            findings.extend(_openapi_findings(cfg, tc, loc))

        if tc.type == "smithy":
            # Hard documented limit (deploy rejected), so ERROR not WARN.
            model_size = len(json.dumps(cfg.smithy_model(tc)).encode())
            if model_size > _MAX_SMITHY_MODEL_BYTES:
                findings.append(
                    Finding(
                        "ERROR",
                        f"{loc}.model",
                        f"Smithy model is {model_size} bytes, over the {_MAX_SMITHY_MODEL_BYTES}-byte (10 MB) limit",
                    )
                )

            findings.extend(_smithy_findings(cfg, tc, loc))

        tools = _declared_tools(cfg, tc)
        if tc.type == "lambda":
            if not tools:
                findings.append(Finding("ERROR", loc, "a Lambda target without tools is rejected"))
            # A name both in the file and inline is an override, not a duplicate.
            if repeated := _repeated(t.name for t in cfg.tools_from_file(tc)) + _repeated(t.name for t in tc.tools):
                findings.append(
                    Finding("ERROR", loc, f"tool names must be unique within a target -- repeated: {_listed(repeated)}")
                )
        if not tools:
            continue

        if len(tools) > _MAX_TOOLS_PER_TARGET:
            findings.append(
                Finding(
                    "WARN",
                    loc,
                    f"{len(tools)} tools exceeds the default quota of {_MAX_TOOLS_PER_TARGET} tools per target",
                )
            )

        for tool in tools:
            if "description" not in tool.model_fields_set:  # an empty one is accepted
                findings.append(
                    Finding(
                        "ERROR",
                        f"{loc}.tools[{tool.name}]",
                        "description is required by AgentCore's ToolDefinition (it may be empty)",
                    )
                )
            if len(tool.name) > _MAX_TOOL_NAME_LEN:
                findings.append(
                    Finding(
                        "WARN",
                        f"{loc}.tools[{tool.name[:32]}...]",
                        f"tool name is {len(tool.name)} characters, over the "
                        f"{_MAX_TOOL_NAME_LEN}-character tool name limit",
                    )
                )

            # Mock tools are never deployed, so only real targets are held to
            # SchemaDefinition.
            if tc.type == "lambda":
                findings.extend(_tool_schema_findings(tool, f"{loc}.tools[{tool.name}]"))

        # AgentCore's toolSchema.inlinePayload shape, measured as JSON.
        payload = [
            {
                "name": t.name,
                "description": t.description,
                "inputSchema": t.input_schema,
                **({"outputSchema": t.output_schema} if t.output_schema is not None else {}),
            }
            for t in tools
        ]
        size = len(json.dumps(payload, ensure_ascii=False).encode())
        if size > _MAX_INLINE_SCHEMA_BYTES:
            findings.append(
                Finding(
                    "WARN",
                    loc,
                    f"inline tool schema payload is {size} bytes, over the "
                    f"{_MAX_INLINE_SCHEMA_BYTES}-byte (1 MB) maximum inline schema size",
                )
            )

    return findings
