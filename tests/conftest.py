from __future__ import annotations

import json
import sys

# Pre-import so it lands in _isolate_imports' baseline snapshot: httpx lazily
# imports httpcore on the FIRST real request and maps its exceptions by class
# identity. If that first import happened inside a test, isolation would evict
# httpcore and later tests would see unmapped (re-imported) httpcore errors.
import httpcore  # noqa: F401
import pytest
from starlette.responses import PlainTextResponse

# The uvicorn-on-a-thread plumbing is the PUBLIC testing module now
# (localcore_gateway.testing); re-exported so existing test modules keep
# their `from conftest import ...` and the suite exercises the public code.
from localcore_gateway.testing import free_port, serve_asgi  # noqa: F401


def failing_calls(app, status):
    """``app``, an MCP server, except that it answers calls made for a client with an HTTP error."""

    async def wrapper(scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST":
            await app(scope, receive, send)
            return
        body, more = b"", True
        while more:
            message = await receive()
            body += message.get("body", b"")
            more = message.get("more_body", False)
        if json.loads(body).get("method") in ("tools/call", "prompts/get", "resources/read"):
            await PlainTextResponse("refused", status_code=status)(scope, receive, send)
            return
        pending = [{"type": "http.request", "body": body, "more_body": False}]

        async def replay():
            return pending.pop() if pending else await receive()

        await app(scope, replay, send)

    return wrapper


@pytest.fixture(autouse=True)
def _isolate_imports():
    """Isolate sys.modules / sys.path per test.

    The native backend loads handler code into the running process. Tests
    reuse generic module names (``h``, ``helper``) across files; without
    isolation a cached module from one test would leak into the next.
    """
    mods = set(sys.modules)
    path = list(sys.path)
    yield
    for name in set(sys.modules) - mods:
        del sys.modules[name]
    sys.path[:] = path
