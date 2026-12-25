"""Behavior measured on a real gateway (docs/aws-observed-behavior.md), over raw HTTP."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Callable
from typing import Any

import httpx
import mcp.types as mt
import pytest
from fastmcp import FastMCP
from mcp.shared.exceptions import McpError, UrlElicitationRequiredError
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from conftest import failing_calls, serve_asgi
from localcore_gateway.testing import call_tool, serve_gateway
from localcore_gateway.validation import argument_error
from test_mcp_fidelity import OUTPUT_SCHEMA, _tool, _upstream

PREFIX = "ValidationException - Parameter validation failed: Invalid request parameters:"
SERVER_ERROR = (
    r"OpenAPIClientException - Error executing HTTP request for [0-9a-f-]{36}: "
    r"Server error: API request failed with status: "
)
LEVELS = pytest.mark.parametrize("level", ["DEBUG", "NONE"])


def _post(url: str, method: str, **message: Any) -> httpx.Response:
    return httpx.post(url, json={"jsonrpc": "2.0", "id": 7, "method": method, **message}, timeout=20)


def _call(url: str, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    r = _post(url, "tools/call", params={"name": tool, "arguments": arguments or {}})
    assert r.status_code == 200
    return r.json()["result"]


def _text(result: dict[str, Any]) -> str:
    [block] = result["content"]
    return block["text"]


def _serve(*targets: dict[str, Any], level: str = "DEBUG"):
    return serve_gateway({"server": {"stateless": True, "exception_level": level}, "targets": list(targets)})


def _mock(response: Any = "ok", **tool: Any) -> dict[str, Any]:
    return {"type": "mock", "name": "m", "tools": [{"name": "t", "response": response, **tool}]}


# --- argument validation ---

_OBJ = {"type": "object"}


@pytest.mark.parametrize(
    ("schema", "arguments", "lines"),
    [
        ({"s": {"type": "string"}}, {"s": 1}, ["Field '/s' has invalid type: integer found, string expected"]),
        ({"n": {"type": "integer"}}, {"n": 1.5}, ["Field '/n' has invalid type: number found, integer expected"]),
        ({"n": {"type": "integer"}}, {"n": True}, ["Field '/n' has invalid type: boolean found, integer expected"]),
        ({"n": {"type": "integer"}}, {"n": None}, ["Field '/n' has invalid type: null found, integer expected"]),
        ({"n": {"type": "integer"}}, {"n": 1.0}, []),
        ({"s": {"type": "string"}}, {"s": {}}, ["Field '/s' has invalid type: object found, string expected"]),
        (
            {"o": {"type": "object", "properties": {"k": {"type": "string"}}}},
            {"o": {"k": [1]}},
            ["Field '/o/k' has invalid type: array found, string expected"],
        ),
        (
            {"c": {"enum": ["a"]}},
            {"c": "b"},
            ["Field '/c' enum validation failed: does not have a value in the enumeration [\"a\"]"],
        ),
        ({"n": {"minimum": 5}}, {"n": 1}, ["Field '/n' minimum validation failed: must have a minimum value of 5"]),
        ({}, {"extra": 1}, []),
    ],
)
def test_argument_errors(schema, arguments, lines):
    text = argument_error("t", arguments, {**_OBJ, "properties": schema})
    assert text == ("\n".join([PREFIX, *(f"- {line}" for line in lines)]) if lines else None)


_ONE = "oneOf validation failed: must be valid to one and only one schema, but"
_STRING_OR_INTEGER = [{"type": "string"}, {"type": "integer"}]


# Each line without its beginning, "- Field '/f".
@pytest.mark.parametrize(
    ("schema", "value", "lines"),
    [
        ({"type": ["string", "null"]}, 1, "' has invalid type: integer found, [string, null] expected"),
        ({"minLength": 2}, "a", "' minLength validation failed: must be at least 2 characters long"),
        ({"maxLength": 3}, "abcd", "' maxLength validation failed: must be at most 3 characters long"),
        ({"pattern": "^a+$"}, "b", "' pattern validation failed: does not match the regex pattern ^a+$"),
        ({"maximum": 5}, 6, "' maximum validation failed: must have a maximum value of 5"),
        ({"exclusiveMinimum": 5}, 5, "' exclusiveMinimum validation failed: must have an exclusive minimum value of 5"),
        ({"exclusiveMaximum": 5}, 5, "' exclusiveMaximum validation failed: must have an exclusive maximum value of 5"),
        ({"multipleOf": 2}, 3, "' multipleOf validation failed: must be multiple of 2"),
        ({"minItems": 1}, [], "' minItems validation failed: must have at least 1 items but found 0"),
        ({"maxItems": 2}, [1, 2, 3], "' maxItems validation failed: must have at most 2 items but found 3"),
        ({"uniqueItems": True}, [1, 1], "' uniqueItems validation failed: must have only unique items in the array"),
        ({"items": {"type": "integer"}}, [1, "a"], "/1' has invalid type: string found, integer expected"),
        ({"const": "c"}, "d", "' const validation failed: must be the constant value 'c'"),
        (
            {"enum": [1, "a", None]},
            2,
            '\' enum validation failed: does not have a value in the enumeration [1, "a", null]',
        ),
        ({"minProperties": 1}, {}, "' minProperties validation failed: must have at least 1 properties"),
        ({"maxProperties": 1}, {"a": 1, "b": 1}, "' maxProperties validation failed: must have at most 1 properties"),
        (
            {"anyOf": _STRING_OR_INTEGER},
            True,
            [
                "' has invalid type: boolean found, string expected",
                "' has invalid type: boolean found, integer expected",
            ],
        ),
        (
            {"oneOf": _STRING_OR_INTEGER},
            True,
            [
                f"' {_ONE} 0 are valid",
                "' has invalid type: boolean found, string expected",
                "' has invalid type: boolean found, integer expected",
            ],
        ),
        ({"oneOf": [{"type": "integer"}, {"minimum": 1}]}, 2, f"' {_ONE} 2 are valid with indexes '0, 1'"),
        ({"allOf": [{"type": "string"}, {}]}, 1, "' has invalid type: integer found, string expected"),
        (
            {"not": {"type": "string"}},
            "a",
            '\' not validation failed: must not be valid to the schema {"type":"string"}',
        ),
        ({"$ref": "#/$defs/S"}, 1, "' has invalid type: integer found, string expected"),
        (
            {"patternProperties": {"^x": {"$ref": "#/$defs/S"}}},
            {"xa": 1},
            "/xa' has invalid type: integer found, string expected",
        ),
        (
            {"additionalProperties": {"type": "string"}},
            {"xa": 1},
            "/xa' has invalid type: integer found, string expected",
        ),
        ({"type": "string", "format": "email"}, "nope", []),
        # Not measured: the validator's own words.
        (
            {"contains": {"type": "string"}},
            [1],
            "' contains validation failed: [1] does not contain items matching the given schema",
        ),
    ],
    ids=lambda v: next(iter(v)) if isinstance(v, dict) and v else "",
)
def test_wording(schema, value, lines):
    lines = [lines] if isinstance(lines, str) else lines
    root = {**_OBJ, "properties": {"f": schema}, "$defs": {"S": {"type": "string"}}}
    text = argument_error("t", {"f": value}, root)
    assert text == ("\n".join([PREFIX, *(f"- Field '/f{line}" for line in lines)]) if lines else None)


def test_every_argument_error_gets_a_line():
    nested = {**_OBJ, "required": ["it's"]}
    schema = {
        **_OBJ,
        "properties": {"s": {}, "o": nested},
        "patternProperties": {"^x-": {}},
        "required": ["s", "t"],
        "additionalProperties": False,
    }
    text = argument_error("t", {"o": {}, "x-ok": 1, "extra": 1}, schema)
    assert text.startswith(PREFIX)
    assert sorted(text.splitlines()[1:]) == [
        "- Missing required field(s): '/o/it's'",
        "- Missing required field(s): 's'",
        "- Missing required field(s): 't'",
        "- additionalProperties validation failed: property 'extra' is not defined in the schema "
        "and the schema does not allow additional properties",
    ]


@pytest.mark.parametrize(
    "prop",
    [{"type": "strng"}, {"$ref": "#/nope"}, {"$ref": "http://127.0.0.1:9/s.json"}, {"pattern": r"\p{L}"}],
    ids=["type", "ref", "remote-ref", "ecma-regex"],
)
def test_unusable_schema_blocks_no_call(prop, caplog):
    assert argument_error("t", {"a": "x"}, {**_OBJ, "properties": {"a": prop}}) is None
    assert "t: arguments not validated" in caplog.text


@LEVELS
def test_invalid_arguments_never_reach_the_target(level):
    schema = {**_OBJ, "required": ["s"]}
    called = []

    def call() -> mt.CallToolResult:
        called.append(1)
        return mt.CallToolResult(content=[])

    tool = _tool()
    tool.inputSchema = schema
    with (
        _upstream([tool], call) as url,
        _serve({"type": "mcp", "name": "up", "url": url}, _mock(inputSchema=schema), level=level) as gw,
    ):
        for name in ("up___t", "m___t"):
            assert _call(gw.url, name) == {
                "content": [{"type": "text", "text": f"{PREFIX}\n- Missing required field(s): 's'"}],
                "isError": True,
            }
    assert called == []


def test_a_deployed_gateway_validates_for_itself():
    tool = _tool()
    tool.inputSchema = {**_OBJ, "required": ["s"]}
    # An empty error result stands for whatever the deployed gateway answers.
    with (
        _upstream([tool], lambda: mt.CallToolResult(content=[])) as url,
        _serve({"type": "aws-gateway", "name": "prod", "url": url}) as gw,
    ):
        assert PREFIX not in json.dumps(_call(gw.url, "t"))


# --- malformed requests ---


@pytest.mark.parametrize(
    "message",
    [
        {},
        {"params": []},
        {"params": {"arguments": {}}},
        {"params": {"name": "m___t", "arguments": None}},
        {"params": {"name": "m___t", "arguments": []}},
    ],
    ids=["no-params", "params-list", "no-name", "null-arguments", "list-arguments"],
)
@pytest.mark.parametrize("stateless", [True, False])
def test_malformed_call(message, stateless):
    with serve_gateway({"server": {"stateless": stateless}, "targets": [_mock()]}) as gw:
        r = _post(gw.url, "tools/call", **message)
    assert r.status_code == 400
    assert r.json() == {
        "jsonrpc": "2.0",
        "id": 7,
        "error": {"code": -32600, "message": "Invalid request - Malformed JSON-RPC request"},
    }


def test_missing_arguments_are_an_empty_object():
    with _serve(_mock()) as gw:
        r = _post(gw.url, "tools/call", params={"name": "m___t"})
    assert r.json()["result"] == {"content": [{"type": "text", "text": '"ok"'}], "isError": False}


@LEVELS
@pytest.mark.parametrize(
    ("method", "key"), [("tools/call", "name"), ("prompts/get", "name"), ("resources/read", "uri")]
)
def test_unknown_names(level, method, key):
    with _serve(_mock(), level=level) as gw:
        r = _post(gw.url, method, params={key: "x://nope"})
    assert r.status_code == 200
    assert r.json()["error"] == {"code": -32602, "message": "Unknown tool: x://nope"}


# --- Lambda results ---


def test_lambda_results(tmp_path):
    (tmp_path / "h.py").write_text("def handler(event, context):\n    return eval(event['py'])\n")
    target = {
        "type": "lambda",
        "name": "fn",
        "lambda": {"handler": "h.handler", "code_root": str(tmp_path)},
        "tools": [{"name": "t", "outputSchema": OUTPUT_SCHEMA}],
    }
    image = {"type": "image", "data": "aW1n", "mimeType": "image/png"}
    full = {"content": [image], "structuredContent": {"n": "x"}, "_meta": {"k": 1}, "isError": True}
    with _serve(target, level="NONE") as gw:

        def returned(value: Any) -> dict[str, Any]:
            return _call(gw.url, "fn___t", {"py": repr(value)})

        for value, text in [
            ("plain", '"plain"'),
            ("", '""'),
            (None, "null"),
            (5, "5"),
            (1.0, "1.0"),
            (True, "true"),
            ([1, "a"], '[1,"a"]'),
            ({}, "{}"),
            ({"k": "\u3042", "n": [1, 2]}, '{"k":"\u3042","n":[1,2]}'),
            ({"content": "text"}, '{"content":"text"}'),
            ({"isError": True}, '{"isError":true}'),
            ({"errorMessage": "x"}, '{"errorMessage":"x"}'),
            ({"statusCode": 500}, '{"statusCode":500}'),
        ]:
            assert returned(value) == {"content": [{"type": "text", "text": text}], "isError": False}

        assert returned(full) == full
        assert returned({"content": []}) == {"content": [], "isError": False}
        # AWS sends invalid blocks on; the SDK cannot. A visible failure instead.
        assert returned({"content": [{"type": "text"}]})["isError"]
        invocations = httpx.get(f"{gw.base_url}/-/invocations").json()["invocations"]
        assert "invalid MCP result" in invocations[-1]["payload"]
        [tool] = _post(gw.url, "tools/list").json()["result"]["tools"]
        assert "outputSchema" not in tool
        # The public test helper still returns what the handler returned.
        assert call_tool(gw.url, "fn___t", {"py": "{'sum': 42}"}) == {"sum": 42}
        assert call_tool(gw.url, "fn___t", {"py": "'plain'"}) == "plain"


def test_lambda_error_and_timeout(tmp_path):
    (tmp_path / "h.py").write_text(
        "import time\ndef handler(event, context):\n    time.sleep(event['s'])\n    raise ValueError('\u3042')\n"
    )
    fn = {"handler": "h.handler", "code_root": str(tmp_path), "timeout_sec": 0.5}
    with _serve({"type": "lambda", "name": "fn", "lambda": fn, "tools": [{"name": "t"}]}) as gw:
        error, timeout = _call(gw.url, "fn___t", {"s": 0}), _call(gw.url, "fn___t", {"s": 5})
    for result in (error, timeout):
        assert result["_meta"] == {"debug": result["content"][0]}
    assert '"errorMessage":"\u3042"' in _text(error)
    assert _text(timeout).startswith('{"errorType":"Sandbox.Timedout","errorMessage":"RequestId: ')
    assert _text(timeout).endswith(' Error: Task timed out after 0.50 seconds"}')


# --- OpenAPI results ---


def test_openapi_results():
    responses = {
        "/json": JSONResponse({"a": [1, "\u3042"]}),
        "/list": JSONResponse([1.0, None]),
        "/text": Response("hello"),
        "/empty": Response(status_code=204),
        "/missing": Response('{"why": "nf"}', status_code=404, media_type="application/json"),
        "/moved": Response("gone", status_code=302, headers={"location": "/json"}),
        "/down": Response(status_code=503),
        "/broken": Response("why", status_code=500),
        "/json-as-text": Response('{"a": 1}'),
        "/bad-json": Response("{", media_type="application/json"),
        "/string": JSONResponse("s"),
        "/null": JSONResponse(None),
        "/mcp-result": JSONResponse({"content": [{"type": "text", "text": "hi"}], "isError": True}),
    }

    async def answer(request) -> Response:
        return responses[request.url.path]

    spec = {
        "openapi": "3.0.0",
        "info": {"title": "t", "version": "1"},
        "paths": {p: {"get": {"operationId": p[1:], "responses": {"200": {"description": "ok"}}}} for p in responses},
    }
    with serve_asgi(Starlette(routes=[Route(p, answer) for p in responses])) as base:
        target = {"type": "openapi", "name": "api", "spec": spec, "base_url": base}
        with _serve(target) as gw:
            for name, text in [
                ("json", '{"a":[1,"\u3042"]}'),
                ("list", "[1.0,null]"),
                ("text", '{"content":"hello"}'),
                ("empty", '{"content":""}'),
                ("json-as-text", '{"a":1}'),
                ("bad-json", '{"content":"{"}'),
                ("string", '"s"'),
                ("null", "null"),
            ]:
                result = _call(gw.url, f"api___{name}")
                assert result == {"content": [{"type": "text", "text": text}], "isError": False}
            assert _call(gw.url, "api___mcp-result") == {"content": [{"type": "text", "text": "hi"}], "isError": True}
            moved, broken = _call(gw.url, "api___moved"), _call(gw.url, "api___broken")
            missing, down = _call(gw.url, "api___missing"), _call(gw.url, "api___down")
        with _serve(target, level="NONE") as gw:
            assert _text(_call(gw.url, "api___missing")) == "An internal error occurred. Please retry later."
    block = {"type": "text", "text": 'Client error: API request failed with status: 404 - {"why": "nf"}'}
    assert missing == {"content": [block], "_meta": {"debug": block}, "isError": True}
    assert _text(moved) == "Client error: API request failed with status: 302"
    assert re.fullmatch(f"{SERVER_ERROR}500 - why", _text(broken))
    assert re.fullmatch(f"{SERVER_ERROR}503", _text(down))
    assert down == {"content": down["content"], "isError": True}


# --- MCP-server targets ---


@LEVELS
@pytest.mark.parametrize(("kind", "prefix"), [("mcp", "McpException - MCP invocation failed: "), ("aws-gateway", "")])
def test_upstream_jsonrpc_error(level, kind, prefix):
    def fail() -> mt.CallToolResult:
        # The one McpError the SDK's server passes on as a JSON-RPC error.
        error = UrlElicitationRequiredError([])
        error.error = mt.ErrorData(code=-32000 - 50, message="no such city")
        raise error

    with _upstream([_tool()], fail) as url, _serve({"type": kind, "name": "up", "url": url}, level=level) as gw:
        result = _call(gw.url, "up___t" if kind == "mcp" else "t")
    assert result == {"content": [{"type": "text", "text": f"{prefix}no such city"}], "isError": True}


def _raw_upstream(answer: Callable[[Any], Response]):
    """An upstream that answers tools/call with ``answer(<JSON-RPC ID>)``, whatever that is."""
    srv = FastMCP("up")
    srv.tool(lambda: "ok", name="t")
    inner = srv.http_app(path="/mcp")

    async def app(scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            await inner(scope, receive, send)
            return
        message = await receive()
        call = json.loads(message["body"])
        if call["method"] == "tools/call":
            await answer(call["id"])(scope, receive, send)
            return
        pending = [message]

        async def replay():
            return pending.pop() if pending else await receive()

        await inner(scope, replay, send)

    return serve_asgi(app)


def _event(status: int, data: str) -> str:
    return f"AggregateResponseEvent[responseInfo=ResponseInfo{{statusCode={status}, version=HTTP_1_1}}, data={data}\n]"


@pytest.mark.parametrize(
    ("answer", "text"),
    [
        (Response("why", 400), "Bad Request. Status code:400, response-event:" + _event(400, "why")),
        (Response("why", 404), "Server Not Found. Status code:404, response-event:" + _event(404, "why")),
        (Response("why", 429), "Failed to send message: " + _event(429, "why")),
        (Response("why", 500), "Failed to send message: " + _event(500, "why")),
        (Response("<p>", media_type="text/html"), "Unknown media type returned: text/html"),
        # AWS sent no answer to these within 90 seconds.
        (Response("{", media_type="application/json"), "the answer is not a JSON-RPC message"),
        (
            Response(": nothing\n\n", media_type="text/event-stream"),
            "the event stream ended without an answer",
        ),
    ],
    ids=["400", "404", "429", "500", "html", "bad-json", "empty-stream"],
)
def test_unusable_upstream_answers(answer, text):
    with (
        _raw_upstream(lambda _id: answer) as base,
        _serve({"type": "mcp", "name": "up", "url": f"{base}/mcp", "timeout_sec": 10}) as gw,
    ):
        result = _call(gw.url, "up___t")
    text = f"McpException - MCP invocation failed: {text}"
    assert result == {"content": [{"type": "text", "text": text}], "isError": True}


def test_invalid_upstream_content_block():
    def answer(call_id: Any) -> Response:
        return JSONResponse({"jsonrpc": "2.0", "id": call_id, "result": {"content": [{"type": "nope"}]}})

    with (
        _raw_upstream(answer) as base,
        _serve({"type": "mcp", "name": "up", "url": f"{base}/mcp", "timeout_sec": 10}) as gw,
    ):
        text = _text(_call(gw.url, "up___t"))
    assert text.startswith("McpException - MCP invocation failed: Could not resolve subtype of McpSchema$Content")


@pytest.mark.parametrize("status", [400, 404])
def test_a_forgotten_upstream_session_is_replaced(status):
    """What a restarted upstream answers; the next call must work again."""
    srv = FastMCP("up")
    srv.tool(lambda: "ok", name="t")
    inner = srv.http_app(path="/mcp")
    state = {"refuse": False}

    async def app(scope, receive, send):
        if scope["type"] == "http" and state["refuse"] and any(k == b"mcp-session-id" for k, _ in scope["headers"]):
            await Response(status_code=status)(scope, receive, send)
            state["refuse"] = False
        else:
            await inner(scope, receive, send)

    with serve_asgi(app) as base, _serve({"type": "mcp", "name": "up", "url": f"{base}/mcp"}) as gw:
        assert not _call(gw.url, "up___t")["isError"]
        state["refuse"] = True
        assert f"Status code:{status}" in _text(_call(gw.url, "up___t"))
        assert not _call(gw.url, "up___t")["isError"]


def test_a_tool_without_a_description_is_listed_without_one():
    tool = _tool()
    tool.description = None
    with (
        _upstream([tool], lambda: mt.CallToolResult(content=[])) as url,
        _serve({"type": "mcp", "name": "up", "url": url}) as gw,
    ):
        [listed] = _post(gw.url, "tools/list").json()["result"]["tools"]
    assert "description" not in listed


@LEVELS
@pytest.mark.parametrize("status", [401, 403])
def test_upstream_refuses_the_credentials(level, status):
    srv = FastMCP("up")
    srv.tool(lambda: "ok", name="t")
    srv.prompt(lambda: "ok", name="p")
    srv.resource("x://r")(lambda: "ok")
    message = "failed: Authorization error when sending message"
    with contextlib.ExitStack() as stack:
        base = stack.enter_context(serve_asgi(failing_calls(srv.http_app(path="/mcp"), status)))
        gw = stack.enter_context(_serve({"type": "mcp", "name": "up", "url": f"{base}/mcp"}, level=level))
        result = _call(gw.url, "up___t")
        prompt = _post(gw.url, "prompts/get", params={"name": "up___p"}).json()["error"]
        resource = _post(gw.url, "resources/read", params={"uri": "x://r"}).json()["error"]
    text = f"McpException - MCP invocation {message}"
    assert result == {"content": [{"type": "text", "text": text}], "isError": True}
    assert prompt == {"code": -32603, "message": f"McpException - MCP getPrompt {message}"}
    assert resource == {"code": -32603, "message": f"McpException - MCP readResource {message}"}


def test_credentials_refused_while_connecting():
    srv = FastMCP("up")
    srv.tool(lambda: "ok", name="t")
    inner = srv.http_app(path="/mcp")
    state = {"refuse": False}

    async def app(scope, receive, send):
        if scope["type"] == "http" and state["refuse"]:
            await Response(status_code=401)(scope, receive, send)
        else:
            await inner(scope, receive, send)

    with serve_asgi(app) as base, _serve({"type": "mcp", "name": "up", "url": f"{base}/mcp"}) as gw:
        state["refuse"] = True
        text = _text(_call(gw.url, "up___t"))
    assert text == "McpException - MCP invocation failed: Authorization error when sending message"


def test_an_upstream_not_found_is_not_an_unknown_name():
    srv = FastMCP("up")

    @srv.resource("x://r")
    def r() -> str:
        raise McpError(mt.ErrorData(code=-32002, message="Resource not found"))

    with (
        serve_asgi(srv.http_app(path="/mcp")) as base,
        _serve({"type": "mcp", "name": "up", "url": f"{base}/mcp"}) as gw,
    ):
        error = _post(gw.url, "resources/read", params={"uri": "x://r"}).json()["error"]
    assert error == {"code": -32002, "message": "McpException - MCP readResource failed: Resource not found"}
