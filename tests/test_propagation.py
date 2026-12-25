"""Header and query parameter propagation (`metadata_configuration`), over real HTTP."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qsl

import httpx
import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from fastmcp import Client, Context, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.dependencies import get_http_request
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import Route

from conftest import serve_asgi
from localcore_gateway.app import _hide_query
from localcore_gateway.config import GatewayConfig
from localcore_gateway.gateway import build_targets
from localcore_gateway.lambda_emu.base import InvokeResult
from localcore_gateway.request_context import RequestMetadata, ResponseHeaders, use_request
from localcore_gateway.targets.lambda_target import LambdaTarget
from localcore_gateway.testing import serve_gateway
from test_smithy_target import WEATHER_MODEL

ALLOW = {
    "allowed_request_headers": ["X-Tenant-Id", "x-trace", "under_score"],
    "allowed_response_headers": ["X-Rate-Left"],
    "allowed_query_parameters": ["version"],
}
CLIENT_HEADERS = {
    "x-tenant-id": "tenant-1",
    "x-trace": "trace-1",
    "x-secret": "leak-me",
    "under_score": "leak-me",
    "authorization": "Bearer leak-me",
    "cookie": "session=leak-me",
}
QUERY = "?version=v%201&hidden=leak-me"


# --- backends -----------------------------------------------------------------


@contextmanager
def _spy(app: Any) -> Iterator[tuple[str, list[dict]]]:
    """Serve `app`, recording every request it gets."""
    seen: list[dict] = []

    async def spy(scope, receive, send):
        if scope["type"] != "http":
            await app(scope, receive, send)
            return
        body = b""
        more = True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        seen.append(
            {
                "http_method": scope["method"],
                "url_path": scope["path"],
                "raw_path": scope["raw_path"].decode(),
                "raw_query": scope["query_string"].decode(),
                "query": parse_qsl(scope["query_string"].decode()),
                "headers": {k.decode(): v.decode() for k, v in scope["headers"]},
                "body": body,
                "rpc": json.loads(body).get("method") if body.startswith(b"{") else None,
            }
        )
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        async def tag(message):
            if message["type"] == "http.response.start":
                extra = [(b"x-rate-left", b"7"), (b"x-internal", b"leak-me")]
                message = {**message, "headers": [*message["headers"], *extra]}
            await send(message)

        await app(scope, replay, tag)

    with serve_asgi(spy) as base:
        yield base, seen


def _rest_app() -> Starlette:
    async def ok(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": 1})

    async def fail(_request: Request) -> PlainTextResponse:
        return PlainTextResponse("slow down", status_code=429)

    async def lam(request: Request) -> JSONResponse:
        return JSONResponse(json.loads(base64.b64decode(request.headers["x-amz-client-context"]))["custom"])

    return Starlette(
        routes=[
            Route("/things", ok),
            Route("/weather", ok),
            Route("/fail", fail),
            Route("/2015-03-31/functions/Fn/invocations", lam, methods=["POST"]),
        ]
    )


def _mcp_app(*, json_response: bool = False) -> Any:
    srv = FastMCP("up")

    @srv.tool
    async def whoami(delay: float = 0) -> dict:
        request = get_http_request()
        await asyncio.sleep(delay)
        return {"tenant": request.headers.get("x-tenant-id"), "version": request.query_params.get("version")}

    @srv.tool
    async def chatty(ctx: Context) -> str:
        await ctx.report_progress(1, 2)
        return "done"

    @srv.prompt
    def hello() -> str:
        return "hi"

    @srv.resource("res://one")
    def one() -> str:
        return "1"

    return srv.http_app(path="/mcp", json_response=json_response)


OPENAPI = {
    "openapi": "3.0.0",
    "info": {"title": "t", "version": "1"},
    "paths": {
        path: {
            "get": {
                "operationId": path.strip("/"),
                "parameters": [
                    {"name": "q", "in": "query", "schema": {"type": "string"}},
                    {"name": "X-Declared", "in": "header", "schema": {"type": "string"}},
                ],
                "responses": {"200": {"description": "ok"}},
            }
        }
        for path in ("/things", "/fail")
    },
}


def _target(kind: str, base: str, **extra) -> dict:
    return {
        "openapi": {"type": "openapi", "name": "t", "spec": OPENAPI, "base_url": base},
        "smithy": {"type": "smithy", "name": "t", "model": WEATHER_MODEL, "base_url": base},
        "mcp": {"type": "mcp", "name": "t", "url": f"{base}/mcp"},
        "aws-gateway": {"type": "aws-gateway", "name": "t", "url": f"{base}/mcp"},
    }[kind] | extra


HTTP_KINDS = {
    "openapi": ("t___things", {"q": "arg"}),
    "smithy": ("t___GetCurrentWeather", {"location": "Oslo"}),
    "mcp": ("t___whoami", {}),
    "aws-gateway": ("whoami", {}),
}
http_kinds = pytest.mark.parametrize("kind", HTTP_KINDS)


def _backend(kind: str) -> Any:
    return _mcp_app() if kind in ("mcp", "aws-gateway") else _rest_app()


def _rpc(name: str, arguments: dict | None = None) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}


def _post(url: str, name: str, arguments: dict | None = None, *, sse: bool = False, **headers) -> httpx.Response:
    """One raw tools/call in its own session."""
    with httpx.Client(timeout=30) as hc:
        accept = {"accept": "application/json, text/event-stream" if sse else "application/json"}
        params = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
        init = hc.post(
            url.partition("?")[0],
            json={"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": params},
            headers=accept,
        )
        session = {"mcp-session-id": init.headers["mcp-session-id"]} if "mcp-session-id" in init.headers else {}
        response = hc.post(url, json=_rpc(name, arguments), headers={**accept, **session, **headers})
        assert response.status_code == 200, response.text
        if session:
            assert response.headers["mcp-session-id"] == session["mcp-session-id"]
        return response


def _last_call(seen: list[dict]) -> dict:
    return next(r for r in reversed(seen) if r["rpc"] in (None, "tools/call") and r["http_method"] in ("GET", "POST"))


def _assert_no_leak(value: Any) -> None:
    assert "leak-me" not in repr(value)


# --- config ---------------------------------------------------------------------


def _validate(metadata: dict, **extra) -> GatewayConfig:
    return GatewayConfig.model_validate(
        {"targets": [{"type": "mcp", "name": "t", "url": "http://h/mcp", "metadata_configuration": metadata, **extra}]}
    )


@pytest.mark.parametrize("field", ["allowed_request_headers", "allowed_response_headers"])
@pytest.mark.parametrize(
    "name",
    ["Authorization", "COOKIE", "x-forwarded-for", "Set-Cookie", ":path", "X-Amzn-Trace-Id", "a b", "x.y", "", "x\n"],
)
def test_header_names_agentcore_rejects(field, name):
    with pytest.raises(ValueError, match=field):
        _validate({field: [name]})


def test_name_limits():
    ok = {
        "allowed_request_headers": ["X-Amzn-Bedrock-AgentCore-Runtime-Custom-Foo", "a" * 100],
        "allowed_query_parameters": ["authorization", "b" * 40],  # the restricted list is about headers
    }
    assert _validate(ok).targets[0].metadata_configuration
    for field, bad in [
        ("allowed_request_headers", ["X-A", "x-a"]),
        ("allowed_response_headers", ["X-A", "x-a"]),
        ("allowed_request_headers", ["a" * 101]),
        ("allowed_query_parameters", ["b" * 41]),
        ("allowed_query_parameters", ["b[c]"]),
        ("allowed_reqest_headers", ["x-typo"]),
    ]:
        with pytest.raises(ValueError, match=field):
            _validate({field: bad})


def test_names_used_by_outbound_auth_are_rejected():
    key = {"type": "apikey", "name": "X-Key", "value": "k"}
    with pytest.raises(ValueError, match="API key"):
        _validate({"allowed_request_headers": ["x-key"]}, auth=key)
    with pytest.raises(ValueError, match="API key"):
        _validate({"allowed_query_parameters": ["x-key"]}, auth={**key, "in": "query"})
    with pytest.raises(ValueError, match="SigV4"):
        _validate({"allowed_request_headers": ["X-Amz-Date"]}, type="aws-gateway", auth={"type": "sigv4"})


def test_stdio_target_has_nothing_to_propagate_to():
    with pytest.raises(ValueError, match="requires `url`"):
        _validate({"allowed_request_headers": ["x-a"]}, url=None, command="python")


@pytest.mark.parametrize(("kind", "header"), [("openapi", "x-declared"), ("smithy", None)])
def test_headers_declared_in_the_api_schema_are_rejected(kind, header):
    if header is None:  # whatever header the model binds
        header = re.search(r'"smithy\.api#httpHeader": "([^"]+)"', json.dumps(WEATHER_MODEL))[1].upper()
    target = _target(kind, "http://h", metadata_configuration={"allowed_request_headers": [header]})
    with pytest.raises(ValueError, match="operation"):
        build_targets(GatewayConfig.model_validate({"targets": [target]}))


# --- Lambda targets -----------------------------------------------------------------


def _lambda(tmp_path, metadata: dict | None = ALLOW, **lam) -> dict:
    (tmp_path / "h.py").write_text("def handler(event, context):\n    return context.client_context.custom\n")
    target = {
        "type": "lambda",
        "name": "fn",
        "lambda": {"backend": "native", "handler": "h.handler", "code_root": str(tmp_path), **lam},
        "tools": [{"name": "ctx"}],
    }
    return {"targets": [target | ({"metadata_configuration": metadata} if metadata else {})]}


def _custom(url: str, **headers) -> dict:
    result = _post(url, "fn___ctx", **headers).json()["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


HEADERS_KEY = "bedrockAgentCorePropagatedHeaders"
QUERY_KEY = "bedrockAgentCorePropagatedQueryParameters"
EXPECTED_HEADERS = {"x-tenant-id": "tenant-1", "x-trace": "trace-1"}


def test_lambda_native(tmp_path):
    with serve_gateway(_lambda(tmp_path)) as gw:
        custom = _custom(gw.url + QUERY, **CLIENT_HEADERS)
        assert custom[HEADERS_KEY] == EXPECTED_HEADERS
        assert custom[QUERY_KEY] == {"version": "v 1"}
        _assert_no_leak(custom)
        # Allowlisted but not sent: the keys are absent, not empty.
        assert not {HEADERS_KEY, QUERY_KEY} & _custom(gw.url).keys()


def test_lambda_gets_names_as_the_client_spelled_them(tmp_path):
    metadata = {
        "allowed_request_headers": ["x-tenant-id", "X-Empty", "x-dup"],
        "allowed_query_parameters": ["version", "empty"],
    }
    # httpx sends header names as given. Raw pairs, since a dict cannot repeat a name.
    pairs = [("X-TENANT-id", "t"), ("x-empty", ""), ("X-Dup", "first"), ("x-dup", "second")]
    with serve_gateway(_lambda(tmp_path, metadata) | {"server": {"stateless": True}}) as gw:
        url = f"{gw.url}?VERSION=%E3%81%82+b&version=2&empty="
        result = httpx.post(url, json=_rpc("fn___ctx"), headers=pairs).json()["result"]
    custom = json.loads(result["content"][0]["text"])
    assert custom[HEADERS_KEY] == {"X-TENANT-id": "t", "x-empty": "", "X-Dup": "first"}
    assert custom[QUERY_KEY] == {"VERSION": "\u3042 b", "empty": ""}


def test_lambda_client_context_limit(tmp_path, caplog):
    with serve_gateway(_lambda(tmp_path)) as gw:
        assert _custom(gw.url, **{"x-trace": "a" * 3000})[HEADERS_KEY] == {"x-trace": "a" * 3000}
        result = _post(gw.url, "fn___ctx", **{"x-trace": "a" * 3500}).json()["result"]
    assert result["isError"]
    text = (
        "Invalid request to Lambda function local-function. Invalid parameter or request content. "
        "Check your request parameters and retry."
    )
    assert result["content"] == [{"type": "text", "text": text}]
    assert result["_meta"]["debug"]["text"] == text
    assert "aaaa" not in caplog.text + json.dumps(result)


async def test_lambda_client_context_limit_counts_characters(tmp_path):
    cfg = GatewayConfig.model_validate(_lambda(tmp_path))
    target = LambdaTarget(cfg.targets[0], cfg)
    sizes = []

    def request(value: str) -> RequestMetadata:
        return RequestMetadata(query=(("version", value),))

    async def invoke(_event, client_context):
        sizes.append(len(json.dumps({"custom": client_context}, ensure_ascii=False, separators=(",", ":"))))
        return InvokeResult(payload="ok")

    target._invoker = SimpleNamespace(invoke=invoke)
    with use_request(request("")):
        await target.call_tool("ctx", {})
    room = 3583 - sizes[0]
    for length, refused in ((room, False), (room + 1, True)):
        with use_request(request("\u3042" * length)):
            assert (await target.call_tool("ctx", {})).is_error is refused
    assert sizes[-1] == 3583


def test_lambda_json_string(tmp_path):
    with serve_gateway(_lambda(tmp_path, propagated_headers_encoding="JSON_STRING")) as gw:
        custom = _custom(gw.url + QUERY, **CLIENT_HEADERS)
    assert custom[HEADERS_KEY] == '{"x-tenant-id":"tenant-1","x-trace":"trace-1"}'
    assert custom[QUERY_KEY] == '{"version":"v 1"}'


def test_lambda_without_configuration_gets_nothing(tmp_path):
    with serve_gateway(_lambda(tmp_path, None)) as gw:
        custom = _custom(gw.url + QUERY, **CLIENT_HEADERS)
    assert not {HEADERS_KEY, QUERY_KEY} & custom.keys()
    _assert_no_leak(custom)


@pytest.mark.parametrize("encoding", ["JSON_NESTED", "JSON_STRING"])
@pytest.mark.parametrize("backend", ["sam", "aws"])
def test_lambda_sam_and_aws(tmp_path, monkeypatch, backend, encoding):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKID")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "SECRET")
    with _spy(_rest_app()) as (base, _seen):
        monkeypatch.setenv("AWS_ENDPOINT_URL_LAMBDA", base)  # the local stand-in, not AWS
        lam = {"backend": backend, "sam_endpoint": base, "sam_function": "Fn", "aws_function": "Fn"}
        with serve_gateway(_lambda(tmp_path, **lam, propagated_headers_encoding=encoding)) as gw:
            custom = _custom(gw.url + QUERY, **CLIENT_HEADERS)
    headers = custom[HEADERS_KEY]
    assert (json.loads(headers) if encoding == "JSON_STRING" else headers) == EXPECTED_HEADERS
    _assert_no_leak(custom)


def test_invalid_header_values_are_dropped(tmp_path, caplog):
    with serve_gateway(_lambda(tmp_path)) as gw:
        custom = _custom(gw.url, **{"x-tenant-id": "a" * 4097, "x-trace": "ok"})
        assert custom[HEADERS_KEY] == {"x-trace": "ok"}
        custom = _custom(gw.url, **{"x-tenant-id": "caf\u00e9".encode("latin-1")})
        assert HEADERS_KEY not in custom
    assert "'X-Tenant-Id' not propagated" in caplog.text
    assert "aaaa" not in caplog.text
    assert "caf" not in caplog.text


# --- HTTP targets -------------------------------------------------------------------


@http_kinds
def test_http_targets_get_only_what_is_allowlisted(kind):
    tool, args = HTTP_KINDS[kind]
    with (
        _spy(_backend(kind)) as (base, seen),
        serve_gateway({"targets": [_target(kind, base, metadata_configuration=ALLOW)]}) as gw,
    ):
        response = _post(gw.url + QUERY, tool, args, **CLIENT_HEADERS)
        assert not response.json()["result"].get("isError")
        got = _last_call(seen)
        assert got["headers"]["x-tenant-id"] == "tenant-1"
        assert got["headers"]["x-trace"] == "trace-1"
        assert ("version", "v 1") in got["query"]
        assert set(args.items()) <= {*got["query"], *args.items()}
        _assert_no_leak(seen)
        # Response direction.
        assert response.headers["x-rate-left"] == "7"
        assert "x-internal" not in response.headers


@http_kinds
def test_http_targets_get_nothing_by_default(kind):
    tool, args = HTTP_KINDS[kind]
    with _spy(_backend(kind)) as (base, seen), serve_gateway({"targets": [_target(kind, base)]}) as gw:
        response = _post(gw.url + QUERY, tool, args, **CLIENT_HEADERS)
    _assert_no_leak(seen)
    assert "tenant-1" not in repr(seen)
    assert "trace-1" not in repr(seen)
    assert "version" not in dict(_last_call(seen)["query"])
    assert "x-rate-left" not in response.headers


def test_configured_values_win_over_client_values():
    metadata = {"allowed_request_headers": ["x-static"], "allowed_query_parameters": ["q", "fixed"]}
    with _spy(_rest_app()) as (base, seen):
        rest = _target("openapi", base, metadata_configuration=metadata, auth={"type": "bearer", "value": "tok"})
        with serve_gateway({"targets": [rest]}) as gw:
            _post(f"{gw.url}?q=client", "t___things", {"q": "arg"}, authorization="Bearer client")
    assert seen[-1]["query"] == [("q", "arg")]
    assert seen[-1]["headers"]["authorization"] == "Bearer tok"

    with _spy(_mcp_app()) as (base, seen):
        up = _target("mcp", base, metadata_configuration=metadata, headers={"X-Static": "config"})
        up["url"] += "?fixed=1"
        with serve_gateway({"targets": [up]}) as gw:
            _post(f"{gw.url}?fixed=2", "t___whoami", **{"x-static": "client"})
    call = _last_call(seen)
    assert call["headers"]["x-static"] == "config"
    assert call["query"] == [("fixed", "1")]


def test_the_clients_session_id_never_reaches_an_mcp_target():
    names = ["mcp-session-id", "mcp-protocol-version", "x-tenant-id"]
    metadata = {"allowed_request_headers": names, "allowed_response_headers": names}
    srv = FastMCP("up")
    srv.tool(lambda: "ok", name="ping")
    app = srv.http_app(path="/mcp", stateless_http=True)  # so the upstream issues no ID of its own
    with (
        _spy(app) as (base, seen),
        serve_gateway({"targets": [_target("mcp", base, metadata_configuration=metadata)]}) as gw,
    ):
        _post(gw.url, "t___ping", **{"x-tenant-id": "t1"})  # also checks the ID in the response
    assert _last_call(seen)["headers"]["x-tenant-id"] == "t1"
    assert not any("mcp-session-id" in r["headers"] for r in seen)


@http_kinds
def test_sigv4_covers_the_propagated_values(kind, monkeypatch):
    creds = Credentials("AKIDEXAMPLE", "SECRET", "TOKEN")
    monkeypatch.setattr("boto3.session.Session.get_credentials", lambda _self: creds)
    service = {} if kind == "aws-gateway" else {"service": "lambda"}
    auth = {"type": "sigv4", "region": "us-east-1", **service}
    metadata = ALLOW | {"allowed_request_headers": ["X-Tenant-Id", "x-amz-custom"]}
    tool, args = HTTP_KINDS[kind]
    with (
        _spy(_backend(kind)) as (base, seen),
        serve_gateway({"targets": [_target(kind, base, metadata_configuration=metadata, auth=auth)]}) as gw,
    ):
        _post(f"{gw.url}?version=a%2Bb%20c%2F%E3%81%82", tool, args, **{"x-tenant-id": "t1", "x-amz-custom": "c1"})
        got = _last_call(seen)
        assert ("version", "a+b c/\u3042") in got["query"]

    # Recompute the signature from what arrived.
    sent = got["headers"]
    signed = re.search(r"SignedHeaders=([^,]+)", sent["authorization"])[1].split(";")
    assert {"host", "x-amz-date", "x-amz-security-token", "x-tenant-id", "x-amz-custom"} <= set(signed)
    request = AWSRequest(
        method=got["http_method"],
        url=f"{base}{got['url_path']}?{got['raw_query']}",
        data=got["body"],
        headers={n: sent[n] for n in signed},
    )
    request.context["timestamp"] = sent["x-amz-date"]
    signer = SigV4Auth(creds, auth.get("service", "bedrock-agentcore"), "us-east-1")
    signature = signer.signature(signer.string_to_sign(request, signer.canonical_request(request)), request)
    assert sent["authorization"].endswith(f"Signature={signature}")


# --- isolation between callers of a shared MCP session ------------------------------


@pytest.mark.parametrize("json_response", [False, True], ids=["sse-upstream", "json-upstream"])
async def test_overlapping_callers_never_see_each_others_values(json_response):
    started: list[str | None] = []

    async def call(url: str, i: int) -> None:
        headers = {} if i % 5 == 0 else {"x-tenant-id": f"tenant-{i}"}
        transport = StreamableHttpTransport(f"{url}?version={i}", headers=headers)
        async with Client(transport) as c:
            for _ in range(3):
                res = await c.call_tool("t___whoami", {"delay": 0.05 + (i % 4) * 0.05})
                started.append(headers.get("x-tenant-id"))
                assert res.structured_content == {"tenant": headers.get("x-tenant-id"), "version": str(i)}

    with (
        _spy(_mcp_app(json_response=json_response)) as (base, seen),
        serve_gateway({"targets": [_target("mcp", base, metadata_configuration=ALLOW)]}) as gw,
    ):
        await asyncio.gather(*(call(gw.url, i) for i in range(12)))

        calls = [r for r in seen if r["rpc"] == "tools/call"]
        assert len(calls) == len(started) == 36
        assert len({r["headers"]["mcp-session-id"] for r in calls}) == 1  # they did share the session
        # Nobody's values travel with the requests that serve everybody.
        for r in seen:
            if r["rpc"] != "tools/call":
                assert "x-tenant-id" not in r["headers"]
                assert not r["query"]


async def test_overlapping_response_headers_stay_with_their_caller():
    async def echo(request: Request) -> JSONResponse:
        tenant = request.headers.get("x-tenant-id", "none")
        await asyncio.sleep(0.05 * (hash(tenant) % 4))
        return JSONResponse({}, headers={"x-rate-left": tenant})

    app = Starlette(routes=[Route("/things", echo)])
    with (
        serve_asgi(app) as base,
        serve_gateway({"targets": [_target("openapi", base, metadata_configuration=ALLOW)]}) as gw,
    ):
        results = await asyncio.gather(
            *(
                asyncio.to_thread(_post, gw.url, "t___things", sse=i % 2 == 0, **{"x-tenant-id": f"t{i}"})
                for i in range(8)
            )
        )
    assert [r.headers["x-rate-left"] for r in results] == [f"t{i}" for i in range(8)]


@pytest.mark.parametrize("kind", ["openapi", "smithy", "mcp"])
def test_cookies_set_for_one_caller_are_not_sent_for_another(kind):
    tool, args = HTTP_KINDS[kind]
    inner = _backend(kind)

    async def app(scope, receive, send):
        tenant = dict(scope.get("headers", ())).get(b"x-tenant-id")

        async def with_cookie(message):
            if tenant and message["type"] == "http.response.start":
                message = {**message, "headers": [*message["headers"], (b"set-cookie", b"login=" + tenant)]}
            await send(message)

        await inner(scope, receive, with_cookie)

    with (
        _spy(app) as (base, seen),
        serve_gateway({"targets": [_target(kind, base, metadata_configuration=ALLOW)]}) as gw,
    ):
        _post(gw.url, tool, args, **{"x-tenant-id": "t1"})
        _post(gw.url, tool, args, **{"x-tenant-id": "t2"})
    assert _last_call(seen)["headers"]["x-tenant-id"] == "t2"
    assert not any("cookie" in r["headers"] for r in seen)


async def test_a_failed_call_does_not_reveal_values_to_other_callers():
    """An HTTP error ends the shared session, so every overlapping call gets the same exception."""
    inner = _mcp_app()

    async def app(scope, receive, send):
        if b"version=bad" in scope.get("query_string", b""):
            await PlainTextResponse("no", status_code=500)(scope, receive, send)
        else:
            await inner(scope, receive, send)

    async def call(url: str, version: str, delay: float) -> str:
        async with Client(f"{url}?version={version}") as c:
            res = await c.call_tool("t___whoami", {"delay": delay}, raise_on_error=False)
            return str(res)

    with (
        serve_asgi(app) as base,
        serve_gateway({"targets": [_target("mcp", base, metadata_configuration=ALLOW)]}) as gw,
    ):
        slow = asyncio.create_task(call(gw.url, "good", 1.0))
        await asyncio.sleep(0.4)
        failed = await call(gw.url, "bad-secret", 0)
        assert "bad-secret" not in failed
        assert "bad-secret" not in await slow
        async with httpx.AsyncClient() as hc:
            history = (await hc.get(f"{gw.base_url}/-/invocations")).text
    assert "whoami" in history
    assert "bad-secret" not in history


async def test_prompts_and_resources_propagate_but_sync_does_not():
    with (
        _spy(_mcp_app()) as (base, seen),
        serve_gateway({"targets": [_target("mcp", base, metadata_configuration=ALLOW)]}) as gw,
    ):
        async with Client(StreamableHttpTransport(gw.url, headers={"x-tenant-id": "t1"})) as c:
            await c.get_prompt("t___hello")
            await c.read_resource("res://one")
        sent = {r["rpc"]: r["headers"].get("x-tenant-id") for r in seen}
        assert sent["prompts/get"] == sent["resources/read"] == "t1"

        seen.clear()
        async with httpx.AsyncClient() as hc:
            await hc.post(f"{gw.base_url}/-/sync?version=1", json={}, headers=CLIENT_HEADERS)
        assert {"initialize", "tools/list"} <= {r["rpc"] for r in seen}
        assert "tenant-1" not in repr(seen)
        assert not any(r["query"] for r in seen)


# --- response headers ------------------------------------------------------------------


@pytest.mark.parametrize("stateless", [False, True], ids=["sessions", "stateless"])
@pytest.mark.parametrize("sse", [False, True], ids=["json-client", "sse-client"])
@pytest.mark.parametrize("kind", ["openapi", "mcp"])
def test_response_headers_in_every_serving_mode(kind, sse, stateless):
    tool, args = HTTP_KINDS[kind]
    with (
        _spy(_backend(kind)) as (base, _seen),
        serve_gateway(
            {
                "server": {"stateless": stateless},
                "targets": [_target(kind, base, metadata_configuration=ALLOW)],
            }
        ) as gw,
    ):
        response = _post(gw.url, tool, args, sse=sse)
    assert response.headers["content-type"].startswith(
        "text/event-stream" if sse and not stateless else "application/json"
    )
    assert response.headers.get_list("x-rate-left") == ["7"]
    assert "x-internal" not in response.headers


def test_response_headers_of_an_error_response():
    with (
        _spy(_rest_app()) as (base, _seen),
        serve_gateway({"targets": [_target("openapi", base, metadata_configuration=ALLOW)]}) as gw,
    ):
        response = _post(gw.url, "t___fail")
    assert response.json()["result"]["isError"]
    assert "Client error: API request failed with status: 429 - slow down" in response.text
    assert response.headers["x-rate-left"] == "7"


def test_stream_starts_with_the_first_event():
    """Progress goes out at once; an SSE upstream's headers are known before it."""
    with (
        _spy(_mcp_app()) as (base, _seen),
        serve_gateway({"targets": [_target("mcp", base, metadata_configuration=ALLOW)]}) as gw,
    ):
        response = _post(gw.url, "t___chatty", sse=True)
    assert response.headers["x-rate-left"] == "7"
    assert '"done"' in response.text


