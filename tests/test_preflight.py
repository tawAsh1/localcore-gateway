from __future__ import annotations

import json

import pytest
import yaml

from localcore_gateway.__main__ import main
from localcore_gateway.config import GatewayConfig
from localcore_gateway.preflight import _MCP_ENDPOINT_RE, _SCHEMA_TYPES, Finding, preflight

_TOOL = {"name": "add", "description": "adds", "inputSchema": {"type": "object"}}


def _cfg(**overrides) -> GatewayConfig:
    raw = {
        "server": {"name": "my-gateway", "supported_versions": ["2025-11-25"], "stateless": False},
        "targets": [
            {
                "type": "lambda",
                "name": "demo",
                "lambda": {"backend": "native", "handler": "h.handler"},
                "tools": [_TOOL],
            }
        ],
    }
    raw.update(overrides)
    return GatewayConfig.model_validate(raw)


def _messages(cfg, severity):
    return [f.message for f in preflight(cfg) if f.severity == severity]


def test_clean_config_has_no_findings():
    assert preflight(_cfg()) == []


# --- ERROR: hard API validation ---


def test_bad_gateway_name_is_error():
    for name in ("has_underscore", "double--hyphen", "-leading", "x" * 49):
        cfg = _cfg(server={"name": name})
        assert any("CreateGateway" in m for m in _messages(cfg, "ERROR")), name


def test_underscore_target_name_is_error():
    # Passes local config validation today; AWS would reject it at deploy.
    cfg = _cfg(
        targets=[
            {
                "type": "lambda",
                "name": "my_target",
                "lambda": {"backend": "native", "handler": "h.handler"},
                "tools": [_TOOL],
            }
        ]
    )
    msgs = _messages(cfg, "ERROR")
    assert any("CreateGatewayTarget" in m and "underscores" in m for m in msgs)


def _lambda(*tools, **target):
    lam = {"backend": "native", "handler": "h.handler"}
    return {"type": "lambda", "name": "demo", "lambda": lam, "tools": list(tools), **target}


def test_missing_tool_description_is_error():
    cfg = _cfg(
        targets=[
            {
                "type": "lambda",
                "name": "demo",
                "lambda": {"backend": "native", "handler": "h.handler"},
                "tools": [{"name": "nodesc"}],
            }
        ]
    )
    assert any("description is required" in m for m in _messages(cfg, "ERROR"))


def test_lambda_tools_aws_accepted_have_no_findings():
    odd = {"a b!": {"type": "array"}, "x.y/z": {"type": "string"}}
    schema = {"type": "object", "properties": odd, "required": ["unknown"]}
    names = ["with space", "a!", "a.b", "a/b", "a___b", "x" * 130]
    tools = [{"name": n, "description": "", "inputSchema": schema} for n in names]
    assert preflight(_cfg(targets=[_lambda(*tools)])) == []


def test_repeated_names_are_errors(tmp_path):
    [finding] = preflight(_cfg(targets=[_lambda(_TOOL), _lambda(_TOOL)]))
    assert (finding.severity, finding.location) == ("ERROR", "targets")
    [finding] = preflight(_cfg(targets=[_lambda(_TOOL, _TOOL)]))
    assert (finding.severity, finding.location) == ("ERROR", "targets[demo]")
    assert finding.message.endswith("repeated: add")

    (tmp_path / "tools.json").write_text(json.dumps([_TOOL]))
    cfg = _cfg(targets=[_lambda(_TOOL, tool_schema_file="tools.json")])
    cfg.source_dir = str(tmp_path)
    assert preflight(cfg) == []  # an inline tool overrides one in the file


def test_no_lambda_tools_is_error(tmp_path):
    (tmp_path / "tools.json").write_text("[]")
    cfg = _cfg(targets=[_lambda(tool_schema_file="tools.json")])
    cfg.source_dir = str(tmp_path)
    [finding] = preflight(cfg)
    assert (finding.severity, finding.location) == ("ERROR", "targets[demo]")


# --- WARN: default service quotas ---


def test_too_many_targets_is_warn():
    targets = [
        {
            "type": "lambda",
            "name": f"t{i}",
            "lambda": {"backend": "native", "handler": "h.handler"},
            "tools": [_TOOL],
        }
        for i in range(101)
    ]
    assert any("targets per gateway" in m for m in _messages(_cfg(targets=targets), "WARN"))


