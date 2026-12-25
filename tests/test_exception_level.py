"""server.exception_level (AgentCore `exceptionLevel`), checked on the wire over real HTTP."""

from __future__ import annotations

import contextlib
import json
import logging
from typing import Any

import httpx
import mcp.types as mt
import pytest
from fastmcp import FastMCP
from fastmcp.prompts import Prompt, PromptResult
from mcp.shared.exceptions import McpError, UrlElicitationRequiredError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from conftest import failing_calls, free_port, serve_asgi
from localcore_gateway.__main__ import main
from localcore_gateway.config import GatewayConfig
from localcore_gateway.targets.mock_target import MockTarget
from localcore_gateway.testing import serve_gateway
from test_mcp_fidelity import OUTPUT_SCHEMA, _tool, _upstream
from test_smithy_target import WEATHER_MODEL

GENERIC = "An internal error occurred. Please retry later."
LEVELS = pytest.mark.parametrize("level", ["DEBUG", "NONE"])


def _rpc(url: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
    """One raw JSON-RPC request in stateless mode: exactly what the gateway sent."""
    r = httpx.post(
        url,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={"accept": "application/json, text/event-stream"},
        timeout=20,
    )
    return r.json()


def _call(url: str, tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return _rpc(url, "tools/call", {"name": tool, "arguments": args or {}})


def _serve(level: str | None, *targets: dict[str, Any], **server: Any):
    if level is not None:
        server["exception_level"] = level
    return serve_gateway({"server": {"stateless": True, **server}, "targets": list(targets)})


def _history(gw) -> list[dict[str, Any]]:
    return httpx.get(f"{gw.base_url}/-/invocations").json()["invocations"]


async def _boom(_request) -> JSONResponse:
    return JSONResponse({"message": "secret-detail"}, status_code=500)


@contextlib.contextmanager
def _failing(kind: str, tmp_path):
    """(target config, tool, arguments, a string only the detailed error has)."""
    if kind == "lambda":
        (tmp_path / "h.py").write_text("def handler(event, context):\n    raise RuntimeError('secret-detail')\n")
        fn = {"handler": "h.handler", "code_root": str(tmp_path)}
        yield {"type": "lambda", "name": "t", "lambda": fn, "tools": [{"name": "f"}]}, "t___f", {}, "secret-detail"
    elif kind == "lambda-unreachable":
        port = free_port()
        fn = {"backend": "sam", "sam_function": "F", "sam_endpoint": f"http://127.0.0.1:{port}"}
        yield {"type": "lambda", "name": "t", "lambda": fn, "tools": [{"name": "f"}]}, "t___f", {}, "errorType"
    elif kind == "mock":
        tool = {"name": "f", "error": {"message": "secret-detail"}}
        yield {"type": "mock", "name": "t", "tools": [tool]}, "t___f", {}, "secret-detail"
    elif kind == "openapi":
        spec = {
            "openapi": "3.0.0",
            "info": {"title": "x", "version": "1"},
            "paths": {"/f": {"get": {"operationId": "f", "responses": {"200": {"description": "ok"}}}}},
        }
        with serve_asgi(Starlette(routes=[Route("/f", _boom)])) as base:
            yield {"type": "openapi", "name": "t", "spec": spec, "base_url": base}, "t___f", {}, "secret-detail"
    elif kind == "smithy":
        with serve_asgi(Starlette(routes=[Route("/{rest:path}", _boom)])) as base:
            target = {"type": "smithy", "name": "t", "model": WEATHER_MODEL, "base_url": base}
            yield target, "t___GetCurrentWeather", {"location": "Oslo"}, "secret-detail"
    elif kind == "mcp":
        srv = FastMCP("up")
        srv.tool(lambda: "ok", name="f")
        with serve_asgi(failing_calls(srv.http_app(path="/mcp"), 500)) as base:
            yield {"type": "mcp", "name": "t", "url": f"{base}/mcp"}, "t___f", {}, "statusCode=500"


KINDS = ["lambda", "lambda-unreachable", "mock", "openapi", "smithy", "mcp"]


# --- tools/call ---


@LEVELS
@pytest.mark.parametrize("kind", KINDS)
def test_gateway_failure(kind, level, tmp_path, caplog):
    with (
        _failing(kind, tmp_path) as (target, tool, args, detail),
        caplog.at_level(logging.INFO, logger="lcgw"),
        _serve(level, target) as gw,
    ):
        result = _call(gw.url, tool, args)["result"]
        record = _history(gw)[-1]

    if kind == "mcp":  # an McpException: what the upstream answered is never hidden
        assert detail in result["content"][0]["text"]
        assert "_meta" not in result
    elif level == "NONE":
        assert result == {"content": [{"type": "text", "text": GENERIC}], "isError": True}
    else:
        [block] = result["content"]
        assert detail in block["text"]
        meta = {} if kind in ("openapi", "smithy") else {"_meta": {"debug": block}}  # its server errors come without
        assert result == {"content": [block], **meta, "isError": True}
    # The developer's side keeps the detail at both levels.
    assert record["is_error"]
    assert detail in record["payload"]
    assert any(detail in r.getMessage() for r in caplog.records if r.name == "lcgw")


def test_default_is_debug(tmp_path):
    with _failing("lambda", tmp_path) as (target, tool, args, _), _serve(None, target) as gw:
        result = _call(gw.url, tool, args)["result"]
    payload = json.loads(result["content"][0]["text"])
    assert payload["errorMessage"] == "secret-detail"
    assert payload["stackTrace"]


@LEVELS
def test_exception_escaping_a_target(level, monkeypatch, tmp_path):
    async def broken(*_args):
        raise KeyError("secret-detail")

    monkeypatch.setattr(MockTarget, "call_tool", broken)
    with _failing("mock", tmp_path) as (target, tool, args, _), _serve(level, target) as gw:
        result = _call(gw.url, tool, args)["result"]
        [record] = _history(gw)
    assert result["isError"]
    assert ("secret-detail" in json.dumps(result)) is (level == "DEBUG")
    assert "secret-detail" in record["payload"]


@LEVELS
def test_contract_violation(level):
    tool = {
        "name": "f",
        "outputSchema": OUTPUT_SCHEMA,
        "response": {"n": "secret-detail"},
    }
    with _serve(level, {"type": "mock", "name": "t", "tools": [tool]}, contract_checks="error") as gw:
        result = _call(gw.url, "t___f")["result"]
        [record] = _history(gw)
    assert result["isError"]
    text = result["content"][0]["text"]
    assert text == GENERIC if level == "NONE" else "ContractViolation" in text
    assert record["contract_violation"].startswith("result")


@LEVELS
@pytest.mark.parametrize("schema", [None, OUTPUT_SCHEMA], ids=["plain", "output-schema"])
def test_upstream_iserror_is_the_tools_answer(level, schema):
    content = [mt.TextContent(type="text", text="no such city")]
    answer = mt.CallToolResult(content=content, isError=True, _meta={"debug": "theirs"})
    with (
        _upstream([_tool(outputSchema=schema)], lambda: answer) as url,
        _serve(level, {"type": "mcp", "name": "up", "url": url}) as gw,
    ):
        result = _call(gw.url, "up___t")["result"]
    own = {"lcgw": {"contractChecks": "off"}} if schema else {}
    assert result == {
        "content": [{"type": "text", "text": "no such city"}],
        "_meta": {"debug": "theirs", **own},
        "isError": True,
    }


@LEVELS
def test_url_elicitation_is_forwarded(level):
    def fail() -> mt.CallToolResult:
        raise UrlElicitationRequiredError(
            [mt.ElicitRequestURLParams(message="sign in", url="https://example.com/x", elicitationId="e1")]
        )

    with _upstream([_tool()], fail) as url, _serve(level, {"type": "mcp", "name": "up", "url": url}) as gw:
        error = _call(gw.url, "up___t")["error"]
    assert error["code"] == -32042
    assert error["data"]["elicitations"][0]["url"] == "https://example.com/x"


@LEVELS
def test_level_survives_a_sync(level):
    tools = [_tool("old")]

    bad = mt.CallToolResult(content=[], structuredContent={"n": "x"})
    target = {"type": "mcp", "name": "up"}
    with (
        _upstream(tools, lambda: bad) as url,
        _serve(level, {**target, "url": url}, contract_checks="error") as gw,
    ):
        tools[:] = [_tool("new", outputSchema=OUTPUT_SCHEMA)]
        assert httpx.post(f"{gw.base_url}/-/sync").json()["targets"]["up"]["added"] == ["new"]
        text = _call(gw.url, "up___new")["result"]["content"][0]["text"]
    assert (text == GENERIC) is (level == "NONE")


def test_invoke_stays_detailed(tmp_path, capsys):
    cfg = {
        "server": {"exception_level": "NONE"},
        "targets": [{"type": "mock", "name": "t", "tools": [{"name": "f", "error": {"message": "secret-detail"}}]}],
    }
    path = tmp_path / "c.yaml"
    path.write_text(json.dumps(cfg))
    assert main(["invoke", "-c", str(path), "t___f"]) == 1
    assert "secret-detail" in capsys.readouterr().out


def test_value_validated():
    with pytest.raises(ValueError, match="exception_level"):
        GatewayConfig.model_validate({"server": {"exception_level": "INFO"}})


# --- prompts/get and resources/read ---

READS = pytest.mark.parametrize(
    ("method", "params"),
    [
        ("prompts/get", {"name": "up___p"}),
        ("resources/read", {"uri": "doc://r"}),
        ("resources/read", {"uri": "doc://t/1"}),
    ],
    ids=["prompt", "resource", "template"],
)


@contextlib.contextmanager
def _catalog():
    """An upstream whose HTTP endpoint can be switched off: (url, state)."""
    srv = FastMCP("up")
    state: dict[str, Any] = {"status": None, "error": None}

    def answer() -> str:
        if state["error"] is not None:
            raise McpError(state["error"])
        return "fine"

    class RawPrompt(Prompt):  # a function prompt would rewrap the error
        async def render(self, _arguments: dict[str, Any] | None = None) -> PromptResult:
            return PromptResult(answer())

    srv.add_prompt(RawPrompt(name="p"))
    srv.resource("doc://r")(answer)

    @srv.resource("doc://t/{n}")
    def _t(n: str) -> str:  # noqa: ARG001
        return answer()

    inner = srv.http_app(path="/mcp")

    async def app(scope, receive, send):
        if scope["type"] == "http" and state["status"]:
            await JSONResponse({"reason": "x"}, status_code=state["status"])(scope, receive, send)
        else:
            await inner(scope, receive, send)

    with serve_asgi(app) as base:
        yield f"{base}/mcp", state


@LEVELS
@READS
@pytest.mark.parametrize("connected", [True, False], ids=["mid-session", "connecting"])
@pytest.mark.parametrize("status", [500, 404])
def test_unreachable_upstream_for_prompts_and_resources(level, method, params, connected, status, caplog):
    with _catalog() as (url, state), _serve(level, {"type": "mcp", "name": "up", "url": url}) as gw:
        if connected:
            assert "result" in _rpc(gw.url, method, params)
        state["status"] = status
        with caplog.at_level(logging.INFO, logger="lcgw"):
            error = _rpc(gw.url, method, params)["error"]
    if connected:  # the upstream's own answer to the request
        assert error["code"] == -32603
        assert f"statusCode={status}" in error["message"]
    elif level == "NONE":
        assert error == {"code": -32603, "message": GENERIC}
        assert any("failed: " in r.getMessage() for r in caplog.records if r.name == "lcgw")
    else:
        assert error["message"] != GENERIC


@LEVELS
@READS
def test_upstream_error_answer_to_prompts_and_resources(level, method, params):
    operation = "getPrompt" if method == "prompts/get" else "readResource"
    with _catalog() as (url, state), _serve(level, {"type": "mcp", "name": "up", "url": url}) as gw:
        state["error"] = mt.ErrorData(code=-32002, message="no such document", data={"uri": "doc://x"})
        error = _rpc(gw.url, method, params)["error"]
    message = f"McpException - MCP {operation} failed: no such document"
    assert error == {"code": -32002, "message": message, "data": {"uri": "doc://x"}}


@LEVELS
@READS
def test_timeout_for_prompts_and_resources(level, method, params, monkeypatch):
    async def slow(*_args, **_kwargs):
        raise McpError(mt.ErrorData(code=408, message="Timed out while waiting"))

    monkeypatch.setattr("fastmcp.Client.get_prompt", slow)
    monkeypatch.setattr("fastmcp.Client.read_resource", slow)
    with _catalog() as (url, _), _serve(level, {"type": "mcp", "name": "up", "url": url}) as gw:
        error = _rpc(gw.url, method, params)["error"]
    assert (error == {"code": -32603, "message": GENERIC}) is (level == "NONE")
