"""Interceptors (`interceptor_configurations`), over raw HTTP. The expected behavior was measured on AWS
unless a test says otherwise (docs/aws-observed-behavior.md)."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import textwrap
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.client.elicitation import ElicitResult
from pydantic import ValidationError

from conftest import serve_asgi
from localcore_gateway.__main__ import main
from localcore_gateway.config import GatewayConfig
from localcore_gateway.interceptors import InterceptorMiddleware
from localcore_gateway.preflight import preflight
from localcore_gateway.testing import call_tool, serve_gateway
from test_propagation import _rest_app, _spy, _target
from test_sigv4 import AUTH, _aws_env  # noqa: F401  # the fixture gives every test dummy AWS credentials

INVALID = "InterceptorException - Received invalid response from interceptor"
GENERIC = "An internal error occurred. Please retry later."
SSE = {"Accept": "application/json, text/event-stream"}
SECRET = "Bearer s3cret-token"  # noqa: S105

# Each test's function sees `mcp`, `request`, `response` and `method`, and returns the `mcp` part of the output.
_HANDLER = """
import json, time

def out(**mcp):
    return {{"interceptorOutputVersion": "1.0", "mcp": mcp}}

def respond(**response):
    return out(transformedGatewayResponse=response)

def forward(**request):
    return out(transformedGatewayRequest=request)

def handler(event, context):
    with open({seen!r}, "a") as f:
        f.write(json.dumps(event) + "\\n")
    mcp = event["mcp"]
    request, response = mcp["gatewayRequest"]["body"], mcp["gatewayResponse"]
    method = request.get("method") if isinstance(request, dict) else None
{body}
"""

PASS = "return out()"  # noqa: S105
ECHO = 'return respond(body=response["body"], statusCode=response["statusCode"]) if response else out()'


class Functions:
    """Interceptor functions in a temporary directory, and the events they got."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._seen = root / "seen.jsonl"

    def config(self, body: str, *points: str, headers: bool = False, name: str = "icpt", **extra: Any) -> dict:
        source = _HANDLER.format(seen=str(self._seen), body=textwrap.indent(textwrap.dedent(body), "    "))
        (self.root / f"{name}.py").write_text(source)
        lam = {"handler": f"{name}.handler", "code_root": str(self.root), **extra.pop("lam", {})}
        return {
            "interception_points": list(points or ("REQUEST", "RESPONSE")),
            "lambda": lam,
            "input_configuration": {"pass_request_headers": headers},
            **extra,
        }

    @property
    def seen(self) -> list[dict]:
        if not self._seen.exists():
            return []
        return [json.loads(line)["mcp"] for line in self._seen.read_text().splitlines()]


@pytest.fixture
def fn(tmp_path):
    return Functions(tmp_path)


TOOLS = {
    "type": "mock",
    "name": "m",
    "tools": [
        {
            "name": "ok",
            "response": {"fine": 1},
            "inputSchema": {"type": "object", "properties": {"n": {"type": "integer"}}},
        },
        {"name": "bad", "error": {"message": "nope"}},
    ],
}


def _serve(*interceptors: dict, targets: tuple[dict, ...] = (TOOLS,), **server: Any):
    server = {"stateless": True, **server}
    return serve_gateway({"server": server, "interceptor_configurations": list(interceptors), "targets": list(targets)})


def _post(url: str, method: str = "tools/call", *, headers: dict | None = None, **message: Any) -> httpx.Response:
    return httpx.post(url, json={"jsonrpc": "2.0", "id": 7, "method": method, **message}, headers=headers, timeout=20)


def _call(url: str, tool: str = "m___ok", arguments: dict | None = None, headers: dict | None = None) -> httpx.Response:
    return _post(url, params={"name": tool, "arguments": arguments or {}}, headers=headers)


def _session(url: str) -> dict[str, str]:
    """Headers for a new session of a client that accepts SSE."""
    r = _post(url, "initialize", params=INIT, headers=SSE)
    headers = {**SSE, "Mcp-Session-Id": r.headers["mcp-session-id"]}
    r = httpx.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)
    assert r.status_code == 202
    return headers


INIT = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}


def _events(r: httpx.Response) -> list[dict]:
    assert r.headers["content-type"].startswith("text/event-stream")
    return [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]


def _text(r: httpx.Response) -> str:
    return r.json()["result"]["content"][0]["text"]


