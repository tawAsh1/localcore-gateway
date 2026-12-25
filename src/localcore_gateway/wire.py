"""Request checks AgentCore answers with HTTP 400, ahead of the MCP SDK.

The SDK answers them with HTTP 200, or accepts them. See
docs/aws-observed-behavior.md for what was measured.
"""

from __future__ import annotations

import json
from typing import Any

from mcp.types import INVALID_REQUEST
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class RequestCheckMiddleware:
    """Refuses malformed MCP POSTs; everything else goes through untouched."""

    def __init__(self, app: ASGIApp, path: str) -> None:
        self.app = app
        self.path = path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != self.path:
            await self.app(scope, receive, send)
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
        if isinstance(message, dict) and _is_malformed(message):
            error = {"code": INVALID_REQUEST, "message": "Invalid request - Malformed JSON-RPC request"}
            await _refusal(message, error)(scope, receive, send)
            return

        async def replay() -> Message:
            return chunks.pop(0) if chunks else await receive()

        await self.app(scope, replay, send)


def _is_malformed(message: dict[str, Any]) -> bool:
    if message.get("method") != "tools/call":
        return False
    params = message.get("params")
    return not isinstance(params, dict) or not isinstance(params.get("arguments", {}), dict)


def _refusal(message: dict[str, Any], error: dict[str, Any]) -> JSONResponse:
    request_id = message.get("id")
    if isinstance(request_id, bool) or not isinstance(request_id, (str, int)):
        request_id = None
    return JSONResponse({"jsonrpc": "2.0", "id": request_id, "error": error}, status_code=400)
