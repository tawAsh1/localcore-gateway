"""Request and response interceptors (AgentCore's ``interceptorConfigurations``).

The outermost layer on MCP POSTs: a Lambda function sees each request before
the gateway checks it, and each response before the client gets it. What an
interceptor makes of a request goes through all the usual checks.

Follows what was measured on AWS where that differs from its documentation;
docs/aws-observed-behavior.md says which is which. Fails closed: when an
interceptor fails, the client gets an error, never the original.

Header values, ``Authorization`` above all, stay out of log and history.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterable
from typing import Any

import anyio
from mcp.types import INTERNAL_ERROR
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from localcore_gateway.accept import STREAM_HEADERS, SSEParser
from localcore_gateway.config import GatewayConfig, InterceptionPoint, InterceptorConfig
from localcore_gateway.gateway import GENERIC_ERROR, error_text
from localcore_gateway.history import InvocationLog
from localcore_gateway.lambda_emu import make_invoker
from localcore_gateway.propagation import MCP_CONNECTION_HEADERS, invalid_header_value
from localcore_gateway.request_context import request_metadata, with_intercepted_headers

log = logging.getLogger("lcgw")

_VERSION = "1.0"
_INVALID_OUTPUT = "InterceptorException - Received invalid response from interceptor"
_NO_BODY_STATUS = (204, 304)


class _InterceptorError(Exception):
    """The function failed or returned something unusable; the message is for the client."""


def _output_problem(point: InterceptionPoint, output: Any) -> str | None:
    """Why the gateway cannot use what the function returned, or None."""
    if not isinstance(output, dict) or output.get("interceptorOutputVersion") != _VERSION:
        return _INVALID_OUTPUT
    mcp = output.get("mcp")
    if not isinstance(mcp, dict):
        return _INVALID_OUTPUT
    response = mcp.get("transformedGatewayResponse")
    for part in (mcp.get("transformedGatewayRequest"), response):
        if part is not None and not (isinstance(part, dict) and isinstance(part.get("headers") or {}, dict)):
            return _INVALID_OUTPUT
    if response is None:
        return None
    status = response.get("statusCode")
    if status is None:
        return f"{_INVALID_OUTPUT}: transformedGatewayResponse statusCode is null" if point == "REQUEST" else None
    if type(status) is not int or not 200 <= status <= 599:
        return f"{_INVALID_OUTPUT}: transformedGatewayResponse statusCode is not an HTTP status code"
    return None


def _credentials(headers: Any) -> set[str]:
    """The Authorization value in ``headers``, whole and without its scheme."""
    found = set()
    for name, value in (headers or {}).items():
        if name.lower() == "authorization" and isinstance(value, str):
            found |= {value, value.partition(" ")[2]}
    return found - {""}


def _hide(node: Any, secrets: set[str]) -> Any:
    """``node`` with every occurrence of the secrets replaced."""
    if isinstance(node, str):
        for secret in sorted(secrets, key=len, reverse=True):
            node = node.replace(secret, "***")
        return node
    if isinstance(node, list):
        return [_hide(v, secrets) for v in node]
    if isinstance(node, dict):
        return {k: _hide(v, secrets) for k, v in node.items()}
    return node


def _without_header_values(mcp: dict[str, Any]) -> dict[str, Any]:
    return {
        key: {**part, "headers": dict.fromkeys(part["headers"], "***")}
        if isinstance(part, dict) and part.get("headers")
        else part
        for key, part in mcp.items()
    }


class Interceptor:
    """One configured interceptor and the function behind it."""

    def __init__(self, cfg: InterceptorConfig, gateway_cfg: GatewayConfig, history: InvocationLog) -> None:
        self.pass_request_headers = cfg.input_configuration.pass_request_headers
        self.sees_stream_bodies = cfg.streaming_mode == "documented"
        self._history = history
        self._invoker = make_invoker(
            cfg.lambda_,
            code_roots=gateway_cfg.resolved_code_roots(cfg.lambda_),
            env_file=gateway_cfg.resolved_env_file(cfg.lambda_),
            python=gateway_cfg.resolved_python(cfg.lambda_),
        )

    async def run(self, point: InterceptionPoint, mcp: dict[str, Any], secrets: set[str]) -> dict[str, Any]:
        """Invoke the function; returns the ``mcp`` part of its output."""
        start = time.monotonic()
        try:
            result = await self._invoker.invoke({"interceptorInputVersion": _VERSION, "mcp": mcp})
        except Exception as exc:  # noqa: BLE001  # init failure, sam endpoint down
            output: Any = {"errorMessage": str(exc), "errorType": type(exc).__name__}
            failed, logs = True, []
        else:
            output, failed, logs = result.payload, result.errored, result.logs
        duration_ms = (time.monotonic() - start) * 1000

        problem = error_text(output) if failed else _output_problem(point, output)
        # An unusable output is recorded by its problem alone: there is no
        # telling where in it header values are.
        recorded: Any = problem
        if failed:
            recorded = output
        elif problem is None:
            for part in output["mcp"].values():
                secrets = secrets | _credentials(part.get("headers") if isinstance(part, dict) else None)
            recorded = _without_header_values(output["mcp"])

        name = f"{point} interceptor"
        logs = _hide(logs, secrets)
        for line in logs:
            log.info("[%s] %s", name, line)
        self._history.record(
            tool=name,
            arguments=_hide(mcp["gatewayRequest"]["body"], secrets),
            payload=_hide(recorded, secrets),
            is_error=problem is not None,
            duration_ms=duration_ms,
            logs=logs,
        )
        log.info("%s %s in %.0f ms", name, "OK" if problem is None else "ERROR", duration_ms)
        if problem is not None:
            log.warning("%s failed: %s", name, _hide(problem, secrets))
            raise _InterceptorError(problem)
        return output["mcp"]

    async def aclose(self) -> None:
        await self._invoker.aclose()


def build_interceptors(cfg: GatewayConfig, history: InvocationLog) -> dict[InterceptionPoint, Interceptor]:
    """The interceptor of each interception point; one function may serve both."""
    interceptors: dict[InterceptionPoint, Interceptor] = {}
    for ic in cfg.interceptor_configurations:
        interceptors |= dict.fromkeys(ic.interception_points, Interceptor(ic, cfg, history))
    return interceptors


class InterceptorMiddleware:
    """Runs the interceptors around every MCP POST whose body is a JSON object."""

    def __init__(
        self,
        app: ASGIApp,
        path: str,
        interceptors: dict[InterceptionPoint, Interceptor],
        response_headers: Iterable[str],
        exception_level: str,
    ) -> None:
        self.app = app
        self.path = path
        self.interceptors = interceptors
        # Lower-case name -> as allowlisted.
        self.response_headers = {n.lower(): n for n in response_headers if n.lower() not in MCP_CONNECTION_HEADERS}
        self.exception_level = exception_level

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":

            async def close_first(message: Message) -> None:
                # Before the message, not after the app: the server exits once it has it.
                if message["type"].startswith("lifespan.shutdown."):
                    for interceptor in set(self.interceptors.values()):
                        await interceptor.aclose()
                await send(message)

            await self.app(scope, receive, close_first)
            return
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != self.path:
            await self.app(scope, receive, send)
            return

        raw, more = b"", True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client left before it had sent everything
            raw += message.get("body", b"")
            more = message.get("more_body", False)
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        if not isinstance(body, dict):  # also a batch or scalar: refused by the MCP SDK
            await self.app(scope, _replay(raw, receive), send)
            return
        await _Exchange(self, scope, raw, body, send).run(receive)


def _replay(body: bytes, receive: Receive) -> Receive:
    pending: list[Message] = [{"type": "http.request", "body": body, "more_body": False}]

    async def replay() -> Message:
        return pending.pop() if pending else await receive()

    return replay


class _Exchange:
    """One request and its response on their way through the interceptors."""

    def __init__(self, mw: InterceptorMiddleware, scope: Scope, raw: bytes, body: dict[str, Any], send: Send) -> None:
        self._mw, self._scope, self._body, self._send = mw, scope, body, send
        client = request_metadata(scope)
        self._headers = {client.header_names.get(n, n): v for n, v in client.headers.items()}
        self._secrets = _credentials(client.headers)
        self._raw = raw
        self._method = body.get("method")  # as the gateway handles it

        self._lock = anyio.Lock()  # an SSE response's events and pings come from different tasks
        self._start: Message | None = None  # held back: the interceptor may change it
        self._buffer = b""
        self._parser: SSEParser | None = None  # set for an SSE response
        self._streaming = False  # the start of an SSE response has gone out
        self._saw_event = False  # the interceptor ran for this stream
        self._done = False

    async def run(self, receive: Receive) -> None:
        scope, raw = self._scope, self._raw
        if "REQUEST" in self._mw.interceptors:
            try:
                output = await self._intercept("REQUEST", None)
            except _InterceptorError as exc:
                await self._fail(exc, "REQUEST")
                return
            response = output.get("transformedGatewayResponse")
            if response is not None:
                headers = MutableHeaders()
                self._add_headers(headers, response)
                body = response.get("body")
                await self._respond(response["statusCode"], headers, json.dumps({} if body is None else body).encode())
                return
            request = output.get("transformedGatewayRequest") or {}
            scope = with_intercepted_headers(scope, self._request_headers(request))
            if request.get("body") is not None:
                raw = json.dumps(request["body"]).encode()
                self._method = request["body"].get("method") if isinstance(request["body"], dict) else None
                headers = MutableHeaders(raw=list(scope["headers"]))
                headers["content-length"] = str(len(raw))
                del headers["transfer-encoding"]
                scope = {**scope, "headers": headers.raw}

        replay = _replay(raw, receive)
        if "RESPONSE" not in self._mw.interceptors:
            await self._mw.app(scope, replay, self._send)
            return
        await self._mw.app(scope, replay, self._on_send)
        if self._start is not None and not self._done and not self._streaming:
            # A stream without a single event (session deleted mid-call): nothing to intercept.
            await self._send(self._start)
            await self._send({"type": "http.response.body", "body": b""})

    # --- running the function ---

    async def _intercept(self, point: InterceptionPoint, response: dict[str, Any] | None) -> dict[str, Any]:
        interceptor = self._mw.interceptors[point]
        request = {"path": self._scope["path"], "httpMethod": self._scope["method"], "body": self._body}
        if interceptor.pass_request_headers:
            request["headers"] = self._headers
        event = {
            "rawGatewayRequest": {"body": self._raw.decode("utf-8", errors="replace")},
            "gatewayRequest": request,
            "gatewayResponse": response,
        }
        return await interceptor.run(point, event, self._secrets)

    async def _respond(self, status: int, headers: MutableHeaders, body: bytes) -> None:
        """Send a complete JSON response, through the RESPONSE interceptor if there is one."""
        self._done = True
        if "RESPONSE" in self._mw.interceptors:
            try:
                parsed = json.loads(body) if body else None
            except ValueError:
                parsed = body.decode("utf-8", errors="replace")
            response = {
                "headers": self._visible_headers(headers),
                "body": parsed,
                "statusCode": status,
                "isStreamingResponse": False,
            }
            try:
                output = await self._intercept("RESPONSE", response)
            except _InterceptorError as exc:
                await self._fail(exc, "RESPONSE")
                return
            transformed = output.get("transformedGatewayResponse") or {}
            new_body = transformed.get("body")
            if new_body is None:
                if body:
                    log.warning(
                        "RESPONSE interceptor returned no transformedGatewayResponse.body for %s: as on AWS, the "
                        "client gets {} and the original response is lost",
                        self._method,
                    )
                new_body = {}
            status = transformed.get("statusCode") or status
            self._add_headers(headers, transformed)
            body = json.dumps(new_body).encode()
        await self._send_json(status, headers, body)

    async def _send_json(self, status: int, headers: MutableHeaders, body: bytes) -> None:
        if status in _NO_BODY_STATUS:
            body = b""
        for name in STREAM_HEADERS:
            del headers[name]
        headers["content-type"] = "application/json"
        headers["content-length"] = str(len(body))
        await self._send({"type": "http.response.start", "status": status, "headers": headers.raw})
        await self._send({"type": "http.response.body", "body": body})

    def _failure(self, exc: _InterceptorError, point: InterceptionPoint) -> dict[str, Any]:
        """The JSON-RPC answer to the client when an interceptor failed."""
        debug = self._mw.exception_level == "DEBUG"
        block = {"type": "text", "text": str(exc) if debug else GENERIC_ERROR}
        request_id = self._body.get("id")
        if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
            request_id = 0
        answer: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if point == "RESPONSE" and self._method == "tools/list":
            answer["error"] = {"code": INTERNAL_ERROR, "message": block["text"]}
        else:
            answer["result"] = {"content": [block], "isError": True} | ({"_meta": {"debug": block}} if debug else {})
        return answer

    async def _fail(self, exc: _InterceptorError, point: InterceptionPoint) -> None:
        self._done = True
        await self._send_json(500, MutableHeaders(), json.dumps(self._failure(exc, point)).encode())

    # --- the gateway's response, when there is a RESPONSE interceptor ---

    async def _on_send(self, message: Message) -> None:
        async with self._lock:
            if self._done:
                return
            if message["type"] == "http.response.start":
                self._start = message
                if Headers(raw=message["headers"]).get("content-type", "").startswith("text/event-stream"):
                    self._parser = SSEParser()
                return
            chunk, more = message.get("body", b""), message.get("more_body", False)
            if self._parser is None:
                self._buffer += chunk
                if not more:
                    await self._respond(self._start["status"], self._start_headers(), self._buffer)
                return

            events = self._parser.feed(chunk)
            for data in events:
                await self._on_event(data)
                if self._done:
                    return
            if self._streaming and (not more or (not events and chunk.startswith(b":"))):  # the end, or a ping
                await self._send({"type": "http.response.body", "body": chunk if more else b"", "more_body": more})

    def _start_headers(self) -> MutableHeaders:
        return MutableHeaders(raw=list(self._start["headers"]))

    async def _on_event(self, data: bytes) -> None:
        """One event of an SSE response.

        AWS streams only tool calls, and answers as JSON when they fail. An
        answer that comes first is therefore intercepted like any JSON
        response unless it is a tool's result.
        """
        event = json.loads(data)
        is_answer = "method" not in event
        failed = "error" in event or (event.get("result") or {}).get("isError")
        if is_answer and not self._streaming and (self._method != "tools/call" or failed):
            await self._respond(self._start["status"], self._start_headers(), data)
            return
        if self._mw.interceptors["RESPONSE"].sees_stream_bodies:
            # As documented: every message but notifications, with its body.
            runs = with_body = "id" in event
        else:
            # As measured: the first event, whatever it is, without its body, and an answer after it with its body.
            with_body = is_answer and self._streaming
            runs = with_body or not self._streaming
        if runs:
            await self._intercept_event(event, data, with_body)
        else:
            await self._send_event(data)

    async def _intercept_event(self, event: dict[str, Any], data: bytes, with_body: bool) -> None:
        documented = self._mw.interceptors["RESPONSE"].sees_stream_bodies
        status = self._start["status"]
        headers = self._start_headers()
        response: dict[str, Any] = {"isStreamingResponse": True}
        if not (documented and self._saw_event):
            response |= {"headers": self._visible_headers(headers), "statusCode": status}
        self._saw_event = True
        if with_body:
            response["body"] = event
        try:
            output = await self._intercept("RESPONSE", response)
        except _InterceptorError as exc:
            if not self._streaming:
                await self._fail(exc, "RESPONSE")
                return
            # Too late for HTTP 500: the failure ends the stream as the answer to the request.
            await self._send_event(json.dumps(self._failure(exc, "RESPONSE")).encode())
            await self._send({"type": "http.response.body", "body": b""})
            self._done = True
            return

        transformed = output.get("transformedGatewayResponse") or {}
        new_status = transformed.get("statusCode") or status
        if not self._streaming:
            self._add_headers(headers, transformed)
            self._start = {**self._start, "status": new_status, "headers": headers.raw}
        elif new_status != status:
            log.warning("RESPONSE interceptor returned statusCode %s after the stream had started: ignored", new_status)
        body = transformed.get("body")
        if with_body:
            if body is None and not documented:
                log.warning(
                    "RESPONSE interceptor returned no transformedGatewayResponse.body for a streamed %s: as on AWS, "
                    "the client gets {} and the original answer is lost",
                    self._method,
                )
                body = {}
            if body is not None:
                data = json.dumps(body).encode()
        elif body is not None:
            log.warning(
                "RESPONSE interceptor returned a body for the first event of a streamed %s: ignored, as AWS was "
                "measured to do; the client gets the original (see `streaming_mode` in docs/configuration.md)",
                self._method,
            )
        await self._send_event(data)

    async def _send_event(self, data: bytes) -> None:
        if not self._streaming:
            self._streaming = True
            await self._send(self._start)
        chunk = b"event: message\r\ndata: " + data + b"\r\n\r\n"
        await self._send({"type": "http.response.body", "body": chunk, "more_body": True})

    # --- headers ---

    @staticmethod
    def _request_headers(request: dict[str, Any]) -> dict[str, str]:
        """The headers a REQUEST interceptor returned; which of them a target gets is up to its allowlist."""
        headers = {n: v for n, v in (request.get("headers") or {}).items() if isinstance(v, str)}
        if dropped := (request.get("headers") or {}).keys() - headers.keys():
            log.warning("REQUEST interceptor returned header(s) without a string value: %s", ", ".join(sorted(dropped)))
        return headers

    def _visible_headers(self, headers: MutableHeaders) -> dict[str, str]:
        """The response headers AWS shows to interceptors: the session ID and allowlisted ones."""
        names = {"mcp-session-id": "Mcp-Session-Id", **self._mw.response_headers}
        return {spelled: headers[name] for name, spelled in names.items() if name in headers}

    def _add_headers(self, headers: MutableHeaders, transformed: dict[str, Any]) -> None:
        """Put the headers an interceptor returned on the response, as far as they are allowlisted."""
        dropped = []
        for name, value in (transformed.get("headers") or {}).items():
            if name.lower() in self._mw.response_headers and isinstance(value, str) and not invalid_header_value(value):
                headers[name] = value
            elif headers.get(name) != value and name.lower() != "content-type":  # it is JSON anyway
                dropped.append(name)
        if dropped:
            log.warning(
                "interceptor response header(s) %s not sent: not in any target's allowed_response_headers, or invalid",
                ", ".join(sorted(dropped)),
            )
