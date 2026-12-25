from __future__ import annotations

import httpx
import pytest
from fastmcp import Client

from localcore_gateway.config import GatewayConfig
from localcore_gateway.gateway import build_gateway
from localcore_gateway.targets.openapi_target import OpenAPITarget, _build_auth, _Spec

# operationId chosen to expose FastMCP's slugify/split: it has '-', '.', and
# '__'. AgentCore uses it verbatim; FastMCP's own naming would mangle it.
OP = "weird-Op.v2__x"
SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "t", "version": "1"},
    "servers": [{"url": "https://api.test.local/v1"}],
    "paths": {
        "/things": {
            "get": {
                "operationId": OP,
                "parameters": [
                    {
                        "name": "q",
                        "in": "query",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "responses": {
                    "200": {
                        "description": "ok",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            }
        }
    },
}


def _target(handler, *, auth: dict | None = None) -> OpenAPITarget:
    tcfg = {"type": "openapi", "name": "api", "spec": SPEC}
    if auth is not None:
        tcfg["auth"] = auth
    gw = GatewayConfig.model_validate({"targets": [tcfg]})
    tc = gw.targets[0]
    tgt = OpenAPITarget(tc, gw)
    mc = httpx.AsyncClient(
        base_url=str(tgt._client.base_url),
        transport=httpx.MockTransport(handler),
        auth=_build_auth(tc.auth),
    )
    tgt._client = mc
    return tgt


def test_operation_id_is_verbatim_not_slugified():
    tgt = _target(lambda _req: httpx.Response(200, json={}))
    names = [td.name for td in tgt.list_tools()]
    assert names == [OP]  # NOT "weird_Op_v2" / split at "__"


async def test_param_translated_to_http_and_result():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["path"] = req.url.path
        seen["q"] = req.url.params.get("q")
        return httpx.Response(200, json={"ok": 1})

    tgt = _target(handler)
    out = await tgt.call_tool(OP, {"q": "hello"})
    await tgt.aclose()
    assert seen == {"path": "/v1/things", "q": "hello"}
    assert out.payload == {"ok": 1}
    assert not out.is_error


async def test_header_api_key_injected():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["k"] = req.headers.get("X-Key")
        return httpx.Response(200, json={})

    tgt = _target(handler, auth={"type": "apikey", "in": "header", "name": "X-Key", "value": "s3cr3t"})
    await tgt.call_tool(OP, {"q": "x"})
    await tgt.aclose()
    assert seen["k"] == "s3cr3t"


async def test_query_api_key_injected():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["k"] = req.url.params.get("api_key")
        return httpx.Response(200, json={})

    tgt = _target(handler, auth={"type": "apikey", "in": "query", "name": "api_key", "value": "qk"})
    await tgt.call_tool(OP, {"q": "x"})
    await tgt.aclose()
    assert seen["k"] == "qk"


async def test_bearer_auth_injected():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["a"] = req.headers.get("Authorization")
        return httpx.Response(200, json={})

    tgt = _target(handler, auth={"type": "bearer", "value": "tok"})
    await tgt.call_tool(OP, {"q": "x"})
    await tgt.aclose()
    assert seen["a"] == "Bearer tok"


def test_missing_operation_id_is_rejected():
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "servers": [{"url": "https://api.test.local"}],
        "paths": {"/p": {"get": {"responses": {"200": {"description": "ok"}}}}},
    }
    gw = GatewayConfig.model_validate({"targets": [{"type": "openapi", "name": "api", "spec": spec}]})
    with pytest.raises(ValueError, match="operationId is required"):
        OpenAPITarget(gw.targets[0], gw)


async def test_gateway_aggregation_uses_verbatim_prefix():
    gw = GatewayConfig.model_validate({"targets": [{"type": "openapi", "name": "api", "spec": SPEC}]})
    mcp, targets = build_gateway(gw)
    try:
        async with Client(mcp) as c:
            names = {t.name for t in await c.list_tools()}
        assert f"api___{OP}" in names  # target___<operationId>, verbatim
    finally:
        for t in targets:
            await t.aclose()


# --- schemas and requests as measured on AWS (docs/aws-observed-behavior.md) ---

REF = "#/components/schemas/"
COMPONENTS = {
    "schemas": {
        "Named": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string", "minLength": 1}}},
        "Pet": {
            "allOf": [
                {"$ref": f"{REF}Named"},
                {
                    "type": "object",
                    "required": ["id"],
                    "additionalProperties": False,
                    "properties": {
                        "id": {"type": "integer", "format": "int64", "readOnly": True},
                        "default": {"type": "string", "nullable": True, "default": "x"},
                        "parent": {"$ref": f"{REF}Pet"},
                        "age": {"type": "integer", "minimum": 0, "exclusiveMinimum": True},
                    },
                },
            ]
        },
    },
    "parameters": {
        "Id": {"name": "id", "in": "path", "required": True, "description": "the id", "schema": {"type": "string"}}
    },
}


def _operation(path: str = "/x", method: str = "post", item: dict | None = None, **op) -> OpenAPITarget:
    """A target with one operation, `op`. No `responses`: AWS accepts that too."""
    spec = {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "components": COMPONENTS,
        "paths": {path: {**(item or {}), method: {"operationId": "op", **op}}},
    }
    target = {"type": "openapi", "name": "api", "spec": spec, "base_url": "http://api.test/v1"}
    gw = GatewayConfig.model_validate({"targets": [target]})
    return OpenAPITarget(gw.targets[0], gw)


def _body(schema: dict, media_type: str = "application/json", required: bool = True) -> dict:
    return {"required": required, "content": {media_type: {"schema": schema}}}


async def _sent(target: OpenAPITarget, arguments: dict) -> httpx.Request:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    target._client = httpx.AsyncClient(base_url="http://api.test/v1", transport=httpx.MockTransport(handler))
    out = await target.call_tool("op", arguments)
    assert not out.is_error, out.payload
    return requests[0]


@pytest.mark.parametrize(
    ("op", "description"),
    [({"description": "d", "summary": "s"}, "d"), ({"summary": "s"}, "s"), ({}, "op")],
)
def test_description(op, description):
    assert _operation(**op).list_tools()[0].description == description


def test_schema_is_inlined_and_a_shared_name_is_one_argument():
    target = _operation(
        "/pets/{id}",
        item={"parameters": [{"$ref": "#/components/parameters/Id"}]},
        parameters=[{"name": "q", "in": "query", "description": "a query", "schema": {"type": "string"}}],
        requestBody=_body({"$ref": f"{REF}Pet"}),
    )
    assert target.list_tools()[0].input_schema == {
        "type": "object",
        "properties": {
            "id": {"type": "integer", "format": "int64"},
            "q": {"type": "string", "description": "a query"},
            "name": {"type": "string", "minLength": 1},
            "default": {"type": "string"},
            "parent": {},  # recursive
            "age": {"type": "integer", "exclusiveMinimum": 0},
        },
        "required": ["id", "name"],
        "additionalProperties": False,
    }


async def test_a_shared_argument_goes_to_both_places():
    target = _operation(
        "/pets/{id}",
        item={"parameters": [{"$ref": "#/components/parameters/Id"}]},
        requestBody=_body({"$ref": f"{REF}Pet"}),
    )
    request = await _sent(target, {"id": 5, "name": "a"})
    assert request.url.path == "/v1/pets/5"
    assert request.content == b'{"name":"a","id":5}'
    assert request.headers["content-type"] == "application/json"


@pytest.mark.parametrize(
    ("parameter", "arguments", "query"),
    [
        ({"schema": {"type": "array"}}, {"p": [1, 2]}, "p=1%2C2"),
        ({"schema": {"type": "array"}, "explode": False}, {"p": [1, 2]}, "p=1%2C2"),
        ({"schema": {"type": "array"}}, {"p": []}, "p"),
        ({"schema": {"type": "boolean"}}, {"p": True}, "p=true"),
        ({"schema": {"type": "string"}}, {"p": "a b/\u3042"}, "p=a%20b%2F%E3%81%82"),
        ({"schema": {"type": "string", "default": "dflt"}}, {}, "p=dflt"),
        ({"schema": {"type": "boolean", "default": False}}, {}, "p=false"),
        ({"schema": {"type": "string", "default": "dflt"}}, {"p": "x"}, "p=x"),
        ({"schema": {"type": "string"}}, {}, ""),
        # Not measured.
        ({"schema": {"type": "object"}, "style": "deepObject"}, {"p": {"a": 1, "b": True}}, "p%5Ba%5D=1&p%5Bb%5D=true"),
        ({"schema": {"type": "object"}}, {"p": {"a": 1, "b": 2}}, "a=1&b=2"),
        ({"schema": {"type": "object"}, "explode": False}, {"p": {"a": 1}}, "p=a%2C1"),
        ({"schema": {"type": "array"}, "style": "pipeDelimited"}, {"p": [1, 2]}, "p=1%7C2"),
    ],
)
async def test_query(parameter, arguments, query):
    target = _operation(method="get", parameters=[{"name": "p", "in": "query", **parameter}])
    assert (await _sent(target, arguments)).url.query.decode() == query


async def test_other_parameters():
    schema = {"schema": {}}
    target = _operation(
        "/f/{a.b}",
        "get",
        parameters=[
            {"name": "a.b", "in": "path", "required": True, **schema},
            {"name": "x-list", "in": "header", **schema},
            {"name": "c", "in": "cookie", **schema},
        ],
    )
    request = await _sent(target, {"a.b": "p q", "x-list": ["x", "y"], "c": 1})
    assert request.url.raw_path == b"/v1/f/p%20q"
    assert (request.headers["x-list"], request.headers["cookie"]) == ("x,y", "c=1")
    out = await target.call_tool("op", {"a.b": "../admin"})
    assert out.is_error
    assert "dot segments" in out.payload["errorMessage"]


OBJECT = {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "integer"}}}


