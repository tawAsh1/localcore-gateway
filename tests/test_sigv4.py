"""SigV4 outbound auth (AgentCore `iamCredentialProvider`). No AWS: dummy credentials,
and a local server's view of each request, verified the way AWS verifies it."""

from __future__ import annotations

import re
import sys
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode

import pytest
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from localcore_gateway.config import GatewayConfig
from localcore_gateway.gateway import build_targets
from localcore_gateway.testing import call_tool, serve_gateway
from test_propagation import _mcp_app, _spy, _target
from test_smithy_target import WEATHER_MODEL

CREDS = Credentials("AKIDEXAMPLE", "SECRET", "TOKEN")
AUTH = {"type": "sigv4", "region": "eu-west-1", "service": "execute-api"}
KINDS = pytest.mark.parametrize("kind", ["openapi", "mcp"])


@pytest.fixture(autouse=True)
def _aws_env(monkeypatch):
    """Static credentials; nothing read from the developer's AWS setup."""
    monkeypatch.setattr("boto3.session.Session.get_credentials", lambda _self: CREDS)
    for name in ("AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")


def _assert_signed(got: dict[str, Any], base: str, scope: str = "eu-west-1/execute-api") -> None:
    region, service = scope.split("/")
    sent = got["headers"]
    assert f"/{scope}/aws4_request" in sent["authorization"]
    signed = re.search(r"SignedHeaders=([^,]+)", sent["authorization"])[1].split(";")
    assert {"host", "x-amz-date", "x-amz-security-token"} <= set(signed)
    # AWS decodes the query and re-encodes it strictly, rather than taking it as it came.
    query = urlencode(parse_qsl(got["raw_query"], keep_blank_values=True), quote_via=quote)
    request = AWSRequest(
        method=got["http_method"],
        url=f"{base}{got['raw_path']}" + (f"?{query}" if query else ""),
        data=got["body"],
        headers={n: sent[n] for n in signed},
    )
    request.context["timestamp"] = sent["x-amz-date"]
    signer = SigV4Auth(CREDS, service, region)
    signature = signer.signature(signer.string_to_sign(request, signer.canonical_request(request)), request)
    assert sent["authorization"].endswith(f"Signature={signature}"), (got["http_method"], got["raw_path"])


def _build(target: dict[str, Any]) -> None:
    build_targets(GatewayConfig.model_validate({"targets": [target]}))


# --- OpenAPI targets ---

