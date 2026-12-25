"""Accept-header compatibility for POSTs to the MCP endpoint.

The MCP SDK answers 406 unless a POST accepts both ``application/json`` and
``text/event-stream``. AgentCore Gateway is laxer: a request that accepts
``text/event-stream`` gets an SSE stream, any other request gets one buffered
JSON response once the call completes, without the intermediate events
(gateway-mcp-streaming in the devguide).

``AcceptCompatMiddleware`` reproduces that in front of the SDK. The SDK always
sees an Accept value it likes; when the client did not ask for SSE, the SSE
response is consumed here and only the final JSON-RPC response is sent.

A server-initiated request (elicitation, sampling) cannot reach a buffered
client. It is answered on the client's behalf with a JSON-RPC error, so the
tool sees the failure at once instead of waiting for an answer that can never
come.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import anyio
from anyio.abc import TaskGroup
from mcp.types import INTERNAL_ERROR, METHOD_NOT_FOUND, ErrorData, JSONRPCError
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

_JSON = "application/json"
_SSE = "text/event-stream"
_SESSION_ID = "mcp-session-id"

# Response headers that describe the SSE stream, not the JSON body replacing it.
_STREAM_HEADERS = ("content-type", "content-length", "connection", "x-accel-buffering")
# Request headers that describe the client's body, not the refusal replacing it.
_BODY_HEADERS = ("content-length", "transfer-encoding", "content-encoding", "expect")

_LINE_END = re.compile(rb"\r\n|\r|\n")


def accepts_sse(headers: Headers) -> bool:
    """Whether the client explicitly lists ``text/event-stream``.

    Wildcards and a missing header do not count: such a client gets JSON.
    """
    for item in ",".join(headers.getlist("accept")).split(","):
        media_type, *params = (part.strip().lower() for part in item.split(";"))
        if media_type == _SSE:
            return not any(re.fullmatch(r"q\s*=\s*0(\.0*)?", p) for p in params)
    return False


class SSEParser:
    """Incremental SSE parser: feed body chunks, get the completed events' data.

    Chunks may split anywhere, including inside a CRLF or a UTF-8 sequence.
    """

    def __init__(self) -> None:
        self._partial: list[bytes] = []  # pieces of the current, unfinished line
        self._data: list[bytes] = []  # data lines of the current, unfinished event
        self._after_cr = False

    def feed(self, chunk: bytes) -> list[bytes]:
        if self._after_cr and chunk:
            # The previous chunk's trailing CR already ended the line.
            chunk = chunk.removeprefix(b"\n")
            self._after_cr = False
        if not chunk:
            return []
        self._after_cr = chunk.endswith(b"\r")

        *lines, tail = _LINE_END.split(chunk)
        if not lines:
            self._partial.append(tail)
            return []
        lines[0] = b"".join([*self._partial, lines[0]])
        self._partial = [tail]

        events = []
        for line in lines:
            if not line:
                if self._data:
                    events.append(b"\n".join(self._data))
                    self._data = []
                continue
            field, _, value = line.partition(b":")
            if field == b"data":
                self._data.append(value.removeprefix(b" "))
        return events


class AcceptCompatMiddleware:
    """Serve MCP POSTs whatever their Accept header (see the module docstring)."""

    def __init__(self, app: ASGIApp, path: str) -> None:
        self.app = app
        self.path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != self.path:
            await self.app(scope, receive, send)
            return

        streaming = accepts_sse(Headers(scope=scope))
        headers = MutableHeaders(raw=list(scope["headers"]))
        headers["accept"] = f"{_JSON}, {_SSE}"
        scope = {**scope, "headers": headers.raw}
        if streaming:
            await self.app(scope, receive, send)
        else:
            await _BufferedExchange(self.app, scope, send).run(receive)


class _BufferedExchange:
    """One POST whose SSE response, if any, is collapsed to a JSON response."""

    def __init__(self, app: ASGIApp, scope: Scope, send: Send) -> None:
        self._app = app
        self._scope = scope
        self._send = send
        self._parser = SSEParser()
        self._sse_start: Message | None = None
        self._final: bytes | None = None

    async def run(self, receive: Receive) -> None:
        error: Exception | None = None
        # Refusals run beside the app: the SDK's stream must keep draining
        # while its session takes in the refusal.
        async with anyio.create_task_group() as tg:

            async def on_send(message: Message) -> None:
                await self._on_send(message, tg)

            try:
                await self._app(self._scope, receive, on_send)
            except Exception as e:  # noqa: BLE001 - re-raised below, outside the task group's ExceptionGroup
                error = e
        if error is not None:
            raise error
        if self._sse_start is not None:
            await self._send_json(self._sse_start)

    async def _on_send(self, message: Message, tg: TaskGroup) -> None:
        if message["type"] == "http.response.start":
            content_type = Headers(raw=message["headers"]).get("content-type", "")
            if content_type.startswith(_SSE):
                self._sse_start = message
                return
        if self._sse_start is None:  # 202, errors, stateless JSON: already what the client expects
            await self._send(message)
            return
        for data in self._parser.feed(message.get("body", b"")):
            event = json.loads(data)
            if "method" not in event:
                self._final = data
            elif "id" in event:
                tg.start_soon(self._refuse, event)
            # else: a notification (progress, logging), not delivered to buffered clients

    async def _send_json(self, start: Message) -> None:
        status, body = start["status"], self._final
        if body is None:
            # The stream ended early: session deleted mid-call, server
            # shutdown, or the client is gone (then this goes nowhere).
            # Same answer as the SDK's own JSON mode.
            status = 500
            body = _error_body("server-error", INTERNAL_ERROR, "Error processing request: No response received")
        headers = MutableHeaders(raw=list(start["headers"]))
        for name in _STREAM_HEADERS:
            del headers[name]
        headers["content-type"] = _JSON
        headers["content-length"] = str(len(body))
        await self._send({"type": "http.response.start", "status": status, "headers": headers.raw})
        await self._send({"type": "http.response.body", "body": body})

    async def _refuse(self, request: dict[str, Any]) -> None:
        """Answer a server-initiated request with an error, as the client would: a POST to the session."""
        method = request["method"]
        body = _error_body(
            request["id"],
            METHOD_NOT_FOUND,
            f"{method} cannot reach the client: its request did not accept {_SSE}",
        )
        headers = MutableHeaders(raw=list(self._scope["headers"]))
        for name in _BODY_HEADERS:
            del headers[name]
        headers["content-type"] = _JSON
        headers["content-length"] = str(len(body))
        if self._sse_start is not None and (session_id := Headers(raw=self._sse_start["headers"]).get(_SESSION_ID)):
            headers[_SESSION_ID] = session_id
        pending: list[Message] = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive() -> Message:
            return pending.pop() if pending else {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] != 202:
                logger.warning("could not refuse %s for a buffered client: HTTP %s", method, message["status"])

        try:
            await self._app({**self._scope, "headers": headers.raw}, receive, send)
        except Exception:
            logger.exception("could not refuse %s for a buffered client", method)


def _error_body(request_id: str | int, code: int, message: str) -> bytes:
    error = JSONRPCError(jsonrpc="2.0", id=request_id, error=ErrorData(code=code, message=message))
    return error.model_dump_json(by_alias=True, exclude_none=True).encode()