def test_too_many_tools_is_warn():
    tools = [{**_TOOL, "name": f"tool{i}"} for i in range(1001)]
    cfg = _cfg(
        targets=[
            {"type": "lambda", "name": "demo", "lambda": {"backend": "native", "handler": "h.handler"}, "tools": tools}
        ]
    )
    assert any("tools per target" in m for m in _messages(cfg, "WARN"))


def test_long_tool_name_is_warn():
    tools = [{**_TOOL, "name": "x" * 257}]
    cfg = _cfg(
        targets=[
            {"type": "lambda", "name": "demo", "lambda": {"backend": "native", "handler": "h.handler"}, "tools": tools}
        ]
    )
    assert any("tool name limit" in m for m in _messages(cfg, "WARN"))


def test_oversized_inline_schema_is_warn():
    big = {**_TOOL, "inputSchema": {"type": "object", "description": "x" * 1_000_001}}
    cfg = _cfg(
        targets=[
            {"type": "lambda", "name": "demo", "lambda": {"backend": "native", "handler": "h.handler"}, "tools": [big]}
        ]
    )
    assert any("inline schema size" in m for m in _messages(cfg, "WARN"))


def test_excessive_timeout_is_warn():
    cfg = _cfg(
        targets=[
            {
                "type": "lambda",
                "name": "demo",
                "lambda": {"backend": "native", "handler": "h.handler", "timeout_sec": 901},
                "tools": [_TOOL],
            }
        ]
    )
    assert any("invocation timeout" in m for m in _messages(cfg, "WARN"))
    cfg = _cfg(targets=[{"type": "mcp", "name": "up", "url": "http://h/mcp", "timeout_sec": 1200}])
    assert any("invocation timeout" in m for m in _messages(cfg, "WARN"))


def test_timeout_is_not_called_adjustable():
    # The one gateway limit of these that AWS lists as NOT adjustable.
    cfg = _cfg(targets=[{"type": "mcp", "name": "up", "url": "https://h/mcp", "timeout_sec": 901}])
    [finding] = preflight(cfg)
    assert finding.severity == "WARN"
    assert "not adjustable" in finding.message


# --- Lambda tool schemas (AgentCore SchemaDefinition) ---


def _lambda_cfg(input_schema, output_schema=None) -> GatewayConfig:
    tool = {"name": "t", "description": "d", "inputSchema": input_schema}
    if output_schema is not None:
        tool["outputSchema"] = output_schema
    target = {"type": "lambda", "name": "demo", "lambda": {"backend": "native", "handler": "h.handler"}}
    return _cfg(targets=[{**target, "tools": [tool]}])


def _obj(**properties):
    return {"type": "object", "properties": properties}


_VALID_SCHEMAS = {
    "bare": {"type": "object"},
    "all types": _obj(**{t: {"type": t} for t in ("string", "number", "object", "array", "boolean", "integer")}),
    "nested": {
        "type": "object",
        "description": "d",
        "required": ["rows"],
        "properties": {
            "rows": {"type": "array", "items": {"type": "object", "properties": {"id": {"type": "string"}}}},
        },
    },
    # Properties that are merely named like keywords.
    "keyword names": _obj(
        **{
            name: {"type": "string", "description": "d"}
            for name in ("enum", "default", "additionalProperties", "$ref", "type", "items", "properties", "required")
        }
    ),
}

# schema -> what the finding must name.
_INVALID_SCHEMAS = {
    "enum": (_obj(u={"type": "string", "enum": ["c"]}), "inputSchema.properties.u.enum"),
    "default": (_obj(u={"type": "string", "default": "c"}), "inputSchema.properties.u.default"),
    "additionalProperties": ({"type": "object", "additionalProperties": False}, "inputSchema.additionalProperties"),
    "nested in items": (
        _obj(l={"type": "array", "items": _obj(x={"type": "string", "format": "date"})}),
        "inputSchema.properties.l.items.properties.x.format",
    ),
    "anyOf": (_obj(u={"anyOf": [{"type": "string"}]}), "inputSchema.properties.u.anyOf"),
    "list type": (_obj(u={"type": ["string", "null"]}), 'inputSchema.properties.u.type (["string", "null"])'),
    "missing type": (_obj(u={"description": "d"}), "inputSchema.properties.u.type (missing)"),
    "missing top type": ({"properties": {}}, "inputSchema.type (missing)"),
    "boolean schema": (_obj(u=True), "inputSchema.properties.u (must be a schema object)"),
    "tuple items": (
        _obj(u={"type": "array", "items": [{"type": "string"}]}),
        "inputSchema.properties.u.items (must be a schema object)",
    ),
    "required flag": (_obj(u={"type": "string", "required": True}), "inputSchema.properties.u.required (must be"),
    "null properties": ({"type": "object", "properties": None}, "inputSchema.properties (must be a mapping)"),
    "null description": ({"type": "object", "description": None}, "inputSchema.description (must be a string)"),
}