def _history(gw: Any) -> list[dict]:
    return httpx.get(f"{gw.base_url}/-/invocations").json()["invocations"]


# --- when they run, and what they get ---


def test_runs_for_every_json_post(fn):
    with _serve(fn.config(ECHO), supported_versions=["2025-06-18"]) as gw:
        version = {"MCP-Protocol-Version": "2025-06-18"}
        assert _post(gw.url, "initialize", params=INIT).json()["result"]["protocolVersion"] == "2025-06-18"
        assert _post(gw.url, "ping", headers=version).json()["result"] == {}
        assert len(_post(gw.url, "tools/list", headers=version).json()["result"]["tools"]) == 2
        assert _text(_call(gw.url, headers=version)) == '{"fine":1}'
        assert _post(gw.url, "no/such", headers=version).json()["error"]
        assert _call(gw.url, "nope", headers=version).json()["error"]["code"] == -32602
        assert _call(gw.url, headers={"MCP-Protocol-Version": "1999-01-01"}).status_code == 400
        assert _post(gw.url, "tools/list", headers=version, jsonrpc="1.0").status_code == 400
        assert len(fn.seen) == 16  # both points, each time
        assert fn.seen[13]["gatewayResponse"]["statusCode"] == 400
        assert "Unsupported protocol version" in fn.seen[13]["gatewayResponse"]["body"]["error"]["message"]

        for refused in (b"{nope", b"[1]", b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]', b"5", b"null"):
            assert httpx.post(gw.url, content=refused, headers=version).status_code == 400
        httpx.delete(gw.url)
        httpx.get(f"{gw.base_url}/-/invocations")
        assert len(fn.seen) == 16


def test_runs_for_session_errors(fn):
    with _serve(fn.config(ECHO), stateless=False) as gw:
        assert _call(gw.url).status_code == 400
        assert _call(gw.url, headers={"Mcp-Session-Id": "gone"}).status_code == 404
    assert [e["gatewayResponse"]["statusCode"] for e in fn.seen[1::2]] == [400, 404]


def test_input(fn):
    raw = b'{"jsonrpc": "2.0",  "id": 7, "method": "ping"}'
    with _serve(fn.config(ECHO)) as gw:
        httpx.post(gw.url, content=raw, headers={"content-type": "application/json"})
    request, response = fn.seen
    common = {
        "rawGatewayRequest": {"body": raw.decode()},
        "gatewayRequest": {"path": "/mcp", "httpMethod": "POST", "body": json.loads(raw)},
    }
    assert request == {**common, "gatewayResponse": None}
    body = {"jsonrpc": "2.0", "id": 7, "result": {}}
    answer = {"headers": {}, "body": body, "statusCode": 200, "isStreamingResponse": False}
    assert response == {**common, "gatewayResponse": answer}


def test_request_headers_in_the_clients_spelling(fn):
    with _serve(fn.config(ECHO, headers=True)) as gw:
        _call(gw.url, headers={"X-TeNant": "a", "Authorization": SECRET})
    for event in fn.seen:
        headers = event["gatewayRequest"]["headers"]
        assert headers["X-TeNant"] == "a"
        assert headers["Authorization"] == SECRET


def test_response_input_has_session_id_and_allowlisted_headers(fn):
    with _spy(_rest_app()) as (base, _):
        target = _target("openapi", base, metadata_configuration={"allowed_response_headers": ["X-Rate-Left"]})
        with _serve(fn.config(ECHO, "RESPONSE"), targets=(target,)) as gw:
            r = _call(gw.url, "t___things")
            assert r.headers["x-rate-left"] == "7"
        assert fn.seen[-1]["gatewayResponse"]["headers"] == {"X-Rate-Left": "7"}
    with _serve(fn.config(ECHO, "RESPONSE"), stateless=False) as gw:
        r = _post(gw.url, "initialize", params=INIT)
        assert fn.seen[-1]["gatewayResponse"]["headers"] == {"Mcp-Session-Id": r.headers["mcp-session-id"]}


# --- REQUEST output ---


def test_request_passes_unchanged(fn):
    with _serve(fn.config("return out() if request['id'] == 7 else forward(headers={'X-A': 'b'})", "REQUEST")) as gw:
        assert _text(_call(gw.url)) == '{"fine":1}'
        assert _text(httpx.post(gw.url, json={**json.loads(_call(gw.url).request.content), "id": 8})) == '{"fine":1}'


