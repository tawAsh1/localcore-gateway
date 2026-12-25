"""Accept headers on MCP POSTs, over real HTTP and in the shapes the AWS samples send."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from collections.abc import Iterator

import httpx
import pytest
from fastmcp import Context, FastMCP
from starlette.datastructures import Headers

from conftest import serve_asgi
from localcore_gateway.accept import AcceptCompatMiddleware, SSEParser, accepts_sse
from localcore_gateway.testing import GatewayHandle, serve_gateway

JSON = "application/json"
SSE = "text/event-stream"
BIG = "日本語\r\n\u2028" * 100_000

# None = no Accept header at all; "*/*" is what requests/httpx/curl send by default.
ACCEPTS = [JSON, SSE, f"{JSON}, {SSE}", "*/*", None]


def _mock_config(*, stateless: bool = False) -> dict:
    tools = [{"name": "good", "response": {"fine": 1}}, {"name": "big", "response": {"text": BIG}}]
    return {"server": {"stateless": stateless}, "targets": [{"type": "mock", "name": "m", "tools": tools}]}


class Raw:
    """A bare HTTP client that sends exactly the given Accept header."""

    def __init__(self, gw: GatewayHandle, accept: str | None) -> None:
        self.url = gw.url
        self.http = httpx.Client(timeout=10)
        del self.http.headers["accept"]
        if accept is not None:
            self.http.headers["accept"] = accept

    def post(self, method: str, params: dict | None = None, **extra) -> httpx.Response:
        return self.http.post(self.url, json=_rpc(method, params, **extra))

    def initialize(self, capabilities: dict | None = None) -> httpx.Response:
        r = self.post(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": capabilities or {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        )
        if session_id := r.headers.get("mcp-session-id"):
            self.http.headers["mcp-session-id"] = session_id
        self.http.headers["mcp-protocol-version"] = "2025-06-18"
        return r

    def call(self, tool: str, **extra) -> httpx.Response:
        return self.post("tools/call", {"name": tool, "arguments": {}, **extra})


def _rpc(method: str, params: dict | None = None, request_id: int | None = 1) -> dict:
    msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    return msg if request_id is None else {**msg, "id": request_id}


def _message(r: httpx.Response, *, sse: bool) -> dict:
    """The final JSON-RPC message, checking that the response has the expected form."""
    assert r.status_code == 200, r.text
    if not sse:
        assert r.headers["content-type"] == JSON
        assert int(r.headers["content-length"]) == len(r.content)
        return r.json()
    assert r.headers["content-type"].startswith(SSE)
    return json.loads(SSEParser().feed(r.content)[-1])


@contextlib.contextmanager
def _passthrough(upstream: FastMCP) -> Iterator[GatewayHandle]:
    with (
        serve_asgi(upstream.http_app(path="/mcp")) as ub,
        serve_gateway({"targets": [{"type": "mcp", "name": "up", "url": f"{ub}/mcp"}]}) as gw,
    ):
        yield gw


@pytest.mark.parametrize("accept", ACCEPTS)
@pytest.mark.parametrize("stateless", [False, True], ids=["sessions", "stateless"])
def test_aws_sample_flow(stateless, accept):
    sse = not stateless and accept is not None and SSE in accept
    with serve_gateway(_mock_config(stateless=stateless)) as gw:
        c = Raw(gw, accept)
        r = c.initialize()
        assert "serverInfo" in _message(r, sse=sse)["result"]
        assert ("mcp-session-id" in r.headers) is not stateless

        r = c.post("notifications/initialized", request_id=None)
        assert (r.status_code, r.content) == (202, b"")

        tools = _message(c.post("tools/list"), sse=sse)["result"]["tools"]
        assert {t["name"] for t in tools} == {"m___good", "m___big"}

        msg = _message(c.call("m___good"), sse=sse)
        assert msg["id"] == 1
        assert msg["result"] == {"content": [{"type": "text", "text": '{"fine":1}'}], "isError": False}

        assert json.loads(_message(c.call("m___big"), sse=sse)["result"]["content"][0]["text"]) == {"text": BIG}

        # A JSON-RPC error is a final response too.
        assert "error" in _message(c.post("no/such/method"), sse=sse)


def test_http_errors_and_other_methods_are_unchanged():
    with serve_gateway(_mock_config()) as gw:
        c = Raw(gw, JSON)
        assert c.post("tools/list").status_code == 400  # no session id
        assert c.http.post(gw.url, content=b"{", headers={"content-type": JSON}).status_code == 400

        c.initialize()
        assert c.http.get(gw.url).status_code == 406  # GET only ever serves SSE
        with c.http.stream("GET", gw.url, headers={"accept": SSE}) as r:
            assert r.status_code == 200
            assert r.headers["content-type"].startswith(SSE)

        assert c.http.post(f"{gw.base_url}/-/sync", json={}).json() == {"targets": {"m": "static"}}

        assert c.http.delete(gw.url).status_code == 200
        r = c.post("tools/list")
        assert r.status_code == 404
        assert r.headers["content-type"] == JSON


def test_sse_client_gets_events_as_they_happen():
    release = threading.Event()
    up = FastMCP("up")

    @up.tool
    async def work(ctx: Context) -> str:
        await ctx.report_progress(1, 2, "halfway")
        await asyncio.to_thread(release.wait, 10)
        return "done"

    _ = work
    with _passthrough(up) as gw:
        c = Raw(gw, SSE)
        c.initialize()
        params = {"name": "up___work", "arguments": {}, "_meta": {"progressToken": "p"}}
        with c.http.stream("POST", gw.url, json=_rpc("tools/call", params)) as r:
            parser, events = SSEParser(), []
            for chunk in r.iter_raw():
                events += [json.loads(e) for e in parser.feed(chunk)]
                if events and not release.is_set():
                    # Received while the tool is still blocked.
                    assert [e["method"] for e in events] == ["notifications/progress"]
                    release.set()
        assert events[-1]["result"]["structuredContent"] == {"result": "done"}


def test_buffered_client_gets_only_the_final_response():
    up = FastMCP("up")

    @up.tool
    async def work(ctx: Context) -> str:
        await ctx.report_progress(1, 2, "halfway")
        await ctx.log("a log line", level="warning")
        return "done"

    _ = work
    with _passthrough(up) as gw:
        c = Raw(gw, JSON)
        c.initialize()
        msg = _message(c.call("up___work", _meta={"progressToken": "p"}), sse=False)
        assert msg["result"]["structuredContent"] == {"result": "done"}


@pytest.mark.parametrize(
    ("tool", "method"), [("ask", "elicitation/create"), ("think", "sampling/createMessage")], ids=["elicit", "sample"]
)
def test_server_initiated_request_fails_fast_for_buffered_client(tool, method):
    up = FastMCP("up")

    @up.tool
    async def ask(ctx: Context) -> str:
        return str(await ctx.elicit("what name?", response_type=str))

    @up.tool
    async def think(ctx: Context) -> str:
        return str(await ctx.sample("say something"))

    @up.tool
    async def ask_or_default(ctx: Context) -> str:
        try:
            await ctx.elicit("what name?", response_type=str)
        except Exception:  # noqa: BLE001
            return "default"
        return "answered"

    _ = ask, think, ask_or_default
    with _passthrough(up) as gw:
        c = Raw(gw, JSON)
        c.initialize({"elicitation": {}, "sampling": {}})
        start = time.monotonic()
        result = _message(c.call(f"up___{tool}"), sse=False)["result"]
        assert time.monotonic() - start < 5
        assert result["isError"]
        assert f"{method} cannot reach the client" in result["content"][0]["text"]
        assert SSE in result["content"][0]["text"]

        # A tool may handle the refusal, and the session stays usable.
        result = _message(c.call("up___ask_or_default"), sse=False)["result"]
        assert result["structuredContent"] == {"result": "default"}


def test_session_deleted_mid_call_ends_the_buffered_request():
    started, release = threading.Event(), threading.Event()
    up = FastMCP("up")

    @up.tool
    async def work() -> str:
        started.set()
        await asyncio.to_thread(release.wait, 10)
        return "done"

    _ = work
    with _passthrough(up) as gw:
        c = Raw(gw, JSON)
        c.initialize()
        got: list[httpx.Response] = []
        t = threading.Thread(target=lambda: got.append(c.call("up___work")))
        t.start()
        try:
            assert started.wait(5)
            assert httpx.delete(gw.url, headers={"mcp-session-id": c.http.headers["mcp-session-id"]}).is_success
            t.join(5)
            assert got, "the request was left hanging"
        finally:
            release.set()
            t.join(10)
        assert got[0].status_code == 500
        assert "No response received" in got[0].json()["error"]["message"]


@pytest.mark.parametrize("accept", [JSON, SSE])
def test_client_disconnect_reaches_the_app(accept):
    gone = threading.Event()

    async def app(_scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", SSE.encode())]})
        while (await receive())["type"] != "http.disconnect":
            pass
        gone.set()

    with serve_asgi(AcceptCompatMiddleware(app, path="/mcp")) as base:
        with pytest.raises(httpx.ReadTimeout):
            httpx.post(f"{base}/mcp", json={}, headers={"accept": accept}, timeout=0.5)
        assert gone.wait(5)


@pytest.mark.parametrize("eol", [b"\n", b"\r", b"\r\n"])
@pytest.mark.parametrize("size", [1, 2, 3, 7, 10_000])
def test_sse_parser_handles_any_chunking(eol, size):
    lines = [": ping", "", "event: message", "id: 1", 'data: {"a":', 'data:"é"}', "", "data: second", "", "data: cut"]
    stream = eol.join(line.encode() for line in lines) + eol
    parser = SSEParser()
    events = [e for i in range(0, len(stream), size) for e in parser.feed(stream[i : i + size])]
    assert events == ['{"a":\n"é"}'.encode(), b"second"]


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ([], False),
        (["*/*"], False),
        (["text/*"], False),
        (["text/html"], False),
        (["Text/Event-Stream; q=0.5"], True),
        ([f"{JSON}, {SSE};q=0"], False),
        ([JSON, SSE], True),
    ],
)
def test_accepts_sse(values, expected):
    assert accepts_sse(Headers(raw=[(b"accept", v.encode()) for v in values])) is expected
