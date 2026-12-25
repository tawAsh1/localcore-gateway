"""server.supported_versions, server.instructions and tools/list paging, over raw HTTP."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastmcp import Client, FastMCP
from pydantic import ValidationError

from conftest import serve_asgi
from localcore_gateway.config import GatewayConfig, load_config
from localcore_gateway.testing import serve_gateway

V1, V2, V3 = "2025-03-26", "2025-06-18", "2025-11-25"
ACCEPT = {"accept": "application/json, text/event-stream"}


def _tools(count: int) -> dict[str, Any]:
    # Declared in reverse, so that the order has to come from the gateway.
    return {"type": "mock", "name": "m", "tools": [{"name": f"t{i:02}", "response": i} for i in range(count)][::-1]}


def _serve(*, tools: int = 1, **server: Any):
    return serve_gateway({"server": {"stateless": True, **server}, "targets": [_tools(tools)]})


def _post(url: str, method: str, params: dict[str, Any] | None = None, **headers: str) -> httpx.Response:
    message = {"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}}
    return httpx.post(url, json=message, headers={k.replace("_", "-"): v for k, v in headers.items()}, timeout=20)


def _initialize(url: str, version: str, **headers: str) -> dict[str, Any]:
    params = {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "é", "version": "0"}}
    r = _post(url, "initialize", params, **headers)
    assert r.status_code == 200
    return r.json()["result"]


# --- protocol versions ---


@pytest.mark.parametrize(
    ("supported", "requested", "negotiated"),
    [
        ([V1, V2, V3], V2, V2),
        ([V3, V1, V2], "2024-11-05", V3),
        ([V1], V3, V1),
        ([V2, V1], "2026-07-28", V2),
        # Unset: the MCP SDK's own negotiation.
        (None, "2024-11-05", "2024-11-05"),
        (None, "2026-07-28", V3),
    ],
)
def test_initialize_negotiates_a_supported_version(supported, requested, negotiated):
    with _serve(supported_versions=supported) as gw:
        assert _initialize(gw.url, requested)["protocolVersion"] == negotiated
        # The header is for the requests after initialize.
        assert _initialize(gw.url, requested, mcp_protocol_version="bogus")["protocolVersion"] == negotiated


def _unsupported(requested: str, supported: list[str]) -> dict[str, Any]:
    error = {
        "code": -32600,
        "message": f"Unsupported protocol version: {requested}",
        "data": {"requested": requested, "supported": supported},
    }
    return {"jsonrpc": "2.0", "id": 7, "error": error}


def test_unsupported_version_header_is_http_400():
    with _serve(supported_versions=[V3, V2]) as gw:
        assert _post(gw.url, "tools/list", mcp_protocol_version=V2).status_code == 200
        for headers, requested in (({"mcp_protocol_version": "2024-11-05"}, "2024-11-05"), ({}, V1)):
            r = _post(gw.url, "tools/list", **headers)
            assert (r.status_code, r.json()) == (400, _unsupported(requested, [V2, V3]))


def test_missing_version_header_counts_as_2025_03_26():
    with _serve(supported_versions=[V1]) as gw:
        assert _post(gw.url, "tools/list").status_code == 200


@pytest.mark.parametrize("version", [V1, V2, V3])
async def test_sessions_work_with_a_single_version(version):
    with _serve(stateless=False, supported_versions=[version]) as gw:
        async with Client(gw.url) as c:
            assert c.initialize_result.protocolVersion == version
            assert (await c.call_tool("m___t00")).content[0].text == "0"


def test_versions_are_checked_in_the_config(tmp_path):
    path = tmp_path / "gw.yaml"
    path.write_text("server: { supported_versions: [2025-06-18, '2025-11-25'] }")  # the first is a YAML date
    assert load_config(str(path)).server.supported_versions == [V2, V3]
    for versions, message in ((["2026-07-28"], "does not yet"), (["2024-11-05"], V1), ([], "at least 1")):
        with pytest.raises(ValidationError, match=message):
            GatewayConfig.model_validate({"server": {"supported_versions": versions}})


def test_instructions():
    with _serve(instructions="Ask m first.") as gw:
        assert _initialize(gw.url, V3)["instructions"] == "Ask m first."
    with _serve() as gw:
        assert "instructions" not in _initialize(gw.url, V3)


# --- tools/list paging ---


def _pages(url: str) -> list[list[str]]:
    pages, params = [], {}
    while True:
        result = _post(url, "tools/list", params).json()["result"]
        pages.append([t["name"] for t in result["tools"]])
        if "nextCursor" not in result:
            return pages
        params = {"cursor": result["nextCursor"]}


@pytest.mark.parametrize(
    ("server", "count", "sizes"),
    [
        ({}, 30, [30]),
        ({}, 61, [30, 30, 1]),
        ({"tools_page_size": 2}, 4, [2, 2]),
        ({"tools_page_size": 0}, 61, [61]),
    ],
)
def test_tools_are_paged_in_name_order(server, count, sizes):
    with _serve(tools=count, **server) as gw:
        pages = _pages(gw.url)
    assert [len(p) for p in pages] == sizes
    assert [name for page in pages for name in page] == [f"m___t{i:02}" for i in range(count)]


def test_prompts_and_resources_are_paged_too():
    srv = FastMCP("up")
    for i in range(3, 0, -1):
        srv.prompt(lambda: "p", name=f"p{i}")
        srv.resource(f"x://r{i}", title=f"R {i}", mime_type="text/csv", name="r")(lambda: "r")
        srv.resource(f"x://t{i}/{{n}}", description="d", name="t")(lambda n: n)
    with (
        serve_asgi(srv.http_app(path="/mcp")) as base,
        serve_gateway(
            {
                "server": {"stateless": True, "tools_page_size": 2},
                "targets": [{"type": "mcp", "name": "up", "url": f"{base}/mcp"}],
            }
        ) as gw,
    ):
        for method, kind, key, names in (
            ("prompts/list", "prompts", "name", ["up___p1", "up___p2", "up___p3"]),
            ("resources/list", "resources", "uri", ["x://r1", "x://r2", "x://r3"]),
            ("resources/templates/list", "resourceTemplates", "uriTemplate", [f"x://t{i}/{{n}}" for i in (1, 2, 3)]),
        ):
            first = _post(gw.url, method).json()["result"]
            second = _post(gw.url, method, {"cursor": first["nextCursor"]}).json()["result"]
            assert "nextCursor" not in second
            assert [[e[key] for e in page[kind]] for page in (first, second)] == [names[:2], names[2:]]
            assert _post(gw.url, method, {"cursor": "bogus"}).json()["error"]["code"] == -32602
            if kind == "prompts":
                assert first[kind][0]["description"] == ""
            else:  # the upstream's name is replaced by the URI
                assert [e["name"] for e in first[kind]] == names[:2]
                assert first[kind][0]["description"] == ("" if kind == "resources" else "d")
                if kind == "resources":
                    assert (first[kind][0]["title"], first[kind][0]["mimeType"]) == ("R 1", "text/csv")


def test_only_the_capabilities_aws_has_are_advertised():
    with _serve() as gw:
        assert set(_initialize(gw.url, V3)["capabilities"]) <= {"tools", "prompts", "resources"}


@pytest.mark.parametrize(
    "cursor", ["bogus", "", "é", "e30=", "W10=", "eyJhZnRlciI6MX0="]
)  # the last: {} [] {"after":1}
def test_bad_cursor(cursor):
    with _serve() as gw:
        r = _post(gw.url, "tools/list", {"cursor": cursor})
    assert (r.status_code, r.json()["error"]) == (
        200,
        {
            "code": -32602,
            "message": "Invalid parameters: The nextToken value that you provided is invalid or has expired. "
            "Get a new nextToken value and retry your request with it.",
        },
    )


@pytest.mark.parametrize("stateless", [True, False])
async def test_our_clients_and_targets_see_every_page(stateless, caplog):
    with _serve(tools=35, stateless=stateless) as upstream:
        targets = [
            {"type": "mcp", "name": "up", "url": upstream.url},
            {"type": "aws-gateway", "name": "aws", "url": upstream.url, "auth": {"type": "none"}},
        ]
        with serve_gateway({"targets": targets}) as gw:
            async with Client(gw.url) as c:
                assert len(await c.list_tools()) == 70
                for tool in ("up___m___t34", "m___t34"):  # on the last page of the upstream
                    assert (await c.call_tool(tool)).content[0].text == "34"
    assert "not listed" not in caplog.text