# Rejected per the docs, but not checked client-side by botocore.
_INVALID_SERVICE_SIDE = {
    "unknown type": (_obj(u={"type": "null"}), 'inputSchema.properties.u.type ("null")'),
}


def test_non_object_top_level_is_only_a_warning():
    # AWS accepted a top-level array.
    [finding] = preflight(_lambda_cfg({"type": "array", "items": {"type": "string"}}))
    assert finding.severity == "WARN"
    assert finding.message.endswith('-- at inputSchema.type ("array")')


def test_more_propagated_names_than_documented_is_a_warning():
    # AWS documents 10 and accepted 11.
    metadata = {"allowed_request_headers": [f"x-{i}" for i in range(11)], "allowed_query_parameters": ["q"]}
    target = {"type": "mcp", "name": "up", "url": "https://h.example/mcp", "metadata_configuration": metadata}
    [finding] = preflight(_cfg(targets=[target]))
    assert finding.severity == "WARN"
    assert finding.location == "targets[up].metadata_configuration.allowed_request_headers"


@pytest.mark.parametrize("schema", _VALID_SCHEMAS.values(), ids=_VALID_SCHEMAS)
def test_valid_lambda_schema_has_no_findings(schema):
    assert preflight(_lambda_cfg(schema, schema)) == []


_ALL_INVALID = {**_INVALID_SCHEMAS, **_INVALID_SERVICE_SIDE}


@pytest.mark.parametrize(("schema", "expected"), _ALL_INVALID.values(), ids=_ALL_INVALID)
def test_invalid_lambda_schema_is_error(schema, expected):
    findings = preflight(_lambda_cfg(schema))
    assert {f.severity for f in findings} == {"ERROR"}
    assert {f.location for f in findings} == {"targets[demo].tools[t]"}
    assert any(expected in f.message for f in findings)


def test_output_schema_is_checked_too():
    [finding] = preflight(_lambda_cfg({"type": "object"}, _obj(u={"type": "string", "enum": ["c"]})))
    assert "outputSchema.properties.u.enum" in finding.message
    assert "inputSchema" not in finding.message


def test_tool_schema_file_is_checked(tmp_path):
    (tmp_path / "tools.json").write_text(json.dumps({**_TOOL, "inputSchema": {"type": "object", "title": "T"}}))
    cfg = _cfg(
        targets=[
            {
                "type": "lambda",
                "name": "demo",
                "lambda": {"backend": "native", "handler": "h.handler"},
                "tool_schema_file": "tools.json",
            }
        ]
    )
    cfg.source_dir = str(tmp_path)
    [finding] = preflight(cfg)
    assert "inputSchema.title" in finding.message


def test_large_schema_findings_are_grouped():
    schema = _obj(**{f"p{i}": {"type": "string", "enum": ["x"], "default": "x"} for i in range(200)})
    [finding] = preflight(_lambda_cfg(schema))
    assert "default (x200), enum (x200)" in finding.message
    assert "inputSchema.properties.p0.enum" in finding.message
    assert "and 395 more" in finding.message
    assert len(finding.message) < 500


def test_mock_tool_schemas_are_not_held_to_schema_definition():
    tool = {**_TOOL, "inputSchema": _obj(u={"type": "string", "enum": ["c"]}), "response": 1}
    cfg = _cfg(targets=[{"type": "mock", "name": "m", "tools": [tool]}])
    assert [f.severity for f in preflight(cfg)] == ["NOTICE"]