def test_rewritten_request_goes_through_the_normal_checks(fn):
    body = """
    params = request["params"]
    if params["arguments"].get("n") == 1:
        params["arguments"]["n"] = "one"
    elif params["arguments"].get("n") == 2:
        params["name"] = "m___bad"
    elif params["arguments"].get("n") == 3:
        params["arguments"] = None
    else:
        request["method"], request["params"] = "tools/list", {}
    return forward(body=request)
    """
    with _serve(fn.config(body, "REQUEST")) as gw:
        assert "Field '/n' has invalid type" in _text(_call(gw.url, arguments={"n": 1}))
        assert "nope" in _text(_call(gw.url, arguments={"n": 2}))
        assert _call(gw.url, arguments={"n": 3}).status_code == 400
        assert len(_call(gw.url).json()["result"]["tools"]) == 2


@pytest.mark.parametrize("both", [False, True])
def test_short_circuit(fn, both):
    body = """
    if response is None:
        return respond(statusCode=403, body={"denied": True})
    return respond(body={"seen": response["body"], "status": response["statusCode"]})
    """
    with _serve(fn.config(body, *(["REQUEST", "RESPONSE"] if both else ["REQUEST"]))) as gw:
        r = _call(gw.url)
        assert r.status_code == 403  # a RESPONSE body without statusCode keeps it
        assert r.json() == ({"seen": {"denied": True}, "status": 403} if both else {"denied": True})
        assert not [h for h in _history(gw) if h["tool"] == "m___ok"]


def test_short_circuit_needs_a_status_code(fn):
    with _serve(fn.config("return respond(body={})", "REQUEST")) as gw:
        r = _call(gw.url)
    assert r.status_code == 500
    assert _text(r) == f"{INVALID}: transformedGatewayResponse statusCode is null"


# --- request headers for targets ---

_HEADERS = f"return forward(headers={{'Authorization': '{SECRET}', 'x-tenant-id': 'icpt', 'x-other': 'no'}})"


@pytest.mark.parametrize("kind", ["openapi", "smithy", "mcp"])
@pytest.mark.parametrize(
    "auth", [{"type": "none"}, {"type": "bearer", "value": "cfg"}, {"type": "apikey", "value": "k"}, AUTH]
)
def test_interceptor_headers_reach_http_targets(fn, kind, auth):
    from test_propagation import _mcp_app

    with _spy(_mcp_app() if kind == "mcp" else _rest_app()) as (base, seen):
        allow = {"allowed_request_headers": ["X-Tenant-Id"]}
        target = _target(kind, base, auth=auth, metadata_configuration=allow)
        tool = {"openapi": "t___things", "smithy": "t___GetCurrentWeather", "mcp": "t___whoami"}[kind]
        with _serve(fn.config(_HEADERS, "REQUEST"), targets=(target,)) as gw:
            seen.clear()
            _call(gw.url, tool, {"location": "x"} if kind == "smithy" else {}, headers={"X-Tenant-Id": "client"})
        [got] = [r["headers"] for r in seen if kind != "mcp" or r["rpc"] == "tools/call"]
    assert got["authorization"] == SECRET  # not replaced by the target's own auth
    assert got["x-tenant-id"] == "icpt"
    assert "x-other" not in got
    assert "x-amz-date" not in got
    assert got.get("x-api-key") == ("k" if auth["type"] == "apikey" else None)


def test_interceptor_headers_reach_lambda_targets(fn):
    (fn.root / "tool.py").write_text("def handler(event, context):\n    return context.client_context.custom\n")
    target = {
        "type": "lambda",
        "name": "t",
        "lambda": {"handler": "tool.handler", "code_root": str(fn.root)},
        "tools": [{"name": "ctx"}],
        "metadata_configuration": {"allowed_request_headers": ["X-Tenant-Id"]},
    }
    with _serve(fn.config(_HEADERS, "REQUEST"), targets=(target,)) as gw:
        got = json.loads(_text(_call(gw.url, "t___ctx")))["bedrockAgentCorePropagatedHeaders"]
    assert got == {"x-tenant-id": "icpt", "Authorization": SECRET}


def test_the_clients_own_authorization_is_not_forwarded(fn):
    with _spy(_rest_app()) as (base, seen), _serve(fn.config(PASS), targets=(_target("openapi", base),)) as gw:
        _call(gw.url, "t___things", headers={"Authorization": SECRET})
    assert "authorization" not in seen[-1]["headers"]


