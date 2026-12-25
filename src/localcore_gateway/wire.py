"""Request checks AgentCore answers with HTTP 400, ahead of the MCP SDK.

The SDK answers them differently, or accepts them. With
``server.supported_versions`` this is also where the protocol version is
negotiated, since the SDK's own list of versions is fixed. See
docs/aws-observed-behavior.md for what was measured.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from mcp.types import DEFAULT_NEGOTIATED_VERSION, INVALID_REQUEST
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class RequestCheckMiddleware:
    """Refuses malformed MCP requests and, if told the supported versions, those in any other.

    Everything else goes through untouched, except that an ``initialize`` for
    an unsupported version becomes one for the newest supported version.
    """

    def __init__(self, app: ASGIApp, path: str, supported_versions: Sequence[str] | None = None) -> None:
        self.app = app
        self.path = path
        self.supported_versions = sorted(set(supported_versions or ()))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] != self.path:
            await self.app(scope, receive, send)
            return
        if scope["method"] != "POST":
            error = self._version_error(scope) if scope["method"] in ("GET", "DELETE") else None
            await (_refusal(None, error) if error else self.app)(scope, receive, send)
            return

        chunks: list[Message] = []
        while True:
            chunks.append(await receive())
            if chunks[-1]["type"] != "http.request" or not chunks[-1].get("more_body", False):
                break
        try:
            message = json.loads(b"".join(c.get("body", b"") for c in chunks))
        except ValueError:
            message = None  # the SDK reports it
        error = None
        if isinstance(message, dict) and message.get("method") == "initialize":
            if self._negotiate(message):
                body = json.dumps(message).encode()
                chunks = [{"type": "http.request", "body": body, "more_body": False}]
                headers = MutableHeaders(raw=list(scope["headers"]))
                headers["content-length"] = str(len(body))
                scope = {**scope, "headers": headers.raw}
        else:
            error = self._version_error(scope)
        if error is None and isinstance(message, dict) and _is_malformed(message):
            error = {"code": INVALID_REQUEST, "message": "Invalid request - Malformed JSON-RPC request"}
        if error is not None:
            await _refusal(message, error)(scope, receive, send)
            return

        async def replay() -> Message:
            return chunks.pop(0) if chunks else await receive()

        await self.app(scope, replay, send)

    def _negotiate(self, message: dict[str, Any]) -> bool:
        """Replace an unsupported version in an ``initialize``; the SDK then answers with the new one."""
        params = message.get("params")
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        if not self.supported_versions or not isinstance(requested, str) or requested in self.supported_versions:
            return False
        params["protocolVersion"] = self.supported_versions[-1]
        return True

    def _version_error(self, scope: Scope) -> dict[str, Any] | None:
        requested = Headers(scope=scope).get("mcp-protocol-version", DEFAULT_NEGOTIATED_VERSION)
        if not self.supported_versions or requested in self.supported_versions:
            return None
        return {
            "code": INVALID_REQUEST,
            "message": f"Unsupported protocol version: {requested}",
            "data": {"requested": requested, "supported": self.supported_versions},
        }


def _is_malformed(message: dict[str, Any]) -> bool:
    if message.get("method") != "tools/call":
        return False
    params = message.get("params")
    return not isinstance(params, dict) or not isinstance(params.get("arguments", {}), dict)


def _refusal(message: Any, error: dict[str, Any]) -> JSONResponse:
    request_id = message.get("id") if isinstance(message, dict) else None
    if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
        request_id = None
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "error": error}, status_code=400)