def test_lambda_schema_verdicts_match_the_aws_service_model():
    """Ground truth: botocore validates against the shipped service model, offline."""
    session = pytest.importorskip("botocore.session").get_session()
    validate = pytest.importorskip("botocore.validate")
    if "bedrock-agentcore-control" not in session.get_available_services():
        pytest.skip("this botocore has no bedrock-agentcore-control model")
    model = session.get_service_model("bedrock-agentcore-control")
    shape = model.operation_model("CreateGatewayTarget").input_shape

    def rejected(schema) -> bool:
        tool = {"name": "t", "description": "d", "inputSchema": schema}
        params = {
            "gatewayIdentifier": "gw",
            "name": "t",
            "targetConfiguration": {
                "mcp": {"lambda": {"lambdaArn": "arn", "toolSchema": {"inlinePayload": [tool]}}},
            },
        }
        return validate.ParamValidator().validate(params, shape).has_errors()

    assert [n for n, s in _VALID_SCHEMAS.items() if rejected(s)] == []
    assert [n for n, (s, _) in _INVALID_SCHEMAS.items() if not rejected(s)] == []
    # The parts botocore does not enforce client-side, read from the model.
    assert tuple(model.shape_for("SchemaType").enum) == _SCHEMA_TYPES
    endpoint = model.shape_for("McpServerTargetConfiguration").members["endpoint"]
    assert endpoint.metadata["pattern"] == _MCP_ENDPOINT_RE.pattern


# --- MCP targets ---


def test_http_mcp_url_is_error():
    cfg = _cfg(targets=[{"type": "mcp", "name": "up", "url": "http://h/mcp?key=s3cret"}])
    [finding] = preflight(cfg)
    assert (finding.severity, finding.location) == ("ERROR", "targets[up].url")
    assert "https://.*" in finding.message
    assert "s3cret" not in finding.message  # may come from ${VAR}


def test_https_mcp_and_stdio_targets_are_not_url_errors():
    cfg = _cfg(
        targets=[
            {"type": "mcp", "name": "up", "url": "https://h/mcp"},
            {"type": "mcp", "name": "loc", "command": "python3"},
        ]
    )
    assert _messages(cfg, "ERROR") == []


# --- OpenAPI targets ---


def _spec(**overrides):
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "https://api.example.com/v1"}],
        "paths": {"/x": {"get": {"operationId": "getX", "responses": {"200": {"description": "ok"}}}}},
    }
    return {**spec, **overrides}


def _openapi(spec, **target) -> list[Finding]:
    return preflight(_cfg(targets=[{"type": "openapi", "name": "api", "spec": spec, **target}]))


def _op(**overrides):
    return _spec(paths={"/x": {"post": {"operationId": "x", "responses": {}, **overrides}}})


def _json(schema):
    return {"content": {"application/json; charset=utf-8": {"schema": schema}}}


@pytest.mark.parametrize("version", ["3.0", "3.0.3", "3.1.0", 3.0, 3.1])
def test_supported_openapi_version_has_no_findings(version):
    assert _openapi(_spec(openapi=version)) == []


@pytest.mark.parametrize("version", ["2.0", "3.2.0", "3", "3.10.0"])
def test_undocumented_openapi_version_is_warn(version):
    [finding] = _openapi(_spec(openapi=version))
    assert finding.severity == "WARN"
    assert f"OpenAPI {version} is not a supported version" in finding.message


@pytest.mark.parametrize(("spec", "named"), [({"swagger": "2.0"}, "Swagger 2.0 spec"), ({"info": {}}, "spec")])
def test_missing_openapi_version_is_error(spec, named):
    [finding] = _openapi({**spec, "paths": {"/x": {"get": {}}}})
    assert finding.severity == "ERROR"
    assert finding.message.startswith(f"{named} without an `openapi` version")


def test_missing_operation_ids_are_grouped():
    paths = {f"/p{i}": {"get": {"responses": {}}, "parameters": [], "x-ext": {}} for i in range(50)}
    paths["/ok"] = {"get": {"operationId": "ok", "responses": {}}}
    [finding] = _openapi(_spec(paths=paths))
    assert finding.severity == "ERROR"
    assert "GET /p0" in finding.message
    assert "and 45 more" in finding.message


