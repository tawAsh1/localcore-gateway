"""MCP targets pass upstream results, tool metadata and URL elicitations through.

The upstream is a raw low-level MCP server: a FastMCP one normalizes some of
what is under test (e.g. it turns a -32042 error into an isError result).
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import mcp.types as mt
import pytest
from fastmcp import Client
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import McpError
from pydantic import ValidationError

from conftest import serve_asgi
from localcore_gateway.config import GatewayConfig
from localcore_gateway.gateway import build_gateway
from localcore_gateway.targets.base import Target
from localcore_gateway.targets.mcp_target import MCPTarget
from localcore_gateway.testing import GatewayHandle, serve_gateway

BLOCKS: list[mt.ContentBlock] = [
    mt.TextContent(type="text", text="before", annotations=mt.Annotations(audience=["user"], priority=0.5)),
    mt.ImageContent(type="image", data="aW1n", mimeType="image/png"),
    mt.AudioContent(type="audio", data="YXVk", mimeType="audio/wav"),
    mt.EmbeddedResource(
        type="resource", resource=mt.TextResourceContents(uri="doc://1", text="embedded", mimeType="text/plain")
    ),
    mt.ResourceLink(type="resource_link", uri="https://example.com/big.csv", name="big.csv"),
    mt.TextContent(type="text", text="after"),
]
OUTPUT_SCHEMA = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}


def _tool(name: str = "t", **kw: Any) -> mt.Tool:
    return mt.Tool(name=name, description="d", inputSchema={"type": "object"}, **kw)


@contextlib.contextmanager
def _upstream(tools: list[mt.Tool], call: Callable[[], mt.CallToolResult]) -> Iterator[str]:
    """Serve ``tools`` (re-read on every tools/list); every call returns ``call()``."""
    srv: Server = Server("raw")

    @srv.list_tools()
    async def _list() -> list[mt.Tool]:
        return tools

    @srv.call_tool()
    async def _call(_name: str, _arguments: dict[str, Any]) -> mt.CallToolResult:
        return call()

    with _serve_upstream(srv) as url:
        yield url


@contextlib.contextmanager
def _serve_upstream(srv: Server) -> Iterator[str]:
    manager = StreamableHTTPSessionManager(srv)

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            async with manager.run():
                await receive()
                await send({"type": "lifespan.startup.complete"})
                await receive()
            await send({"type": "lifespan.shutdown.complete"})
        else:
            await manager.handle_request(scope, receive, send)

    with serve_asgi(app) as base:
        yield f"{base}/mcp"


# (target type, the name the upstream tool "t" is exposed under)
KINDS = pytest.mark.parametrize(("kind", "exposed"), [("mcp", "up___t"), ("aws-gateway", "t")])


def _serve(url: str, kind: str = "mcp", **server: Any) -> contextlib.AbstractContextManager[GatewayHandle]:
    return serve_gateway({"server": server, "targets": [{"type": kind, "name": "up", "url": url}]})


def _dump(blocks: list[mt.ContentBlock]) -> list[dict[str, Any]]:
    return [b.model_dump(mode="json", by_alias=True) for b in blocks]


# --- results ---


@KINDS
@pytest.mark.parametrize("is_error", [False, True], ids=["success", "isError"])
async def test_result_passes_through_verbatim(kind, exposed, is_error):
    result = mt.CallToolResult(
        content=BLOCKS, structuredContent={"n": 1, "x": None}, isError=is_error, _meta={"example.com/trace": "abc"}
    )
    with _upstream([_tool()], lambda: result) as url, _serve(url, kind) as gw:
        async with Client(gw.url) as c:
            res = await c.call_tool_mcp(exposed, {})
    assert _dump(res.content) == _dump(BLOCKS)
    assert res.structuredContent == {"n": 1, "x": None}
    assert res.isError is is_error
    assert res.meta == {"example.com/trace": "abc"}


@pytest.mark.parametrize("checks", ["off", "error"])
async def test_result_meta_merges_with_the_gateways_own(checks):
    result = mt.CallToolResult(content=BLOCKS, structuredContent={"n": 1}, _meta={"lcgw": "theirs", "k": 1})
    tools = [_tool(outputSchema=OUTPUT_SCHEMA)]
    with _upstream(tools, lambda: result) as url, _serve(url, contract_checks=checks) as gw:
        async with Client(gw.url) as c:
            res = await c.call_tool_mcp("up___t", {})
    assert _dump(res.content) == _dump(BLOCKS)
    assert res.meta == {"lcgw": {"contractChecks": checks}, "k": 1}


async def test_result_without_content_stays_empty():
    with _upstream([_tool()], lambda: mt.CallToolResult(content=[])) as url, _serve(url) as gw:
        async with Client(gw.url) as c:
            res = await c.call_tool_mcp("up___t", {})
    assert res.content == []
    assert not res.isError


async def test_history_keeps_the_reduced_payload():
    result = mt.CallToolResult(content=BLOCKS, isError=True)
    with _upstream([_tool()], lambda: result) as url, _serve(url) as gw:
        async with Client(gw.url) as c:
            await c.call_tool_mcp("up___t", {})
        async with httpx.AsyncClient() as hc:
            history = (await hc.get(f"{gw.base_url}/-/invocations")).text
    assert "beforeafter" in history
    assert "aW1n" not in history


# --- tool metadata ---

METADATA: dict[str, Any] = {
    "title": "A Title",
    "annotations": mt.ToolAnnotations(title="Other", readOnlyHint=True, openWorldHint=False),
    "icons": [mt.Icon(src="https://example.com/i.png", mimeType="image/png", sizes=["48x48"])],
    # `fastmcp` and `ui` mean something to fastmcp itself: it must neither act
    # on nor rewrite another server's values (a non-dict `fastmcp` would even
    # fail the whole tools/list).
    "_meta": {"example.com/k": [1], "fastmcp": "opaque", "ui": {"visibility": ["app"]}},
}


async def _only_tool(url: str) -> mt.Tool:
    async with Client(url) as c:
        (tool,) = await c.list_tools()
    return tool


@KINDS
async def test_tool_metadata_passes_through(kind, exposed):
    with _upstream([_tool(**METADATA)], lambda: mt.CallToolResult(content=[])) as url, _serve(url, kind) as gw:
        tool = await _only_tool(gw.url)
    assert tool.name == exposed
    assert tool.title == METADATA["title"]
    assert tool.annotations == METADATA["annotations"]
    assert tool.icons == METADATA["icons"]
    assert tool.meta == METADATA["_meta"]


async def test_title_is_not_invented_from_annotations():
    tools = [_tool(annotations=mt.ToolAnnotations(title="Hint"))]
    with _upstream(tools, lambda: mt.CallToolResult(content=[])) as url, _serve(url) as gw:
        tool = await _only_tool(gw.url)
    assert tool.title is None
    assert tool.annotations is not None
    assert tool.annotations.title == "Hint"


@pytest.mark.parametrize("key", list(METADATA))
async def test_resync_picks_up_metadata_only_changes(key):
    tools = [_tool()]
    with _upstream(tools, lambda: mt.CallToolResult(content=[])) as url, _serve(url) as gw:
        async with httpx.AsyncClient() as hc:

            async def sync() -> dict[str, Any]:
                return (await hc.post(f"{gw.base_url}/-/sync", json={})).json()["targets"]["up"]

            assert (await sync())["updated"] == []
            tools[0] = _tool(**{key: METADATA[key]})
            assert (await sync())["updated"] == ["t"]
        tool = await _only_tool(gw.url)
    assert tool.model_dump(by_alias=True)[key] == tools[0].model_dump(by_alias=True)[key]


# --- URL elicitation as JSON-RPC error -32042 ---


def _elicitation(n: int, **extra: Any) -> dict[str, Any]:
    return {
        "mode": "url",
        "message": f"Authorize {n}",
        "url": f"https://example.com/auth/{n}",
        "elicitationId": f"id-{n}",
        **extra,
    }


def _raises(data: Any, code: int = mt.URL_ELICITATION_REQUIRED) -> Callable[[], mt.CallToolResult]:
    # The SDK lets only UrlElicitationRequiredError out of a tool as a
    # protocol error; overwrite its payload to send arbitrary ones.
    def call() -> mt.CallToolResult:
        from mcp.shared.exceptions import UrlElicitationRequiredError

        exc = UrlElicitationRequiredError([])
        exc.error = mt.ErrorData(code=code, message="upstream wording", data=data)
        raise exc

    return call


@KINDS
@pytest.mark.parametrize("stateless", [False, True], ids=["sessions", "stateless"])
async def test_url_elicitation_error_is_forwarded(kind, exposed, stateless):
    form = {"mode": "form", "message": "m", "requestedSchema": {"type": "object", "properties": {}}}
    call = _raises({"elicitations": [form, _elicitation(1, extra="dropped"), _elicitation(2)]})
    with _upstream([_tool()], call) as url, _serve(url, kind, stateless=stateless) as gw:
        async with Client(gw.url) as c:
            with pytest.raises(McpError) as ei:
                await c.call_tool_mcp(exposed, {})
            assert await c.list_tools()  # the session survives
    assert ei.value.error.code == -32042
    assert ei.value.error.data == {"elicitations": [_elicitation(1)]}  # the first URL one only
    assert ei.value.error.message == "URL elicitation required"  # generic, not the upstream's


@pytest.mark.parametrize(
    "call",
    [
        _raises(None),
        _raises({"elicitations": None}),
        _raises({"elicitations": ["x", {"mode": "url", "message": "no url"}]}),
        _raises({"elicitations": [_elicitation(1)]}, code=-32000),
    ],
    ids=["no-data", "null-list", "malformed", "other-code"],
)
async def test_other_protocol_errors_stay_tool_errors(call):
    with _upstream([_tool()], call) as url, _serve(url) as gw:
        async with Client(gw.url) as c:
            res = await c.call_tool_mcp("up___t", {})
    assert res.isError
    assert "upstream wording" in res.content[0].text


async def test_direct_call_keeps_the_elicitation_in_the_payload():
    # The `lcgw invoke` / history view, which has no protocol error to raise.
    with _upstream([_tool()], _raises({"elicitations": [_elicitation(1)]})) as url:
        cfg = GatewayConfig.model_validate({"targets": [{"type": "mcp", "name": "up", "url": url}]})
        target = MCPTarget(cfg.targets[0], cfg)
        try:
            out = await target.call_tool("t", {})
        finally:
            await target.aclose()
    assert out.is_error
    assert out.payload["elicitation"] == _elicitation(1)


# --- resource_priority: AWS's default and range ---


@pytest.mark.parametrize("kind", ["mcp", "aws-gateway"])
def test_resource_priority_default_and_range(kind):
    def priority(**extra: Any) -> int:
        cfg = GatewayConfig.model_validate({"targets": [{"type": kind, "name": "x", "url": "http://x/mcp", **extra}]})
        return cfg.targets[0].resource_priority

    assert priority() == Target.resource_priority == 1000
    assert priority(resource_priority=0) == 0
    assert priority(resource_priority=1000) == 1000
    for bad in (-1, 1001):
        with pytest.raises(ValidationError, match="resource_priority"):
            priority(resource_priority=bad)


async def test_priority_between_old_and_new_default_beats_an_unset_one():
    def tools_with_resource(text: str):
        from fastmcp import FastMCP

        srv = FastMCP(text)
        srv.resource("shared://doc")(lambda: text)
        return srv.http_app(path="/mcp")

    with serve_asgi(tools_with_resource("unset")) as a, serve_asgi(tools_with_resource("explicit")) as b:
        cfg = GatewayConfig.model_validate(
            {
                "targets": [
                    {"type": "mcp", "name": "a", "url": f"{a}/mcp"},
                    {"type": "mcp", "name": "b", "url": f"{b}/mcp", "resource_priority": 500},
                ]
            }
        )
        mcp, targets = build_gateway(cfg)
        try:
            async with Client(mcp) as c:
                (out,) = await c.read_resource("shared://doc")
        finally:
            for t in targets:
                await t.aclose()
    assert out.text == "explicit"


# --- prompts and resources ---


@pytest.mark.parametrize(("kind", "prompt"), [("mcp", "up___p"), ("aws-gateway", "p")])
def test_prompt_titles_and_missing_mime_types_are_passed_on(kind, prompt):
    srv: Server = Server("raw")

    @srv.list_tools()
    async def _tools() -> list[mt.Tool]:
        return []

    @srv.list_prompts()
    async def _prompts() -> list[mt.Prompt]:
        arguments = [mt.PromptArgument(name="x", required=True)]
        return [mt.Prompt(name="p", title="P", description="d", arguments=arguments)]

    @srv.list_resources()
    async def _resources() -> list[mt.Resource]:
        return [mt.Resource(uri="demo://a", name="a"), mt.Resource(uri="demo://b", name="b", mimeType="text/plain")]

    @srv.list_resource_templates()
    async def _templates() -> list[mt.ResourceTemplate]:
        return [mt.ResourceTemplate(uriTemplate="demo://t/{n}", name="t")]

    async def _read(req: mt.ReadResourceRequest) -> mt.ServerResult:  # the SDK's decorator would add a MIME type
        uri = req.params.uri
        contents: list[Any] = [
            mt.TextResourceContents(uri=uri, text="body"),
            mt.BlobResourceContents(uri=uri, blob="aW1n"),
            mt.TextResourceContents(uri=uri, text="a,b", mimeType="text/csv"),
        ]
        return mt.ServerResult(mt.ReadResourceResult(contents=contents))

    srv.request_handlers[mt.ReadResourceRequest] = _read

    with _serve_upstream(srv) as url, _serve(url, kind, stateless=True) as gw:

        def ask(method: str, **params: Any) -> dict[str, Any]:
            message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            result = httpx.post(gw.url, json=message, timeout=20).json()["result"]
            for entry in next(iter(result.values())):
                entry.pop("_meta", None)  # FastMCP's own marker
            return result

        assert ask("prompts/list")["prompts"] == [
            {"name": prompt, "title": "P", "description": "d", "arguments": [{"name": "x", "required": True}]}
        ]
        assert ask("resources/list")["resources"] == [
            {"uri": "demo://a", "name": "demo://a", "description": ""},
            {"uri": "demo://b", "name": "demo://b", "description": "", "mimeType": "text/plain"},
        ]
        assert ask("resources/templates/list")["resourceTemplates"] == [
            {"uriTemplate": "demo://t/{n}", "name": "demo://t/{n}", "description": ""}
        ]
        for uri in ("demo://a", "demo://t/1"):
            assert ask("resources/read", uri=uri)["contents"] == [
                {"uri": uri, "text": "body"},
                {"uri": uri, "blob": "aW1n"},
                {"uri": uri, "text": "a,b", "mimeType": "text/csv"},
            ]