SPEC = {
    "openapi": "3.0.0",
    "info": {"title": "t", "version": "1"},
    "paths": {
        "/items/{id}": {
            "post": {
                "operationId": "put",
                "parameters": [
                    {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}},
                    {"name": "q", "in": "query", "schema": {"type": "string"}},
                    {"name": "X-Amz-Meta", "in": "header", "schema": {"type": "string"}},
                ],
                "requestBody": {
                    "content": {
                        "application/json": {"schema": {"type": "object", "properties": {"n": {"type": "string"}}}}
                    }
                },
                "responses": {"200": {"description": "ok"}},
            },
            "get": {
                "operationId": "get",
                "parameters": [{"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}],
                "responses": {"200": {"description": "ok"}},
            },
        }
    },
}


async def _echo(request: Request) -> JSONResponse:
    return JSONResponse({"id": request.path_params.get("id"), "q": request.query_params.get("q")})


def _rest() -> Starlette:
    return Starlette(routes=[Route("/{id:path}", _echo, methods=["GET", "POST"])])


def test_openapi_requests_are_signed():
    args = {"id": "a b:c", "q": "x y/z+あ&=*~", "X-Amz-Meta": "m", "n": "本文"}
    with (
        _spy(_rest()) as (base, seen),
        serve_gateway({"targets": [{**_target("openapi", base, auth=AUTH), "spec": SPEC}]}) as gw,
    ):
        assert call_tool(gw.url, "t___put", args) == {"id": "items/a b:c", "q": args["q"]}
        call_tool(gw.url, "t___get", {"id": "1"})
    post, get = seen
    _assert_signed(post, base)
    assert "x-amz-meta" in post["headers"]["authorization"]
    assert post["body"]
    _assert_signed(get, base)


def test_smithy_query_is_signed_as_aws_reads_it():
    target = _target("smithy", "", auth=AUTH, model=WEATHER_MODEL)
    with _spy(_rest()) as (base, seen), serve_gateway({"targets": [target | {"base_url": base}]}) as gw:
        call_tool(gw.url, "t___GetCurrentWeather", {"location": "New York"})
    [got] = seen
    assert ("location", "New York") in got["query"]
    _assert_signed(got, base)


# --- MCP targets ---


def test_every_request_of_an_mcp_session_is_signed():
    with (
        _spy(_mcp_app()) as (base, seen),
        serve_gateway({"targets": [_target("mcp", base, auth=AUTH)]}) as gw,
    ):
        assert call_tool(gw.url, "t___whoami") == {"tenant": None, "version": None}
    # After the `with`: closing the session is part of it.
    kinds = {(r["http_method"], r["rpc"]) for r in seen}
    assert {
        ("POST", "initialize"),
        ("POST", "notifications/initialized"),
        ("POST", "tools/list"),
        ("POST", "tools/call"),
        ("GET", None),
        ("DELETE", None),
    } <= kinds
    for got in seen:
        _assert_signed(got, base)


# --- configuration ---


@KINDS
def test_service_is_required(kind):
    with pytest.raises(ValueError, match=r"auth\.service is required"):
        _build(_target(kind, "http://h", auth={"type": "sigv4", "region": "eu-west-1"}))


@KINDS
def test_region_falls_back_to_the_profile_chain(kind, monkeypatch):
    auth = {"type": "sigv4", "service": "execute-api"}
    app = _mcp_app() if kind == "mcp" else _rest()
    with _spy(app) as (base, seen):
        with pytest.raises(ValueError, match=rf"{kind} target: auth\.region is required"):
            _build(_target(kind, base, auth=auth))
        assert not seen

        monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-1")
        with serve_gateway({"targets": [_target(kind, base, auth=auth)]}) as gw:
            call_tool(gw.url, "t___whoami" if kind == "mcp" else "t___things")
    _assert_signed(seen[-1], base, "ap-northeast-1/execute-api")


@KINDS
def test_profile_is_used(kind, monkeypatch, tmp_path):
    path = tmp_path / "config"
    path.write_text("[profile dev]\nregion = us-west-2\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(path))
    with _spy(_mcp_app() if kind == "mcp" else _rest()) as (base, seen):
        auth = {"type": "sigv4", "service": "execute-api", "profile": "dev"}
        with serve_gateway({"targets": [_target(kind, base, auth=auth)]}) as gw:
            call_tool(gw.url, "t___whoami" if kind == "mcp" else "t___things")
    _assert_signed(seen[-1], base, "us-west-2/execute-api")


@KINDS
def test_missing_credentials_or_extra_fail_at_startup(kind, monkeypatch):
    monkeypatch.setattr("boto3.session.Session.get_credentials", lambda _self: None)
    with pytest.raises(ValueError, match="no AWS credentials found"):
        _build(_target(kind, "http://h", auth=AUTH))
    monkeypatch.setitem(sys.modules, "boto3", None)
    with pytest.raises(ValueError, match=r"pip install 'localcore-gateway\[aws\]'"):
        _build(_target(kind, "http://h", auth=AUTH))


@KINDS
@pytest.mark.parametrize("header", ["X-Amz-Date", "x-amz-security-token", "X-Amz-Content-Sha256"])
def test_headers_set_by_signing_cannot_be_propagated(kind, header):
    metadata = {"allowed_request_headers": [header]}
    with pytest.raises(ValueError, match="is set by the target's SigV4 auth"):
        _build(_target(kind, "http://h", auth=AUTH, metadata_configuration=metadata))


def test_stdio_targets_have_no_auth():
    target = {"type": "mcp", "name": "t", "command": "python", "auth": AUTH}
    with pytest.raises(ValueError, match="`auth` requires `url`"):
        _build(target)
