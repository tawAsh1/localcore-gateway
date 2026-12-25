"""OpenAPI gateway target: a REST API exposed as MCP tools.

AgentCore-faithful: the MCP tool name is the operation's ``operationId``
**verbatim** (operationId is required on every operation), and the spec's own
security schemes are ignored -- outbound auth is configured here (an API key
in a header/query, a bearer token, or SigV4), the AgentCore credential-provider
analog.

FastMCP's ``OpenAPIProvider`` does the heavy lifting (spec -> HTTP request
translation via its ``RequestDirector``). We reuse only that engine:

* Its tool naming slugifies/truncates the operationId, which would diverge
  from the real gateway, so we key off the raw ``route.operation_id`` instead
  and let the gateway's aggregation add the ``<target>___`` prefix uniformly.
* Its tools forward the client's HTTP headers to the API. AgentCore propagates
  only allowlisted ones, so we send the request ourselves.
"""

from __future__ import annotations

from typing import Any

import httpx
from fastmcp.exceptions import ValidationError
from fastmcp.server.providers.openapi import OpenAPIProvider

from localcore_gateway.config import (
    GatewayConfig,
    OpenAPIAuthConfig,
    OpenAPITargetConfig,
)
from localcore_gateway.propagation import Exchange, instrument
from localcore_gateway.sigv4 import build_signer
from localcore_gateway.targets.base import Target, ToolDef, ToolOutcome


class _ApiKeyAuth(httpx.Auth):
    """Injects a static API key (header or query) on every request.

    Applied by ``httpx.AsyncClient.send()`` -- which is what FastMCP's
    OpenAPITool uses -- so query-param keys work too (client default params
    would not, since the request is pre-built).
    """

    def __init__(self, where: str, name: str, value: str) -> None:
        self._where, self._name, self._value = where, name, value

    def auth_flow(self, request: httpx.Request):
        if self._where == "header":
            request.headers[self._name] = self._value
        else:
            request.url = request.url.copy_merge_params({self._name: self._value})
        yield request


def _build_auth(a: OpenAPIAuthConfig) -> httpx.Auth | None:
    """Every auth type but sigv4, which signs in the transport (see `sigv4.build_signer`)."""
    if a.type == "bearer":
        return _ApiKeyAuth("header", "Authorization", f"Bearer {a.value}")
    if a.type == "apikey":
        return _ApiKeyAuth(a.in_, a.name, a.value or "")
    return None


class _HttpError(Exception):
    """An HTTP error status. Its text is AWS's, not wrapped in an error envelope."""

    def __init__(self, response: httpx.Response) -> None:
        side = {4: "Client error: ", 5: "Server error: "}.get(response.status_code // 100, "")
        detail = f" - {response.text}" if response.text else ""
        super().__init__(f"{side}API request failed with status: {response.status_code}{detail}")


class OpenAPITarget(Target):
    def __init__(self, cfg: OpenAPITargetConfig, gw: GatewayConfig) -> None:
        self._cfg = cfg
        base_url = gw.openapi_base_url(cfg)
        self._client = instrument(
            httpx.AsyncClient(base_url=base_url, timeout=cfg.timeout_sec, auth=_build_auth(cfg.auth)),
            base_url,
            signer=build_signer(cfg, "openapi"),
        )
        # OpenAPIProvider builds all tools eagerly (synchronously) in __init__.
        # validate_output=False: this is a local emulator, not a contract
        # checker -- don't reject responses that don't match the spec schema.
        provider = OpenAPIProvider(gw.openapi_spec(cfg), client=self._client, validate_output=False)

        self._tools: dict[str, Any] = {}  # operationId -> OpenAPITool
        missing: list[str] = []
        for t in provider._tools.values():  # noqa: SLF001  # eager, pinned <3.5
            route = t._route  # noqa: SLF001  # verbatim operationId for fidelity
            op = route.operation_id
            if not op:
                missing.append(f"{route.method} {route.path}")
                continue
            if op in self._tools:
                raise ValueError(f"openapi target {cfg.name!r}: duplicate operationId {op!r}")
            self._tools[op] = t
            cfg.metadata_configuration.reject_request_headers(
                (p.name for p in route.parameters if p.location == "header"),
                f"is a parameter of operation {op!r} in the OpenAPI spec",
            )
        if missing:
            raise ValueError(
                f"openapi target {cfg.name!r}: operationId is required on every "
                f"operation (missing: {', '.join(missing)})"
            )

    @property
    def name(self) -> str:
        return self._cfg.name

    def list_tools(self) -> list[ToolDef]:
        return [
            ToolDef(
                name=op,
                description=t.description or "",
                input_schema=t.parameters,
            )
            for op, t in self._tools.items()
        ]

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> ToolOutcome:
        t = self._tools.get(tool_name)
        if t is None:
            return ToolOutcome(
                payload={
                    "errorMessage": f"unknown tool {tool_name!r} on target {self._cfg.name!r}",
                    "errorType": "ToolNotFound",
                },
                is_error=True,
            )
        try:
            with Exchange(self._cfg.metadata_configuration, self._cfg.name):
                payload = await self._request(t, arguments)
        except _HttpError as exc:
            return ToolOutcome(payload=str(exc), is_error=True)
        except Exception as exc:  # noqa: BLE001  # any failure -> tool error
            return ToolOutcome(
                payload={"errorMessage": str(exc), "errorType": type(exc).__name__},
                is_error=True,
            )
        return ToolOutcome(payload=payload, is_error=False)

    async def _request(self, tool: Any, arguments: dict[str, Any]) -> Any:
        """Call the API and return the payload; any failure raises.

        Instead of ``tool.run()``, which forwards the client's request headers
        to the API whether or not they are allowlisted.
        """
        route = tool._route  # noqa: SLF001
        try:
            request = tool._director.build(route, arguments, str(self._client.base_url))  # noqa: SLF001
        except ValidationError:
            raise
        except Exception as e:
            raise ValueError(
                f"Error building request for {route.method.upper()} {route.path}: {type(e).__name__}: {e}"
            ) from e
        for key, value in self._client.headers.items():
            request.headers.setdefault(key, value)

        try:
            response = await self._client.send(request)
        except httpx.TimeoutException as e:
            raise ValueError(f"HTTP request timed out ({type(e).__name__})") from e
        except httpx.RequestError as e:
            raise ValueError(f"Request error ({type(e).__name__}): {e!s}") from e

        if not response.is_success:
            raise _HttpError(response)
        try:
            return response.json()
        except ValueError:
            return {"content": response.text}  # AWS's form for text and empty bodies

    async def aclose(self) -> None:
        await self._client.aclose()
