"""The client's HTTP request, as targets see it, and the way back to its response.

Leaf module. :func:`current_request` is the only place targets get request
metadata from; :func:`use_request` replaces what it returns, so a layer
between client and target can change the headers without the targets knowing.

Everything here can carry secrets: never log the values.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl

import anyio
from mcp.server.lowlevel.server import request_ctx
from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol

_SCOPE_KEY = "localcore_gateway.response_headers"
_NAMES_KEY = "localcore_gateway.header_names"
_INTERCEPTED_KEY = "localcore_gateway.intercepted_headers"

# For uvicorn's `http` option. A string: the `lcgw dev` reloader pickles it.
HTTP_PROTOCOL = f"{__name__}:HeaderNamesProtocol"


class HeaderNamesProtocol(HttpToolsProtocol):
    """Notes how the client spelled header names, which ASGI lower-cases."""

    def on_message_begin(self) -> None:
        super().on_message_begin()
        self.scope[_NAMES_KEY] = {}

    def on_header(self, name: bytes, value: bytes) -> None:
        super().on_header(name, value)
        spelled = name.decode("latin-1")
        self.scope[_NAMES_KEY].setdefault(spelled.lower(), spelled)


@dataclass
class ResponseHeaders:
    """Headers to add to the gateway's HTTP response, collected during the call."""

    values: dict[str, str] = field(default_factory=dict, repr=False)
    sent: bool = False  # the response has started: additions come too late


@dataclass(frozen=True)
class RequestMetadata:
    """What targets may propagate from one client request."""

    headers: Mapping[str, str] = field(default_factory=dict, repr=False)  # lower-case names
    # Lower-case name -> the client's spelling, where the server recorded it.
    header_names: Mapping[str, str] = field(default_factory=dict)
    # Only from a REQUEST interceptor. The client's own is in `headers` and never forwarded.
    authorization: str | None = field(default=None, repr=False)
    query: tuple[tuple[str, str], ...] = field(default=(), repr=False)  # decoded, in order
    # None when nothing listens for them (no target returns response headers).
    response_headers: ResponseHeaders | None = field(default=None, repr=False)


def with_intercepted_headers(scope: Scope, headers: Mapping[str, str]) -> Scope:
    """A copy of the ASGI ``scope`` whose targets see these headers on top of the client's.

    In the scope, not a context variable: the MCP SDK runs tools in the
    session's task, which only the request itself reaches.
    """
    return {**scope, _INTERCEPTED_KEY: headers}


def request_metadata(scope: Scope) -> RequestMetadata:
    """The metadata of an HTTP request, with the headers a REQUEST interceptor set."""
    request = Request(scope)
    headers: dict[str, str] = {}
    names = dict(scope.get(_NAMES_KEY, {}))
    authorization = None
    for name, value in request.headers.items():
        # AgentCore drops client headers with an underscore in the name:
        # many servers cannot tell `x_tenant` from `x-tenant`.
        if "_" not in name:
            headers.setdefault(name, value)  # as on AWS, the first of several wins
    for name, value in scope.get(_INTERCEPTED_KEY, {}).items():
        headers[name.lower()] = value
        names[name.lower()] = name
        if name.lower() == "authorization":
            authorization = value
    query = scope.get("query_string", b"").decode("latin-1")
    return RequestMetadata(
        headers=headers,
        header_names=names,
        authorization=authorization,
        query=tuple(parse_qsl(query, keep_blank_values=True)),
        response_headers=scope.get(_SCOPE_KEY),
    )


_override: ContextVar[RequestMetadata | None] = ContextVar("lcgw_request_override", default=None)


def current_request() -> RequestMetadata | None:
    """The client request being served; None outside HTTP (`lcgw invoke`, direct calls)."""
    if (override := _override.get()) is not None:
        return override
    # Not fastmcp's get_http_request(): it falls back to the request that
    # opened the session, i.e. to somebody's older headers.
    context = request_ctx.get(None)
    request: Any = context.request if context is not None else None
    return request_metadata(request.scope) if isinstance(request, Request) else None


@contextlib.contextmanager
def use_request(metadata: RequestMetadata) -> Iterator[None]:
    """Make :func:`current_request` return ``metadata`` within the block."""
    token = _override.set(metadata)
    try:
        yield
    finally:
        _override.reset(token)


class ResponseHeadersMiddleware:
    """Adds the headers targets collected to the response of MCP POSTs.

    An SSE response starts before the tool runs, so its start is held back
    until the first body chunk: normally the result, else whatever comes
    first (a notification, or the keep-alive ping after 15 seconds).
    """

    def __init__(self, app: ASGIApp, path: str) -> None:
        self.app = app
        self.path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != self.path:
            await self.app(scope, receive, send)
            return

        collected = ResponseHeaders()
        held: Message | None = None
        lock = anyio.Lock()  # the ping and the result are sent from different tasks

        async def release() -> None:
            nonlocal held
            if held is None:
                return
            start, held = held, None
            collected.sent = True
            headers = MutableHeaders(raw=list(start["headers"]))
            for name, value in collected.values.items():
                headers.setdefault(name, value)  # the gateway's own headers win
            await send({**start, "headers": headers.raw})

        async def on_send(message: Message) -> None:
            nonlocal held
            async with lock:
                if message["type"] == "http.response.start":
                    held = message
                    return
                await release()
                await send(message)

        await self.app({**scope, _SCOPE_KEY: collected}, receive, on_send)
        await release()