def test_missing_operation_id_behind_a_path_item_ref():
    spec = _spec(
        openapi="3.1.0",
        paths={"/x": {"$ref": "#/components/pathItems/X"}},
        components={"pathItems": {"X": {"get": {"responses": {}}}}},
    )
    [finding] = _openapi(spec)
    assert "GET /x" in finding.message


@pytest.mark.parametrize(
    "servers",
    [
        [{"url": "https://{t}.example.com/v1", "variables": {"t": {"default": "a", "enum": ["a"]}}}],
        [{"url": "{base}/v1", "variables": {"base": {"default": "https://api.example.com"}}}],
        [{"url": "http://localhost:8000"}, {"url": "https://api.example.com"}],
        [{"url": "https://8.8.8.8/"}],
        [{"url": "https://10.0.0.5"}, {"url": "https://api.example.com"}],
    ],
)
def test_usable_servers_have_no_findings(servers):
    assert _openapi(_spec(servers=servers)) == []


@pytest.mark.parametrize(
    ("servers", "why"),
    [
        ([], "none declared"),
        (None, "none declared"),
        ([{"url": "/v1"}], "not an absolute"),
        ([{"url": "api.example.com/v1"}], "not an absolute"),
        ([{"url": "{base}/v1"}], "not an absolute"),
        ([{"url": "https://[bad"}], "not a valid URL"),
        ([{}], "has no url"),
        ([{"url": "http://api.example.com"}], "not an absolute https:// URL"),
        ([{"url": "http://localhost:8000"}], "not an absolute https:// URL"),
    ],
)
def test_unusable_servers_are_error(servers, why):
    [finding] = _openapi(_spec(servers=servers))
    assert (finding.severity, finding.location) == ("ERROR", "targets[api].spec.servers")
    assert why in finding.message


@pytest.mark.parametrize("url", ["https://10.0.0.5/v1", "https://[::1]:8443", "https://localhost:8443", "https://{h}"])
def test_private_server_is_warn(url):
    [finding] = _openapi(_spec(servers=[{"url": url, "variables": {"h": {"default": "[fd00::1]"}}}]))
    assert (finding.severity, finding.location) == ("WARN", "targets[api].spec.servers")
    assert "private addresses" in finding.message


def test_base_url_does_not_stand_in_for_servers():
    [finding] = _openapi(_spec(servers=[]), base_url="https://api.example.com")
    assert "`base_url` is a local override" in finding.message
    # ...and the usual local override of a deployable spec is fine.
    assert _openapi(_spec(), base_url="http://localhost:8000") == []


@pytest.mark.parametrize(
    ("spec", "construct", "path"),
    [
        (
            _op(requestBody=_json(_obj(a={"oneOf": []}))),
            "oneOf",
            "paths./x.post.requestBody.content.application/json; charset=utf-8.schema.properties.a.oneOf",
        ),
        (
            _spec(components={"schemas": {"P": _obj(a={"type": "array", "items": {"anyOf": []}})}}),
            "anyOf",
            "components.schemas.P.properties.a.items.anyOf",
        ),
        (_spec(components={"schemas": {"P": {"allOf": []}}}), "allOf", "components.schemas.P.allOf"),
        (
            _op(parameters=[{"name": "q", "in": "query", "schema": {"anyOf": []}}]),
            "anyOf",
            "paths./x.post.parameters[q].schema.anyOf",
        ),
        (
            _op(parameters=[{"name": "f", "in": "query", "style": "deepObject"}]),
            "complex parameter serialization",
            "paths./x.post.parameters[f]",
        ),
        (
            _op(parameters=[{"name": "p", "in": "path", "explode": True}]),
            "complex parameter serialization",
            "paths./x.post.parameters[p]",
        ),
        (
            _op(responses={"200": {"content": {"image/png": {}}}}),
            "media types",
            "paths./x.post.responses.200.content.image/png",
        ),
        (_op(callbacks={"cb": {}}), "callbacks", "paths./x.post.callbacks"),
        (_op(responses={"200": {"links": {"l": {}}}}), "links", "paths./x.post.responses.200.links"),
        (_spec(webhooks={"w": {}}), "webhooks", "webhooks"),
    ],
)
def test_unsupported_openapi_constructs(spec, construct, path):
    [finding] = _openapi(spec)
    severity = "NOTICE" if construct in ("anyOf", "allOf", "callbacks") else "WARN"  # AWS accepted these
    assert (finding.severity, finding.location) == (severity, "targets[api].spec")
    assert finding.message.startswith(construct)
    assert finding.message.endswith(f"-- at {path}")


