"""Header and query parameter propagation (AgentCore's ``metadataConfiguration``).

An :class:`Exchange` is what ONE call propagates: the allowlisted part of the
client's request, resolved up front, and the way back for response headers.
Lambda targets read it directly. HTTP targets make it active for the duration
of the call, and the transport installed by :func:`instrument` applies it.

That happens in the transport, below everything httpx logs or puts in an
exception, so propagated values cannot reach logs or the invocation history.

Everything here can carry secrets: log names, never values.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar, Token
from typing import Any, Self
from urllib.parse import quote

import httpx

from localcore_gateway.config import MetadataConfiguration
from localcore_gateway.request_context import current_request

log = logging.getLogger("lcgw")

_MAX_VALUE_LENGTH = 4096

# These belong to one MCP connection. The client's connection ends at the
# gateway, which has its own to the upstream.
MCP_CONNECTION_HEADERS = frozenset({"mcp-session-id", "mcp-protocol-version", "last-event-id"})


def invalid_header_value(value: str) -> str | None:
    """Why AgentCore does not allow this header value, or None."""
    if len(value) > _MAX_VALUE_LENGTH:
        return "is longer than 4 KB"
    if not all(" " <= c <= "~" for c in value):
        return "contains characters other than printable ASCII"
    return None


class Exchange:
    """What one call propagates. Create it in the caller's context."""

    def __init__(self, cfg: MetadataConfiguration, target: str) -> None:
        self._target = target
        self._response_names = [n for n in cfg.allowed_response_headers if n.lower() not in MCP_CONNECTION_HEADERS]
        self._token: Token[Exchange | None] | None = None
        self.headers: dict[str, str] = {}  # names as the client spelled them
        # From a REQUEST interceptor. Needs no allowlisting, and replaces the target's own auth.
        self.authorization: str | None = None
        self.query: list[tuple[str, str]] = []

        request = current_request()
        self._sink = request.response_headers if request is not None else None
        if request is None:
            return
        for name in cfg.allowed_request_headers:
            value = request.headers.get(name.lower())
            if value is not None and self._valid(name, value, "request"):
                self.headers[request.header_names.get(name.lower(), name)] = value
        value = request.authorization
        if value is not None and self._valid("Authorization", value, "request"):
            self.authorization = value
        # Of parameters that differ only in case or not at all, the first wins.
        allowed = {n.lower() for n in cfg.allowed_query_parameters}
        for name, value in request.query:
            if name.lower() in allowed:
                allowed.remove(name.lower())
                self.query.append((name, value))

    def _valid(self, name: str, value: str, kind: str) -> bool:
        reason = invalid_header_value(value)
        if reason is not None:
            log.warning("target %r: %s header %r not propagated: its value %s", self._target, kind, name, reason)
        return reason is None

    def client_context(self, encoding: str) -> dict[str, Any]:
        """The Lambda ``client_context.custom`` entries; only the non-empty ones."""
        headers = self.headers
        if self.authorization is not None:
            headers = {**headers, "Authorization": self.authorization}
        fields = {
            "bedrockAgentCorePropagatedHeaders": headers,
            "bedrockAgentCorePropagatedQueryParameters": dict(self.query),
        }
        return {
            key: json.dumps(value, separators=(",", ":")) if encoding == "JSON_STRING" else dict(value)
            for key, value in fields.items()
            if value
        }

    def apply(self, request: httpx.Request, skip: frozenset[str] = frozenset()) -> httpx.Request:
        """A copy of ``request`` with the propagated values added.

        What the request already has (arguments, static headers, outbound
        auth) is never overridden, except by an interceptor's Authorization.
        """
        headers = request.headers.copy()
        for name, value in self.headers.items():
            if name not in headers and name.lower() not in skip:
                headers[name] = value
        if self.authorization is not None:
            headers["authorization"] = self.authorization

        url = request.url
        present = {k.lower() for k in url.params}
        # Appended by hand: the existing query stays as it is, and the strict
        # percent-encoding is the one SigV4 is computed over.
        added = [f"{k}={quote(v, safe='-._~')}" for k, v in self.query if k.lower() not in present]
        if added:
            url = url.copy_with(query="&".join([url.query.decode(), *added] if url.query else added).encode())
        return httpx.Request(request.method, url, headers=headers, stream=request.stream, extensions=request.extensions)

    def collect(self, headers: httpx.Headers) -> None:
        """Pass the allowlisted headers of a target's response on to the client."""
        if self._sink is None:
            return
        found = {n: headers[n] for n in self._response_names if n in headers}
        if found and self._sink.sent:
            log.warning(
                "target %r: response header(s) %s not propagated: the response to the client had already started",
                self._target,
                ", ".join(found),
            )
            return
        for name, value in found.items():
            if self._valid(name, value, "response"):
                self._sink.values[name.lower()] = value

    def __enter__(self) -> Self:
        self._token = _active.set(self)
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._token is not None:
            _active.reset(self._token)
            self._token = None


_active: ContextVar[Exchange | None] = ContextVar("lcgw_exchange", default=None)


def active_exchange() -> Exchange | None:
    """The exchange of the call running in this context."""
    return _active.get()


Adapt = Callable[[httpx.Request, httpx.Response], Awaitable[httpx.Response]]


class _Transport(httpx.AsyncBaseTransport):
    """Applies the exchange, then signs, on requests to the target's own origin."""

    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        origin: tuple[str, str, int | None],
        find: Callable[[httpx.Request], Exchange | None],
        signer: httpx.Auth | None,
        skip: frozenset[str],
        adapt: Adapt | None,
    ) -> None:
        self._inner, self._origin, self._find, self._signer, self._skip = inner, origin, find, signer, skip
        self._adapt = adapt

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if _origin(request.url) != self._origin:  # redirected elsewhere
            return await self._inner.handle_async_request(request)
        sent = request  # the client's own: its body can still be read
        exchange = self._find(request)
        if exchange is not None:
            request = exchange.apply(request, self._skip)
        # Signing would replace an interceptor's Authorization, which wins on AWS.
        if self._signer is not None and (exchange is None or exchange.authorization is None):
            await request.aread()  # the signature covers the body
            request = next(self._signer.auth_flow(request))
        response = await self._inner.handle_async_request(request)
        if exchange is not None:
            exchange.collect(response.headers)
            if exchange.headers or exchange.query or exchange.authorization is not None:
                # Set for this caller: the shared client must not send it with other callers' requests.
                response.headers.pop("set-cookie", None)
        return response if self._adapt is None else await self._adapt(sent, response)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host, url.port


def instrument(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    find: Callable[[httpx.Request], Exchange | None] = lambda _request: active_exchange(),
    signer: httpx.Auth | None = None,
    skip: frozenset[str] = frozenset(),
    adapt: Adapt | None = None,
) -> httpx.AsyncClient:
    """Make ``client`` propagate the exchange ``find`` returns for each request.

    ``signer`` signs the request as sent, propagated values included; as the
    client's own ``auth`` it would run too early. ``adapt`` may replace the
    response the client gets to see.
    """
    origin = _origin(httpx.URL(base_url))

    def wrap(inner: httpx.AsyncBaseTransport) -> httpx.AsyncBaseTransport:
        return _Transport(inner, origin, find, signer, skip, adapt)

    # Wrapped in place: passing `transport=` to the client instead would make
    # httpx ignore the proxy environment variables.
    client._transport = wrap(client._transport)  # noqa: SLF001
    client._mounts = {p: t if t is None else wrap(t) for p, t in client._mounts.items()}  # noqa: SLF001
    return client
