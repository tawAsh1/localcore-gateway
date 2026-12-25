"""Regression tests for bugs found in a code sweep."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from localcore_gateway import __main__ as cli
from localcore_gateway.config import GatewayConfig, LambdaFunctionConfig
from localcore_gateway.gateway import build_gateway
from localcore_gateway.history import InvocationLog
from localcore_gateway.lambda_emu.native import NativeLambdaInvoker
from localcore_gateway.targets.base import Target, ToolDef, ToolOutcome
from localcore_gateway.targets.smithy_target import SmithyTarget

# --- native worker ---


def _invoker(tmp_path, code: str, timeout_sec: float = 10) -> NativeLambdaInvoker:
    (tmp_path / "h.py").write_text(code)
    return NativeLambdaInvoker(
        LambdaFunctionConfig(handler="h.handler", timeout_sec=timeout_sec), code_roots=[str(tmp_path)]
    )


async def test_cancelled_invoke_does_not_affect_the_next_one(tmp_path):
    inv = _invoker(tmp_path, "import time\ndef handler(e, c):\n    time.sleep(e['s'])\n    return e['id']\n")
    try:
        await inv.invoke({"id": "warm", "s": 0})
        task = asyncio.create_task(inv.invoke({"id": "cancelled", "s": 1}))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await inv.invoke({"id": "next", "s": 0})).payload == "next"
    finally:
        await inv.aclose()


async def test_import_time_logging_is_captured_and_never_blocks(tmp_path):
    # basicConfig() binds sys.stderr at import; > 64 KB used to fill the pipe and hang.
    inv = _invoker(
        tmp_path,
        "import logging\nlogging.basicConfig(level=logging.INFO)\nprint('at import')\n"
        "def handler(e, c):\n    for i in range(2000): logging.info('line %d %s', i, 'x' * 100)\n    return 'ok'\n",
    )
    try:
        res = await inv.invoke({})
    finally:
        await inv.aclose()
    assert res.payload == "ok"
    assert res.logs[1] == "at import"
    assert sum("INFO:root:line" in ln for ln in res.logs) == 2000


async def test_raw_stderr_writes_never_block(tmp_path):
    inv = _invoker(tmp_path, "import os\ndef handler(e, c):\n    os.write(2, b'x' * 500_000)\n    return 'ok'\n")
    try:
        assert (await inv.invoke({})).payload == "ok"
    finally:
        await inv.aclose()


async def test_worker_crash_reports_stderr_tail(tmp_path):
    inv = _invoker(tmp_path, "import os\ndef handler(e, c):\n    os.write(2, b'dying')\n    os._exit(3)\n")
    try:
        res = await inv.invoke({})
    finally:
        await inv.aclose()
    assert res.payload["errorType"] == "WorkerCrash"
    assert "dying" in res.logs


async def test_unserializable_result_is_a_marshal_error(tmp_path):
    inv = _invoker(tmp_path, "def handler(e, c): return {(1, 2): 3}\n")
    try:
        res = await inv.invoke({})
    finally:
        await inv.aclose()
    assert res.errored
    assert res.payload["errorType"] == "Runtime.MarshalError"


# --- gateway ---


async def test_init_failure_is_recorded_in_history(tmp_path):
    (tmp_path / "broken.py").write_text("raise ImportError('nope')\n")
    history = InvocationLog(10)
    mcp, _ = build_gateway(
        GatewayConfig.model_validate(
            {
                "targets": [
                    {
                        "type": "lambda",
                        "name": "d",
                        "lambda": {"handler": "broken.f", "code_root": str(tmp_path)},
                        "tools": [{"name": "t"}],
                    }
                ]
            }
        ),
        history,
    )
    result = await mcp.call_tool("d___t", {})
    assert result.is_error
    assert "handler init failed: ImportError: nope" in result.content[0].text
    records, _next = history.since(0)
    assert [r["is_error"] for r in records] == [True]


@pytest.mark.parametrize("prop", [{"type": "strng"}, {"$ref": "#/$defs/missing"}])
async def test_warn_mode_survives_an_invalid_declared_schema(prop, caplog):
    history = InvocationLog(10)
    schema = {"type": "object", "properties": {"a": prop}}
    tool = {"name": "t", "response": {"a": 1}, "inputSchema": schema, "outputSchema": schema}
    mcp, _ = build_gateway(
        GatewayConfig.model_validate(
            {"server": {"contract_checks": "warn"}, "targets": [{"type": "mock", "name": "d", "tools": [tool]}]}
        ),
        history,
    )
    assert (await mcp.call_tool("d___t", {"a": 1})).content[0].text == '{"a":1}'
    assert "arguments not validated" in caplog.text
    assert "schema is invalid" in history.since(0)[0][0]["contract_violation"]


# --- CLI ---


class _Remote(Target):
    prefix_tools = False
    name = "prod"

    def list_tools(self):
        return [ToolDef(name="orders___look/up", description="", input_schema={"type": "object"})]

    async def call_tool(self, tool_name, arguments):  # noqa: ARG002
        return ToolOutcome(payload=tool_name)


@pytest.mark.parametrize("selector", ["orders___look/up", "prod/orders___look/up", "prod___orders___look/up"])
def test_cli_uses_verbatim_names_for_unprefixed_targets(tmp_path, capsys, monkeypatch, selector):
    (tmp_path / "c.yaml").write_text("targets: []\n")
    monkeypatch.setattr(cli, "build_targets", lambda _cfg: [_Remote()])
    assert cli.main(["tools", "-c", str(tmp_path / "c.yaml")]) == 0
    assert json.loads(capsys.readouterr().out)[0]["name"] == "orders___look/up"
    assert cli.main(["invoke", "-c", str(tmp_path / "c.yaml"), selector]) == 0
    assert json.loads(capsys.readouterr().out)["payload"] == "orders___look/up"


def test_dev_watches_the_config_file(tmp_path, monkeypatch):
    (tmp_path / "my.yaml").write_text("targets: []\n")
    seen: dict = {}
    monkeypatch.setattr("uvicorn.run", lambda *_a, **kw: seen.update(kw))
    monkeypatch.setenv("LCGW_CONFIG", "")  # restored afterwards
    cli.main(["dev", "-c", str(tmp_path / "my.yaml")])
    assert "my.yaml" in seen["reload_includes"]


# --- smithy bindings ---

STR = "smithy.api#String"


def _m(target: str, **traits) -> dict:
    return {"target": target, "traits": {f"smithy.api#{k}": v for k, v in traits.items()}}


async def _smithy(uri: str, members: dict, args: dict, reply: object = None, output: dict | None = None):
    model = {
        "smithy": "2.0",
        "shapes": {
            "e#S": {
                "type": "service",
                "traits": {"aws.protocols#restJson1": {}},
                "operations": [{"target": "e#Op"}],
            },
            "e#Op": {
                "type": "operation",
                "input": {"target": "e#In"},
                "output": {"target": "e#Out"},
                "traits": {"smithy.api#http": {"method": "POST", "uri": uri}},
            },
            "e#In": {"type": "structure", "members": members},
            "e#Out": {"type": "structure", "members": output or {}},
            "e#Inner": {"type": "structure", "members": {"innerName": _m(STR, jsonName="inner_name")}},
            "e#Inners": {"type": "list", "member": {"target": "e#Inner"}},
            "e#Strs": {"type": "list", "member": {"target": STR}},
            "e#Map": {"type": "map", "key": {"target": STR}, "value": {"target": STR}},
        },
    }
    cfg = GatewayConfig.model_validate(
        {"targets": [{"type": "smithy", "name": "s", "base_url": "http://x/base", "model": model}]}
    )
    target = SmithyTarget(cfg.targets[0], cfg)
    seen: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=reply or {})

    target._client = httpx.AsyncClient(base_url="http://x/base", transport=httpx.MockTransport(respond))
    out = await target.call_tool("Op", args)
    await target.aclose()
    assert not out.is_error, out.payload
    return seen[0], out.payload


async def test_smithy_labels_are_percent_encoded():
    label = _m(STR, httpLabel={}, required={})
    req, _ = await _smithy("/a/{k}/{j}", {"k": label, "j": label}, {"k": "x/y?z#{j}", "j": "p"})
    assert req.url.raw_path == b"/base/a/x%2Fy%3Fz%23%7Bj%7D/p"
    req, _ = await _smithy("/a/{k+}", {"k": label}, {"k": "x/y z"})
    assert req.url.raw_path == b"/base/a/x/y%20z"


async def test_smithy_literal_query_is_kept():
    req, _ = await _smithy("/a?type=2", {"q": _m(STR, httpQuery="q")}, {"q": "1"})
    assert dict(req.url.params) == {"type": "2", "q": "1"}


async def test_smithy_null_query_and_header_are_omitted():
    members = {"q": _m(STR, httpQuery="q"), "h": _m(STR, httpHeader="X-H")}
    req, _ = await _smithy("/a", members, {"q": None, "h": None})
    assert not req.url.params
    assert "x-h" not in req.headers


async def test_smithy_list_and_prefix_headers():
    members = {"h": _m("e#Strs", httpHeader="X-H"), "meta": _m("e#Map", httpPrefixHeaders="X-Meta-")}
    req, _ = await _smithy("/a", members, {"h": ["a", "b,c"], "meta": {"k": "v"}})
    assert req.headers["x-h"] == 'a, "b,c"'
    assert req.headers["x-meta-k"] == "v"
    assert req.content == b""


async def test_smithy_json_name_in_requests_only():
    members = {"fooBar": _m(STR, jsonName="foo_bar"), "items": _m("e#Inners")}
    member_form = {"fooBar": "x", "items": [{"innerName": "y"}]}
    wire_form = {"foo_bar": "x", "items": [{"inner_name": "y"}]}
    req, payload = await _smithy("/a", members, member_form, reply=wire_form, output=members)
    assert json.loads(req.content) == wire_form
    assert payload == wire_form  # as on AWS, response keys stay as received