@pytest.mark.parametrize(
    ("spec", "message"),
    [
        (_op(requestBody=_json({"oneOf": []})), "a request body whose schema is a `oneOf` is rejected -- at POST /x"),
        (
            _spec(
                paths={"/x": {"post": {"operationId": "x", "requestBody": {"$ref": "#/components/requestBodies/B"}}}},
                components={"requestBodies": {"B": _json({"$ref": "#/components/x"})}, "x": {"oneOf": []}},
            ),
            "a request body whose schema is a `oneOf` is rejected -- at POST /x",
        ),
        (_op(requestBody={"content": {"text/plain": {}}}), "others at POST /x (text/plain)"),
        (_spec(paths={p: {"get": {"operationId": "same"}} for p in ("/a", "/b")}), "used more than once: same"),
    ],
)
def test_openapi_operations_aws_refused_are_errors(spec, message):
    [finding] = _openapi(spec)
    assert (finding.severity, finding.location) == ("ERROR", "targets[api].spec")
    assert finding.message.endswith(message)


def test_allowlisted_header_of_the_spec_is_error():
    spec = _op(parameters=[{"$ref": "#/components/parameters/H"}])
    spec["components"] = {"parameters": {"H": {"name": "X-Tenant", "in": "header"}}}
    [finding] = _openapi(spec, metadata_configuration={"allowed_request_headers": ["x-tenant"]})
    assert (finding.severity, finding.location) == ("ERROR", "targets[api]")
    assert "'x-tenant' is a parameter in the OpenAPI spec" in finding.message


def test_array_request_body_is_warn():
    [finding] = _openapi(_op(requestBody=_json({"type": "array", "items": {"type": "integer"}})))
    assert (finding.severity, finding.location) == ("WARN", "targets[api].spec")
    assert finding.message.endswith("at POST /x")


def test_valid_openapi_spec_has_no_findings():
    lookalikes = {
        "type": "object",
        "properties": {"oneOf": {"type": "string"}, "links": {"type": "string"}},
        "example": {"anyOf": [1]},
        "default": {"allOf": [1]},
        "x-internal": {"oneOf": []},
    }
    parameters = [
        {"name": "id", "in": "path", "required": True, "style": "simple", "explode": False},
        {"name": "tags", "in": "query", "style": "form", "explode": True, "schema": {"type": "array"}},
        {"name": "ids", "in": "query", "explode": False},
        {"name": "h", "in": "header"},
        {"name": "c", "in": "cookie"},
        {"$ref": "#/components/parameters/Shared"},
    ]
    spec = _op(
        parameters=parameters,
        requestBody=_json(lookalikes),
        responses={"200": {"content": {"application/xml": {}}, "headers": {"X-A": {"schema": {"type": "string"}}}}},
    )
    spec["components"] = {
        "schemas": {"callbacks": lookalikes, "Node": _obj(next={"$ref": "#/components/schemas/Node"})},
        "parameters": {"Shared": {"name": "s", "in": "query"}},
        # Ignored by the local gateway as on AWS, and in nearly every real spec.
        "securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "X"}},
    }
    assert _openapi(spec) == []


def test_openapi_spec_file_is_checked(tmp_path):
    # A YAML alias cycle must not recurse forever.
    schema = "{type: object, properties: {next: *n, v: {oneOf: []}}}"
    (tmp_path / "api.yaml").write_text(
        "openapi: 3.0.0\nservers: [{url: https://api.example.com}]\npaths: {}\n"
        f"components: {{schemas: {{Node: &n {schema}}}}}\n"
    )
    cfg = _cfg(targets=[{"type": "openapi", "name": "api", "spec_file": "api.yaml"}])
    cfg.source_dir = str(tmp_path)
    [finding] = preflight(cfg)
    assert "components.schemas.Node.properties.v.oneOf" in finding.message


@pytest.mark.parametrize("content", [None, "[1]", "a: ["])
def test_unreadable_openapi_spec_file_is_error(tmp_path, content):
    if content is not None:
        (tmp_path / "api.yaml").write_text(content)
    cfg = _cfg(targets=[{"type": "openapi", "name": "api", "spec_file": "api.yaml"}])
    cfg.source_dir = str(tmp_path)
    [finding] = preflight(cfg)
    assert (finding.severity, finding.location) == ("ERROR", "targets[api].spec_file")