async def test_late_response_headers_are_reported_not_sent(caplog):
    with _spy(_rest_app()) as (base, _seen):
        cfg = GatewayConfig.model_validate({"targets": [_target("openapi", base, metadata_configuration=ALLOW)]})
        (target,) = build_targets(cfg)
        sink = ResponseHeaders(sent=True)
        with use_request(RequestMetadata(response_headers=sink)):
            out = await target.call_tool("things", {})
        await target.aclose()
    assert not out.is_error
    assert sink.values == {}
    assert "X-Rate-Left not propagated" in caplog.text


# --- outside HTTP, replaced requests, logs ------------------------------------------------


@http_kinds
async def test_without_a_client_request_nothing_is_sent(kind):
    tool, args = HTTP_KINDS[kind]
    with _spy(_backend(kind)) as (base, seen):
        cfg = GatewayConfig.model_validate({"targets": [_target(kind, base, metadata_configuration=ALLOW)]})
        (target,) = build_targets(cfg)
        out = await target.call_tool(tool.removeprefix("t___"), args)
        await target.aclose()
    assert not out.is_error
    assert "x-tenant-id" not in _last_call(seen)["headers"]


async def test_use_request_replaces_what_targets_see():
    with _spy(_mcp_app()) as (base, _seen):
        cfg = GatewayConfig.model_validate({"targets": [_target("mcp", base, metadata_configuration=ALLOW)]})
        (target,) = build_targets(cfg)
        with use_request(RequestMetadata(headers={"x-tenant-id": "replaced"}, query=(("version", "2"),))):
            out = await target.call_tool("whoami", {})
        after = await target.call_tool("whoami", {})
        await target.aclose()
    assert out.payload == {"tenant": "replaced", "version": "2"}
    assert after.payload == {"tenant": None, "version": None}