async def test_concurrent_requests_keep_their_own_headers(fn):
    body = """
    if method != "tools/call":
        return out()
    who = request["params"]["arguments"]["q"]
    return forward(headers={"Authorization": f"Bearer {who}", "X-Tenant-Id": who})
    """
    with _spy(_rest_app()) as (base, seen):
        target = _target("openapi", base, metadata_configuration={"allowed_request_headers": ["x-tenant-id"]})
        with _serve(fn.config(body, "REQUEST"), targets=(target,), stateless=False) as gw:
            async with Client(gw.url) as a, Client(gw.url) as b:
                seen.clear()
                calls = [(a, b)[i % 2].call_tool("t___things", {"q": f"u{i}"}) for i in range(20)]
                await asyncio.gather(*calls)
    assert len(seen) == 20
    for r in seen:
        who = dict(r["query"])["q"]
        assert (r["headers"]["authorization"], r["headers"]["x-tenant-id"]) == (f"Bearer {who}", who)


# --- RESPONSE output, JSON responses ---


def test_response_is_replaced(fn):
    with _serve(fn.config('return respond(statusCode=418, body={"tea": method})', "RESPONSE")) as gw:
        r = _call(gw.url)
        assert (r.status_code, r.json()) == (418, {"tea": "tools/call"})


@pytest.mark.parametrize("output", ["out()", "respond()", "respond(body=None)"])
def test_response_without_a_body_is_lost(fn, caplog, output):
    with _serve(fn.config(f"return {output}", "RESPONSE")) as gw:
        r = _call(gw.url)
        assert (r.status_code, r.json()) == (200, {})
        assert "original response is lost" in caplog.text
        assert _call(gw.url, headers={"MCP-Protocol-Version": "nope"}).status_code == 400  # the original status


def test_only_allowlisted_response_headers_reach_the_client(fn, caplog):
    body = 'return respond(headers={"X-Rate-Left": "0", "X-Other": "leak"}, body={})'
    with _spy(_rest_app()) as (base, _):
        target = _target("openapi", base, metadata_configuration={"allowed_response_headers": ["x-rate-left"]})
        with _serve(fn.config(body, "RESPONSE"), targets=(target,)) as gw:
            r = _call(gw.url, "t___things")
    assert r.headers["x-rate-left"] == "0"
    assert "x-other" not in r.headers
    assert "X-Other" in caplog.text
    assert "leak" not in caplog.text


def test_notification(fn):
    with _serve(fn.config(ECHO), stateless=False) as gw:
        headers = _session(gw.url)
        r = httpx.post(gw.url, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)
    assert (r.status_code, r.json()) == (202, {})


# --- SSE responses ---


def test_streamed_tool_call_has_no_body(fn, caplog):
    body = """
    if method != "tools/call":
        return respond(body=response["body"])
    return respond(statusCode=403, body={"replaced": True})
    """
    with _serve(fn.config(body, "RESPONSE"), stateless=False) as gw:
        headers = _session(gw.url)
        r = _call(gw.url, headers=headers)
    assert r.status_code == 403
    [event] = _events(r)
    assert event["result"]["content"][0]["text"] == '{"fine":1}'
    session = {"Mcp-Session-Id": headers["Mcp-Session-Id"]}
    assert fn.seen[-1]["gatewayResponse"] == {"isStreamingResponse": True, "headers": session, "statusCode": 200}
    assert "returned a body for the first event of a streamed tools/call: ignored" in caplog.text


def test_reading_the_body_of_a_stream_fails_closed(fn):
    with _serve(fn.config('return respond(body=response["body"])', "RESPONSE"), stateless=False) as gw:
        r = _call(gw.url, headers=_session(gw.url))
    assert r.status_code == 500
    assert json.loads(_text(r))["errorType"] == "KeyError"
    assert "fine" not in r.text


def test_json_answers_of_a_streaming_gateway(fn):
    body = 'return respond(body={"saw": response["body"]}) if response["body"] else out()'
    with _serve(fn.config(body, "RESPONSE"), stateless=False) as gw:
        headers = _session(gw.url)
        for r in (
            _call(gw.url, "m___bad", headers=headers),
            _call(gw.url, "nope", headers=headers),
            _post(gw.url, "tools/list", headers=headers),
        ):
            assert r.headers["content-type"] == "application/json"
            assert r.json()["saw"]["id"] == 7
            assert fn.seen[-1]["gatewayResponse"]["isStreamingResponse"] is False