@pytest.mark.parametrize(
    ("body", "arguments", "content_type", "content"),
    [
        (_body(OBJECT, "application/x-www-form-urlencoded"), {"a": "x y", "b": 2}, "form", b"a=x+y&b=2"),
        (_body(OBJECT, required=False), {}, "application/json", b""),
        (_body({"type": "array", "items": {"type": "integer"}}), {"body": [1, 2]}, "application/json", b"[1,2]"),
        (_body({"type": "string"}), {"body": "a"}, "application/json", b'"a"'),
        (_body({"type": "string"}, "text/plain"), {"body": "a"}, "text/plain", b"a"),
        (_body({"type": "object"}), {"body": {"k": None}}, "application/json", b'{"k":null}'),
        (_body(OBJECT, "application/merge-patch+json"), {"b": 1}, "application/merge-patch+json", b'{"b":1}'),
        (None, {}, None, b""),
    ],
    ids=["form", "optional", "array", "string", "text", "free-form", "json-variant", "none"],
)
async def test_bodies(body, arguments, content_type, content):
    request = await _sent(_operation(**({"requestBody": body} if body else {})), arguments)
    assert request.content == content
    if content_type is None:
        assert "content-type" not in request.headers
    else:
        assert content_type in request.headers["content-type"]


async def test_multipart_body():
    request = await _sent(_operation(requestBody=_body(OBJECT, "multipart/form-data")), {"a": "x", "b": 2})
    assert b'name="a"\r\n\r\nx\r\n' in request.content
    assert b'name="b"\r\n\r\n2\r\n' in request.content


@pytest.mark.parametrize(
    ("schema", "message"),
    [({"$ref": "https://x.test/s.json"}, "only references within"), ({"$ref": f"{REF}Nope"}, "points to nothing")],
)
def test_unusable_reference(schema, message):
    with pytest.raises(ValueError, match=message):
        _operation(requestBody=_body(schema))


def test_heavily_cross_referenced_schemas_stay_finite():
    names = [f"S{i}" for i in range(12)]
    schemas = {n: {"type": "object", "properties": {m: {"$ref": f"{REF}{m}"} for m in names}} for n in names}
    spec = _Spec({"components": {"schemas": schemas}})
    assert len(str(spec.tool_schema({"$ref": f"{REF}S0"}))) < 1_000_000