@http_kinds
def test_values_stay_out_of_logs_and_history(kind, caplog):
    caplog.set_level(logging.INFO)
    caplog.set_level(logging.DEBUG, logger="mcp")
    tool, args = HTTP_KINDS[kind]
    # whoami returns what it got, and a target's own result is recorded as is.
    tool = tool.replace("whoami", "chatty")
    with (
        _spy(_backend(kind)) as (base, seen),
        serve_gateway({"targets": [_target(kind, base, metadata_configuration=ALLOW)]}) as gw,
    ):
        _post(f"{gw.url}?version=s3cret-q", tool, args, **{"x-tenant-id": "s3cret-h"})
        assert "s3cret-q" in repr(seen)
        assert "s3cret-h" in repr(seen)
        history = httpx.get(f"{gw.base_url}/-/invocations").json()["invocations"]
    logged = "\n".join(
        r.getMessage() for r in caplog.records if r.name != "httpx" or gw.base_url not in r.getMessage()
    )  # minus this test's own client
    assert "HTTP Request" in logged  # httpx did log the call to the target
    assert "s3cret" not in logged
    assert len(history) == 1
    assert "s3cret" not in repr(history)


def test_access_log_hides_the_query():
    def line(path: str) -> str:
        args = ("127.0.0.1:1", "POST", path, "1.1", 200)
        record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', args, None)
        assert _hide_query(record)
        return record.getMessage()

    assert line("/mcp?version=s3cret") == '127.0.0.1:1 - "POST /mcp?... HTTP/1.1" 200'
    assert "/mcp HTTP" in line("/mcp")
    assert "/-/invocations?since=3" in line("/-/invocations?since=3")