def _upstream() -> FastMCP:
    srv = FastMCP("up")

    @srv.tool
    async def ask(ctx: Context, delay: float = 0) -> str:
        await ctx.report_progress(1, 2)
        await asyncio.sleep(delay)
        answer = await ctx.elicit("Really?", response_type=str)
        return f"got {answer.data}"

    _ = ask
    return srv


async def _ask(url: str) -> tuple[Any, list, float]:
    """Call the tool; its result, the progress seen, and the seconds from progress to elicitation."""
    progress: list = []
    asked = 0.0

    async def on_progress(value, _total, _message):
        progress.append((value, time.monotonic()))

    async def elicit(_message, response_type, _params, _ctx):
        nonlocal asked
        asked = time.monotonic()
        return ElicitResult(action="accept", content=response_type(value="yes"))

    async with Client(url, elicitation_handler=elicit) as c:
        res = await c.call_tool("up___ask", {"delay": 1}, progress_handler=on_progress, raise_on_error=False)
    return res, [p[0] for p in progress], asked - progress[0][1]


@pytest.mark.parametrize("point", ["REQUEST", "RESPONSE"])
async def test_elicitation_still_streams(fn, point):
    body = 'return out() if response is None or "body" not in response else respond(body=response["body"])'
    with serve_asgi(_upstream().http_app(path="/mcp")) as up:
        target = {"type": "mcp", "name": "up", "url": f"{up}/mcp"}
        with _serve(fn.config(body, point), targets=(target,), stateless=False) as gw:
            res, progress, gap = await _ask(gw.url)
    assert res.content[0].text == "got yes"
    assert progress == [1]
    assert gap > 0.8  # the progress arrived at once, not with the elicitation
    if point == "RESPONSE":
        # One run for the first event, here the progress, and one for the answer. None for the elicitation.
        first, answer = [e["gatewayResponse"] for e in fn.seen if e["gatewayResponse"]["isStreamingResponse"]]
        assert sorted(first) == ["headers", "isStreamingResponse", "statusCode"]
        assert sorted(answer) == ["body", "headers", "isStreamingResponse", "statusCode"]
        assert answer["body"]["result"]["content"][0]["text"] == "got yes"


def _logging_upstream() -> FastMCP:
    srv = FastMCP("up")

    @srv.tool
    async def talk(ctx: Context) -> str:
        await ctx.info("hello")
        return "secret"

    _ = talk
    return srv


@pytest.mark.parametrize(("returned", "answer"), [('{"replaced": True}', {"replaced": True}), ("None", {})])
def test_answer_after_other_events_is_replaced(fn, returned, answer):
    body = f"""
    if not response["isStreamingResponse"]:
        return respond(body=response["body"])
    if "body" not in response:
        return respond(statusCode=203, headers={{"X-Trace": "first"}}, body={{"ignored": 1}})
    return respond(body={returned})
    """
    with serve_asgi(_logging_upstream().http_app(path="/mcp")) as up:
        allowed = {"allowed_response_headers": ["X-Trace"]}
        target = {"type": "mcp", "name": "up", "url": f"{up}/mcp", "metadata_configuration": allowed}
        with _serve(fn.config(body, "RESPONSE"), targets=(target,), stateless=False) as gw:
            r = _call(gw.url, "up___talk", headers=_session(gw.url))
    assert (r.status_code, r.headers["x-trace"]) == (203, "first")
    log_message, last = _events(r)
    assert log_message["method"] == "notifications/message"
    assert last == answer
    seen = fn.seen[-1]["gatewayResponse"]
    assert (seen["statusCode"], seen["headers"]["X-Trace"]) == (203, "first")
    assert seen["body"]["result"]["content"][0]["text"] == "secret"


def test_failure_before_a_stream_starts(fn):
    body = """
    if response["isStreamingResponse"]:
        raise RuntimeError("boom")
    return respond(body=response["body"])
    """
    with serve_asgi(_logging_upstream().http_app(path="/mcp")) as up:
        target = {"type": "mcp", "name": "up", "url": f"{up}/mcp"}
        with _serve(fn.config(body, "RESPONSE"), targets=(target,), stateless=False) as gw:
            r = _call(gw.url, "up___talk", headers=_session(gw.url))
    assert (r.status_code, r.headers["content-type"]) == (500, "application/json")
    assert "boom" in _text(r)


