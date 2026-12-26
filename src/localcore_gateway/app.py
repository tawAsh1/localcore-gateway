"""ASGI app assembly.

``build_app`` returns the FastMCP Streamable-HTTP ASGI app (mounted at the
configured path -- the same wire surface AgentCore Gateway exposes) plus a
small local admin surface outside the MCP path:

* ``POST /-/sync`` -- re-sync targets (the SynchronizeGatewayTargets analog;
  synchronous, unlike AWS's 202-and-poll API).
* ``GET /-/invocations`` -- the invocation history ring buffer (cursor-based
  polling; backs ``lcgw tail``).

The admin surface is local-only and unauthenticated by design, same stance as
the MCP endpoint itself (see SECURITY.md), and has no AWS analog (AgentCore's
control plane is a separate API). Routes are registered via FastMCP's
``custom_route`` so they ride in the same app with the same lifespan.

``asgi`` is a uvicorn ``--factory`` entrypoint used by ``lcgw dev`` for hot
reload; it reads the config path from ``$LCGW_CONFIG``.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from localcore_gateway.accept import AcceptCompatMiddleware
from localcore_gateway.config import GatewayConfig, load_config
from localcore_gateway.console import setup_logging, startup_errors
from localcore_gateway.gateway import build_gateway, sync_targets
from localcore_gateway.history import InvocationLog
from localcore_gateway.interceptors import InterceptorMiddleware, build_interceptors
from localcore_gateway.request_context import ResponseHeadersMiddleware
from localcore_gateway.wire import RequestCheckMiddleware


def _hide_query(record: logging.LogRecord) -> bool:
    """Keep the MCP endpoint's query parameters, which can be secrets, out of uvicorn's access log."""
    args = record.args
    if isinstance(args, tuple) and len(args) == 5 and isinstance(args[2], str):
        path, sep, _query = args[2].partition("?")
        if sep and not path.startswith("/-/"):
            record.args = (*args[:2], f"{path}?...", *args[3:])
    return True


def build_app(cfg: GatewayConfig) -> tuple[Any, Any, list[Any]]:
    """Return ``(asgi_app, fastmcp_server, targets)``."""
    history = InvocationLog(cfg.server.history)
    mcp, targets = build_gateway(cfg, history=history)

    @mcp.custom_route("/-/sync", methods=["POST"])
    async def _sync(request: Request) -> Response:
        body = await request.body()
        try:
            data = json.loads(body) if body else {}
        except ValueError:
            return JSONResponse({"error": "body must be JSON"}, status_code=400)
        if not isinstance(data, dict):
            return JSONResponse({"error": "body must be a JSON object"}, status_code=400)
        only = data.get("target")
        results = await sync_targets(
            mcp,
            targets,
            history,
            only=only,
            contract_checks=cfg.server.contract_checks,
            exception_level=cfg.server.exception_level,
        )
        return JSONResponse({"targets": results})

    @mcp.custom_route("/-/invocations", methods=["GET"])
    async def _invocations(request: Request) -> Response:
        try:
            since = int(request.query_params.get("since", "0"))
            raw_limit = request.query_params.get("limit")
            limit = int(raw_limit) if raw_limit is not None else None
        except ValueError:
            return JSONResponse({"error": "since/limit must be integers"}, status_code=400)
        records, next_seq = history.since(since, limit=limit)
        return JSONResponse({"invocations": records, "next": next_seq})

    # Default (stateless=false): the modern gateway wire behavior (since May
    # 2026) -- stateful MCP sessions (Mcp-Session-Id issued on initialize)
    # and SSE-streamed responses, so mid-call notifications and
    # elicitation/sampling passthrough can flow. `server.stateless: true`
    # is a gateway created without them: buffered JSON, no sessions.
    #
    # Like AWS, refuse malformed requests with HTTP 400 and serve any Accept
    # header, where the SDK alone answers 200 and 406.
    middleware = [
        Middleware(RequestCheckMiddleware, path=cfg.server.path, supported_versions=cfg.server.supported_versions),
        Middleware(AcceptCompatMiddleware, path=cfg.server.path),
    ]
    # Only when needed, since it holds back the start of SSE responses.
    response_headers = [
        name for t in cfg.targets if t.type != "mock" for name in t.metadata_configuration.allowed_response_headers
    ]
    if response_headers:
        middleware.insert(0, Middleware(ResponseHeadersMiddleware, path=cfg.server.path))
    # Outermost: interceptors see requests before any check, and responses as the client would get them.
    if cfg.interceptor_configurations:
        middleware.insert(
            0,
            Middleware(
                InterceptorMiddleware,
                path=cfg.server.path,
                interceptors=build_interceptors(cfg, history),
                response_headers=response_headers,
                exception_level=cfg.server.exception_level,
            ),
        )
    logging.getLogger("uvicorn.access").addFilter(_hide_query)
    app = mcp.http_app(
        path=cfg.server.path,
        json_response=cfg.server.stateless,
        stateless_http=cfg.server.stateless,
        middleware=middleware,
    )
    return app, mcp, targets


def asgi() -> Any:
    """uvicorn --factory entrypoint (reads $LCGW_CONFIG)."""
    cfg_path = os.environ.get("LCGW_CONFIG")
    if not cfg_path:
        raise RuntimeError("LCGW_CONFIG is not set")
    setup_logging(server=True)  # the reloader runs this in a new process
    with startup_errors("\n[dev] not serving; save the config or a handler to try again"):
        app, _, _ = build_app(load_config(cfg_path))
    return app