def test_malformed_openapi_spec_does_not_crash():
    components = {"schemas": [], "parameters": {"p": None}, "responses": {"r": 1}}
    paths = {"/a": None, "/b": {"get": []}, "/c": {"parameters": [1], "get": {"operationId": "c", "responses": []}}}
    assert _openapi(_spec(paths=paths, components=components)) == []


# --- NOTICE: local-only constructs ---


def test_local_only_targets_are_notices():
    cfg = _cfg(
        targets=[
            {"type": "mock", "name": "m", "tools": [{**_TOOL, "response": 1}]},
            {"type": "aws-gateway", "name": "prod", "url": "http://h/mcp"},
            {"type": "mcp", "name": "loc", "command": "python3"},
        ]
    )
    notices = _messages(cfg, "NOTICE")
    assert len(notices) == 3
    assert all("local-only, no AWS analog" in m for m in notices)


def test_url_mode_mcp_target_is_not_a_notice():
    cfg = _cfg(targets=[{"type": "mcp", "name": "up", "url": "http://h/mcp"}])
    assert _messages(cfg, "NOTICE") == []


def test_unset_supported_versions_is_a_notice():
    [finding] = preflight(_cfg(server={"stateless": False}))
    assert (finding.severity, finding.location) == ("NOTICE", "server.supported_versions")
    assert "2025-03-26 only" in finding.message


def test_unset_stateless_is_a_notice():
    [finding] = preflight(_cfg(server={"supported_versions": ["2025-11-25"]}))
    assert (finding.severity, finding.location) == ("NOTICE", "server.stateless")
    assert "enableResponseStreaming" in finding.message


@pytest.mark.parametrize(("length", "errors"), [(0, 1), (1, 0), (2048, 0), (2049, 1)])
def test_instructions_length_is_error(length, errors):
    assert len(_messages(_cfg(server={"instructions": "x" * length}), "ERROR")) == errors


def test_preflight_constructs_no_targets():
    # An unreachable MCP upstream must not matter: preflight is config-only
    # (target construction would fire eager discovery against the URL).
    cfg = _cfg(targets=[{"type": "mcp", "name": "up", "url": "https://127.0.0.1:9/mcp"}])
    assert preflight(cfg) == []


# --- lcgw preflight CLI ---


def _write(tmp_path, raw) -> str:
    p = tmp_path / "gw.yaml"
    p.write_text(yaml.safe_dump(raw))
    return str(p)


def test_cli_clean_config_exits_zero(tmp_path, capsys):
    path = _write(
        tmp_path,
        {
            "server": {"supported_versions": ["2025-11-25"], "stateless": False},
            "targets": [
                {
                    "type": "lambda",
                    "name": "demo",
                    "lambda": {"backend": "native", "handler": "h.handler"},
                    "tools": [_TOOL],
                }
            ],
        },
    )
    assert main(["preflight", "-c", path]) == 0
    assert "no findings" in capsys.readouterr().out


def test_cli_error_exits_one(tmp_path, capsys):
    path = _write(
        tmp_path,
        {
            "server": {"supported_versions": ["2025-11-25"], "stateless": False},
            "targets": [
                {
                    "type": "lambda",
                    "name": "bad_name",
                    "lambda": {"backend": "native", "handler": "h.handler"},
                    "tools": [_TOOL],
                }
            ],
        },
    )
    assert main(["preflight", "-c", path]) == 1
    out = capsys.readouterr().out
    assert "ERROR  targets[bad_name]:" in out
    assert "1 error(s), 0 warning(s), 0 notice(s)" in out


def test_cli_warn_exit_depends_on_strict(tmp_path, capsys):
    path = _write(
        tmp_path,
        {
            "targets": [
                {
                    "type": "lambda",
                    "name": "demo",
                    "lambda": {"backend": "native", "handler": "h.handler", "timeout_sec": 901},
                    "tools": [_TOOL],
                }
            ]
        },
    )
    assert main(["preflight", "-c", path]) == 0
    capsys.readouterr()
    assert main(["preflight", "-c", path, "--strict"]) == 1
    assert "WARN" in capsys.readouterr().out