async def test_documented_streaming_mode(fn):
    body = """
    body = response["body"]
    if response["isStreamingResponse"] and "result" in body:
        body["result"]["content"][0]["text"] = "redacted"
    return respond(body=body, statusCode=403)
    """.replace(", statusCode=403", "")
    with serve_asgi(_upstream().http_app(path="/mcp")) as up:
        target = {"type": "mcp", "name": "up", "url": f"{up}/mcp"}
        interceptor = fn.config(body, "RESPONSE", streaming_mode="documented")
        with _serve(interceptor, targets=(target, TOOLS), stateless=False) as gw:
            res, progress, _ = await _ask(gw.url)
            assert (res.content[0].text, progress) == ("redacted", [1])
            [event] = _events(_call(gw.url, headers=_session(gw.url)))
            assert event["result"]["content"][0]["text"] == "redacted"
    methods = [
        e["gatewayResponse"]["body"].get("method") for e in fn.seen if e["gatewayResponse"]["isStreamingResponse"]
    ]
    assert methods == ["elicitation/create", None, None]


async def test_failure_in_a_started_stream(fn):
    # Not measured. The status has gone out, so the failure is the answer to the request.
    body = """
    if response["isStreamingResponse"] and "body" not in response:
        return out()
    if response["isStreamingResponse"]:
        raise RuntimeError("boom")
    return respond(body=response["body"])
    """
    with serve_asgi(_upstream().http_app(path="/mcp")) as up:
        target = {"type": "mcp", "name": "up", "url": f"{up}/mcp"}
        with _serve(fn.config(body, "RESPONSE"), targets=(target,), stateless=False) as gw:
            async with Client(gw.url, elicitation_handler=lambda *_: None) as c:
                seen = []

                async def on_progress(*args):
                    seen.append(args)

                res = await c.call_tool("up___ask", {}, progress_handler=on_progress, raise_on_error=False)
    assert res.is_error
    assert "boom" in res.content[0].text
    assert seen


class _Passing:
    """In place of an Interceptor: passes everything."""

    pass_request_headers = sees_stream_bodies = False

    async def run(self, _point, _mcp, _secrets) -> dict:
        return {}


@pytest.mark.parametrize("events", [0, 1])
async def test_pings_and_empty_streams(events):
    # Not measured. A ping does not start the stream: that would settle the status code.
    data = b'event: message\r\ndata: {"jsonrpc":"2.0","id":7,"result":{}}\r\n\r\n'
    start = {
        "type": "http.response.start",
        "status": 200,
        "headers": [(b"content-type", b"text/event-stream")],
    }

    async def app(_scope, _receive, send):
        await send(start)
        for chunk in [b": ping 1\r\n\r\n", *[data] * events, *[b": ping 2\r\n\r\n"] * events]:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    sent = []

    async def receive():
        return {"type": "http.request", "body": b'{"id":7,"method":"tools/call"}'}

    async def send(message):
        sent.append(message)

    layer = InterceptorMiddleware(app, "/mcp", {"RESPONSE": _Passing()}, [], "DEBUG")
    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": []}
    await layer(scope, receive, send)
    assert sent[0] == start
    assert b"".join(m["body"] for m in sent[1:]) == (data + b": ping 2\r\n\r\n") * events
    assert not sent[-1].get("more_body")


# --- failures ---

FAILURES = {
    "raises": ("raise ValueError('boom')", {}, '"errorType":"ValueError"'),
    "times out": ("time.sleep(20)", {"timeout_sec": 0.5}, "Sandbox.Timedout"),
    "does not load": (PASS, {"handler": "missing.handler"}, "ModuleNotFoundError"),
    "null": ("return None", {}, INVALID),
    "string": ("return json.dumps(out())", {}, INVALID),
    "no version": ("return {'mcp': {}}", {}, INVALID),
    "wrong version": ("return {**out(), 'interceptorOutputVersion': '2.0'}", {}, INVALID),
    "no mcp": ("return {'interceptorOutputVersion': '1.0'}", {}, INVALID),  # not measured
}


@pytest.mark.parametrize("point", ["REQUEST", "RESPONSE"])
@pytest.mark.parametrize("why", FAILURES)
def test_failures_are_closed(fn, why, point):
    body, lam, expected = FAILURES[why]
    for level in ("DEBUG", "NONE"):
        with _serve(fn.config(body, point, lam=lam), exception_level=level) as gw:
            r = _call(gw.url)
            assert r.status_code == 500
            assert r.json()["id"] == 7
            result = r.json()["result"]
            assert result["isError"] is True
            [block] = result["content"]
            if level == "DEBUG":
                assert block["text"] == expected if expected == INVALID else expected in block["text"]
                assert result["_meta"] == {"debug": block}
            else:
                assert block == {"type": "text", "text": GENERIC}
                assert "_meta" not in result
            called = [h for h in _history(gw) if h["tool"] == "m___ok"]
            assert len(called) == (point == "RESPONSE")


@pytest.mark.parametrize(("level", "text"), [("DEBUG", "boom"), ("NONE", GENERIC)])
def test_failure_answers_by_method(fn, level, text):
    with _serve(fn.config("raise ValueError('boom')", "RESPONSE"), exception_level=level) as gw:
        r = _post(gw.url, "tools/list")
        assert (r.status_code, r.json()["error"]["code"]) == (500, -32603)
        assert text in r.json()["error"]["message"]
        r = httpx.post(gw.url, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        assert (r.status_code, r.json()["id"], r.json()["result"]["isError"]) == (500, 0, True)


# --- logs and history ---


def test_header_values_stay_out_of_logs_and_history(fn, caplog):
    body = """
    print("event", json.dumps(event))
    if method == "ping":
        raise ValueError(mcp["gatewayRequest"]["headers"]["Authorization"])
    if method == "tools/list":
        return json.dumps(forward(headers={"Authorization": "Bearer fetched"}))
    print("fetched Bearer fetched")
    return forward(headers={"Authorization": "Bearer fetched", "X-Tenant": "tenant-value"})
    """
    caplog.set_level(logging.DEBUG)
    with _serve(fn.config(body, "REQUEST", headers=True)) as gw:
        for method in ("ping", "tools/list"):
            _post(gw.url, method, headers={"Authorization": SECRET})
        _call(gw.url, headers={"Authorization": SECRET})
        records = _history(gw)
    assert [r["tool"] for r in records] == ["REQUEST interceptor"] * 3 + ["m___ok"]
    assert [r["is_error"] for r in records] == [True, True, False, False]
    assert '"X-Tenant": "***"' in records[2]["payload"]
    assert any(line.startswith("event") for line in records[0]["logs"])
    everything = json.dumps(records) + caplog.text
    for secret in ("s3cret", "Bearer fetched", "tenant-value"):
        assert secret not in everything


# --- lifecycle ---


def test_client_disconnect(fn):
    body = "time.sleep(1 if request.get('id') == 1 else 0)\n" + ECHO
    with _serve(fn.config(body), stateless=False) as gw:
        headers = _session(gw.url)
        parts = urlsplit(gw.url)
        payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        lines = "".join(f"{k}: {v}\r\n" for k, v in {**headers, "Content-Type": "application/json"}.items())
        head = f"POST /mcp HTTP/1.1\r\nHost: {parts.netloc}\r\n{lines}Content-Length: {len(payload)}\r\n\r\n".encode()
        for sent in (head + payload, head + payload[:10]):  # during the interceptor, and within the body
            with socket.create_connection((parts.hostname, parts.port)) as s:
                s.sendall(sent)
                time.sleep(0.3)
        r = _post(gw.url, "ping", headers=headers)
        assert (r.status_code, r.json()) == (200, {"jsonrpc": "2.0", "id": 7, "result": {}})


def test_hot_reload_and_shutdown(fn):
    pid_file = fn.root / "pid"
    body = f"import os\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\nreturn respond(statusCode=401, body={{}})"
    with _serve(fn.config(body, "REQUEST")) as gw:
        assert _call(gw.url).status_code == 401
        first = pid_file.read_text()
        time.sleep(0.01)
        # Another size too: Python reuses its .pyc for a same-size edit within the same second.
        fn.config(body.replace("401", "403") + "  # edited", "REQUEST")
        assert _call(gw.url).status_code == 403
        pid = pid_file.read_text()
        assert pid != first
    import os

    with pytest.raises(ProcessLookupError):
        os.kill(int(pid), 0)


def test_one_function_serves_both_points(fn):
    body = f"global runs\nruns = globals().get('runs', 0) + 1\nprint('run', runs)\n{ECHO}"
    with _serve(fn.config(body)) as gw:
        _call(gw.url)
        logs = [r["logs"] for r in _history(gw) if "interceptor" in r["tool"]]
    assert ["run 1" in logs[0], "run 2" in logs[1]] == [True, True]


def test_dev_watches_interceptor_code(monkeypatch, tmp_path):
    (tmp_path / "code").mkdir()
    config = tmp_path / "c.yaml"
    config.write_text(
        "interceptor_configurations:\n"
        "  - {interception_points: [REQUEST], lambda: {handler: h.handler, code_root: code}}\n"
    )
    seen = {}
    monkeypatch.setattr("uvicorn.run", lambda *_a, **kw: seen.update(kw))
    monkeypatch.setenv("LCGW_CONFIG", "")
    main(["dev", "-c", str(config)])
    assert str((tmp_path / "code").resolve()) in seen["reload_dirs"]


def test_testing_helpers_go_through_interceptors(fn):
    with _serve(fn.config(ECHO), stateless=False) as gw, pytest.raises(httpx.HTTPStatusError):
        # The echo reads the missing body of a stream: what a naive interceptor does to a streaming client.
        call_tool(gw.url, "m___ok")


def test_no_interceptor_adds_no_layer():
    from localcore_gateway.app import build_app

    app, _, _ = build_app(GatewayConfig.model_validate({"targets": [TOOLS]}))
    assert "InterceptorMiddleware" not in [m.cls.__name__ for m in app.user_middleware]


def test_example(monkeypatch):
    examples = Path(__file__).parent.parent / "examples"
    monkeypatch.setenv("DEMO_TOKEN", "demo-token")
    with serve_gateway(examples / "interceptors_config.yaml") as gw:
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
        body = {**call, "params": {"name": "crm___customer", "arguments": {}}}
        assert httpx.post(gw.url, json=body).status_code == 401
        r = httpx.post(gw.url, json=body, headers={"Authorization": "Bearer demo-token"})
        assert r.status_code == 200
        assert "taro@example.com" not in r.text
        assert "[email]" in r.text


# --- config and preflight ---

LAMBDA = {"handler": "h.handler"}


@pytest.mark.parametrize(
    ("interceptors", "message"),
    [
        ([{"interception_points": [], "lambda": LAMBDA}], "at least 1"),
        ([{"interception_points": ["REQUEST", "REQUEST"], "lambda": LAMBDA}], "more than one interceptor for REQUEST"),
        ([{"interception_points": ["REQUEST"], "lambda": LAMBDA}] * 2, "more than one interceptor for REQUEST"),
        ([{"interception_points": ["REQUEST"], "lambda": LAMBDA}] * 3, "at most 2"),
        ([{"interception_points": ["BOTH"], "lambda": LAMBDA}], "'REQUEST' or 'RESPONSE'"),
        ([{"interception_points": ["REQUEST"]}], "lambda"),
        ([{"interception_points": ["REQUEST"], "lambda": LAMBDA, "input_config": {}}], "Extra inputs"),
        ([{"interception_points": ["REQUEST"], "lambda": LAMBDA, "input_configuration": {}}], "pass_request_headers"),
        (
            [{"interception_points": ["RESPONSE"], "lambda": LAMBDA, "response_interception_mode": "STREAM"}],
            "HTTP and inference targets only",
        ),
        (
            [
                {
                    "interception_points": ["RESPONSE"],
                    "lambda": LAMBDA,
                    "input_configuration": {"pass_request_headers": False, "payload_filter": {}},
                }
            ],
            "HTTP and inference targets only",
        ),
    ],
)
def test_config_errors(interceptors, message):
    with pytest.raises(ValidationError, match=message):
        GatewayConfig.model_validate({"interceptor_configurations": interceptors})


def test_preflight():
    def findings(stateless: bool, **lam: Any) -> list[tuple[str, str]]:
        interceptor = {"interception_points": ["REQUEST", "RESPONSE"], "lambda": {**LAMBDA, **lam}}
        cfg = GatewayConfig.model_validate(
            {"server": {"stateless": stateless}, "interceptor_configurations": [interceptor]}
        )
        return [(f.severity, f.location) for f in preflight(cfg) if "interceptor" in f.location]

    assert findings(True) == []
    assert findings(False) == [("NOTICE", "interceptor_configurations[0]")]
    assert findings(True, timeout_sec=901) == [("WARN", "interceptor_configurations[0].lambda.timeout_sec")]
