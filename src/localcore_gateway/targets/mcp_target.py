"""MCP-passthrough gateway target: another MCP server's catalog, proxied.

AgentCore-faithful: real AgentCore Gateway MCP targets connect to the
upstream server over streamable HTTP and index its whole catalog -- tools
(``tools/list``), prompts (``prompts/list``), and resources
(``resources/list`` + ``resources/templates/list``). Remote tool and prompt
names are used **verbatim** here -- the gateway adds the ``<target>___``
prefix uniformly, matching AWS's documented convention for both (see
gateway-using-mcp-prompts-get in the devguide). Resource URIs are exposed
**as-is** (AWS: "The original URI from the MCP server is returned as-is");
when several targets expose the same URI, ``resource_priority`` decides who
serves it (the AgentCore ``resourcePriority`` analog). Outbound auth is
configured here, the AgentCore credential-provider analog, with the same
shape as OpenAPI targets.

The stdio ``command`` mode is a local-only convenience (point the gateway at
a local MCP server you're developing, without standing up an HTTP listener
for it first); it has no AWS analog. Its subprocess does NOT inherit the
gateway's full environment -- the MCP SDK spawns it with a safe default
subset (HOME, PATH, SHELL, TERM, USER, LOGNAME on POSIX) plus the configured
``env_file`` / ``env``; ``command`` resolves like ``lambda.python`` (PATH
command, or a config-dir-relative path with symlinks not followed), while
``args`` are opaque -- script paths in them are resolved by the child,
relative to its ``cwd`` (default: the config file's directory).

FastMCP's own ``Client`` is the upstream connection: we reuse it as-is rather
than re-implementing MCP client logic (same "don't hand-roll the protocol"
stance as the rest of this project). Discovery happens eagerly in
``__init__`` (matching ``OpenAPITarget``): connect briefly, fetch the
catalog, disconnect -- prompts/resources only when the upstream advertises
the capability (and "method not found" from servers that advertise but don't
implement is tolerated). Invocation -- tools, ``prompts/get``, and
``resources/read`` alike -- forwards live over one persistent ``Client``
session, opened lazily on the first call and re-opened if the upstream
session died (``Client.is_connected()`` goes false once its background
session task unwinds -- upstream restart, dropped connection).

Tool results travel on verbatim (every content block, ``structuredContent``,
``_meta``, ``isError``), as does the descriptive tool metadata (``title``,
``annotations``, ``icons``, ``_meta``).

Mid-call passthrough, matching the real gateway (see gateway-mcp-progress /
-logging / -elicitation / -sampling in the devguide): upstream progress and
logging notifications re-emit to the calling client as they arrive, and
upstream elicitation (form mode) and sampling requests are relayed to OUR
caller, the answer travelling back down. An upstream that instead fails the
call with a URL elicitation (JSON-RPC error -32042) has that error forwarded,
in any serving mode. The mid-call flows only stream in the default
session/SSE serving mode (``server.stateless: false``); elicitation/sampling
are rejected in stateless mode, and outside a gateway request (``lcgw
invoke``, direct target calls) notifications are dropped silently.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from typing import Any, cast

import httpx
from fastmcp import Client
from fastmcp.client.elicitation import ElicitResult
from fastmcp.client.transports import ClientTransport, StdioTransport, StreamableHttpTransport
from fastmcp.server.dependencies import get_context
from mcp import ClientSession
from mcp.server.lowlevel.server import request_ctx
from mcp.shared._httpx_utils import create_mcp_http_client
from mcp.shared.exceptions import McpError
from mcp.types import (
    CONNECTION_CLOSED,
    INTERNAL_ERROR,
    METHOD_NOT_FOUND,
    URL_ELICITATION_REQUIRED,
    ElicitRequestFormParams,
    ElicitRequestURLParams,
    ErrorData,
    JSONRPCError,
    JSONRPCMessage,
)
from pydantic import ValidationError

from localcore_gateway.config import GatewayConfig, MCPTargetConfig
from localcore_gateway.propagation import MCP_CONNECTION_HEADERS, Exchange, active_exchange, instrument
from localcore_gateway.sigv4 import build_signer
from localcore_gateway.targets.base import PromptDef, ResourceDef, Target, ToolDef, ToolOutcome

# Same outbound-auth semantics as OpenAPI targets (bearer / API key in a
# header or query param / SigV4): applied per request by the HTTP transport's
# underlying httpx client, so query-param keys work too and SigV4 covers the
# whole session (initialize, notifications, the GET stream, DELETE).
from localcore_gateway.targets.openapi_target import _build_auth


@dataclass(frozen=True, eq=False)
class _Caller:
    """The client request a call_tool serves, usable from another task.

    fastmcp's Context looks up its session and request id in a context
    variable. The upstream session's task, which runs the upstream handlers,
    keeps the value from when it was started: the request that opened the
    session, not the one being served.
    """

    context: Any
    request: Any

    @contextlib.contextmanager
    def active(self) -> Iterator[Any]:
        """The Context, bound to this caller's request within the block."""
        token = request_ctx.set(self.request)
        try:
            yield self.context
        finally:
            request_ctx.reset(token)


def _run_sync(coro: Any) -> Any:
    """Run an async coroutine from sync code, whether or not a loop is running.

    ``__init__`` runs eagerly (matching ``OpenAPITarget``), which may happen
    before the ASGI event loop starts (plain sync context: ``asyncio.run``
    works fine) or inside one that's already running (e.g. pytest-asyncio
    tests construct targets from an async test function). ``asyncio.run``
    raises RuntimeError in the latter case, so fall back to a fresh thread
    running its own event loop.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _tolerate_unimplemented(coro: Any) -> list[Any]:
    """The listing, or [] from a server that advertises a capability it
    doesn't implement (capability flags are advisory)."""
    try:
        return await coro
    except McpError as exc:
        if exc.error.code == METHOD_NOT_FOUND:
            return []
        raise


def _first_url_elicitation(error: ErrorData) -> ElicitRequestURLParams | None:
    """The URL elicitation a -32042 error asks for; None for anything else.

    AWS forwards only the first one, reduced to its URL, elicitation ID and
    message. Malformed entries are skipped: without a URL there is nothing
    for the client to act on.
    """
    if error.code != URL_ELICITATION_REQUIRED or not isinstance(error.data, dict):
        return None
    entries = error.data.get("elicitations")
    for entry in entries if isinstance(entries, list) else []:
        try:
            e = ElicitRequestURLParams.model_validate(entry)
        except ValidationError:
            continue
        return ElicitRequestURLParams(message=e.message, url=e.url, elicitationId=e.elicitationId)
    return None


def _http_refusal(status: int, body: str) -> str:
    """AWS's text for an HTTP error status, that of its Java client."""
    if status in (401, 403):
        return "Authorization error when sending message"
    event = f"AggregateResponseEvent[responseInfo=ResponseInfo{{statusCode={status}, version=HTTP_1_1}}, data={body}\n]"
    if status in (400, 404):
        reason = "Bad Request" if status == 400 else "Server Not Found"
        return f"{reason}. Status code:{status}, response-event:{event}"
    return f"Failed to send message: {event}"


# McpErrors the MCP SDK's client makes up itself: request timeout, dropped
# connection, HTTP 404 ("Session terminated"; the positive number is the SDK's).
_CLIENT_SIDE_ERRORS = frozenset({408, CONNECTION_CLOSED, 32600})


class UpstreamError(McpError):
    """The upstream refused a prompts/get or resources/read: an answer, not a gateway failure."""


def _refusal(exc: BaseException) -> ErrorData | None:
    """The upstream's own answer behind a failed request; None if there was none."""
    if isinstance(exc, McpError):
        return None if exc.error.code in _CLIENT_SIDE_ERRORS else exc.error
    if isinstance(exc, ValidationError):
        problems = [e for e in exc.errors() if "content" in e["loc"]]
        if problems:
            where = ".".join(map(str, problems[0]["loc"]))
            message = f"Could not resolve subtype of McpSchema$Content: {where}: {problems[0]['msg']}"
            return ErrorData(code=INTERNAL_ERROR, message=message)
    # Refused while connecting. Answers to calls never get this far, see `_answer`.
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, httpx.HTTPStatusError) and cause.response.status_code in (401, 403):
            return ErrorData(code=INTERNAL_ERROR, message=_http_refusal(cause.response.status_code, ""))
        cause = cause.__cause__
    return None


# The requests made on behalf of one client request. All others (initialize,
# discovery, notifications) serve every client of the shared session.
_CALLS = frozenset({"tools/call", "prompts/get", "resources/read"})


def _call_id(request: httpx.Request) -> Any | None:
    """The JSON-RPC ID if ``request`` is a call made on behalf of one client request."""
    if request.method != "POST":
        return None
    message = json.loads(request.content)
    # Our answers to upstream requests carry the upstream's IDs, not ours.
    return message.get("id") if message.get("method") in _CALLS else None


class _AnsweredStream(httpx.AsyncByteStream):
    """An SSE body followed by ``error``, for a stream that ends without an answer.

    After an answer the MCP SDK stops reading, so it never sees the error. If
    the events had IDs it resumes the stream, so nothing is added.
    """

    def __init__(self, inner: httpx.AsyncByteStream, error: bytes) -> None:
        self._inner, self._error = inner, error

    async def __aiter__(self) -> AsyncIterator[bytes]:
        resumable, tail = False, b"\n"
        async for chunk in self._inner:
            resumable = resumable or b"\nid:" in tail + chunk
            tail = (tail + chunk)[-3:]
            yield chunk
        if not resumable:
            yield b"\n\nevent: message\ndata: " + self._error + b"\n\n"

    async def aclose(self) -> None:
        await self._inner.aclose()


class PropagatingHttpTransport(StreamableHttpTransport):
    """Streamable HTTP that sends each call with its own caller's propagated values.

    Concurrent callers share the session, and the MCP SDK does the HTTP
    exchange in the session's task, where the caller's context is not
    visible. The JSON-RPC request ID, unique within the session, connects the
    two: noted here when the caller's request is issued, looked up when that
    very message is POSTed.

    It also gives calls an answer where the SDK's client would drop the
    session (HTTP errors) or wait for the timeout (unreadable answers).
    """

    session_lost = False  # the upstream refused a call in a way that can mean it forgot the session

    def __init__(
        self,
        url: str,
        headers: dict[str, str],
        auth: httpx.Auth | None = None,
        signer: httpx.Auth | None = None,
    ) -> None:
        super().__init__(url, headers=headers, auth=auth, httpx_client_factory=self._make_client)
        self._signer = signer
        self._in_flight: dict[Any, Exchange] = {}

    def _make_client(
        self,
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
        **_kwargs: Any,  # follow_redirects: already the default of create_mcp_http_client
    ) -> httpx.AsyncClient:
        return instrument(
            create_mcp_http_client(headers=headers, timeout=timeout, auth=auth),
            self.url,
            find=self._find,
            signer=self._signer,
            skip=MCP_CONNECTION_HEADERS,
            adapt=self._answer,
        )

    async def _answer(self, request: httpx.Request, response: httpx.Response) -> httpx.Response:
        """The upstream's response, or a JSON-RPC error if the SDK's client could not use it."""
        call_id = _call_id(request)
        if call_id is None or response.is_redirect:
            return response

        def error(message: str) -> bytes:
            failure = ErrorData(code=INTERNAL_ERROR, message=message)
            return JSONRPCError(jsonrpc="2.0", id=call_id, error=failure).model_dump_json(exclude_none=True).encode()

        media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if response.is_error:
            await response.aread()
            self.session_lost |= response.status_code in (400, 404) and "mcp-session-id" in request.headers
            body = error(_http_refusal(response.status_code, response.text))
        elif media_type == "text/event-stream":
            if "content-encoding" not in response.headers:
                response.stream = _AnsweredStream(
                    cast("httpx.AsyncByteStream", response.stream), error("the event stream ended without an answer")
                )
            return response
        elif media_type != "application/json":
            await response.aclose()
            body = error(f"Unknown media type returned: {media_type}")
        else:
            try:
                JSONRPCMessage.model_validate_json(await response.aread())
            except ValidationError:
                body = error("the answer is not a JSON-RPC message")
            else:
                return response
        return httpx.Response(200, headers={"content-type": "application/json"}, content=body, request=request)

    def _find(self, request: httpx.Request) -> Exchange | None:
        return self._in_flight.get(_call_id(request)) if self._in_flight else None

    @contextlib.asynccontextmanager
    async def connect_session(self, **session_kwargs: Any) -> AsyncIterator[ClientSession]:
        async with super().connect_session(**session_kwargs) as session:
            send = session.send_request

            async def send_request(request: Any, *args: Any, **kwargs: Any) -> Any:
                exchange = active_exchange()
                if exchange is None or request.root.method not in _CALLS:
                    return await send(request, *args, **kwargs)
                request_id = session._request_id  # noqa: SLF001  # the ID `send` takes, before it first suspends
                self._in_flight[request_id] = exchange
                try:
                    return await send(request, *args, **kwargs)
                finally:
                    del self._in_flight[request_id]

            session.send_request = send_request
            yield session


@dataclass
class _Catalog:
    """One upstream discovery pass: everything the gateway indexes."""

    tools: list[ToolDef]
    prompts: list[PromptDef] = field(default_factory=list)
    resources: list[ResourceDef] = field(default_factory=list)


class MCPTarget(Target):
    # In error messages; the aws-gateway subclass overrides it.
    _kind = "mcp"
    shows_output_schema = True

    @staticmethod
    def _describe(operation: str, message: str) -> str:
        """AWS's text for an error the upstream answered with."""
        return f"McpException - {operation} failed: {message}"

    def __init__(self, cfg: MCPTargetConfig, gw: GatewayConfig) -> None:
        self._cfg = cfg
        self._gw = gw
        self._timeout = cfg.timeout_sec
        self._lock = asyncio.Lock()
        # One persistent Client/session for invocation, opened lazily on
        # first call_tool and re-opened if the session died (see
        # _connected_client). Discovery below uses its own short-lived
        # connection on its own event loop, which is gone once __init__
        # returns -- so it gets a fresh transport too (keep_alive=False for
        # stdio: nothing may outlive that loop). For stdio `command` mode
        # this means the subprocess is spawned twice (once for discovery,
        # once -- lazily -- for invocation); acceptable for a local dev tool,
        # but worth knowing if your upstream server is slow to boot.
        self._client: Client | None = None
        self.resource_priority = cfg.resource_priority
        # In-flight call_tool callers, most recent last.
        # Client-LEVEL upstream handlers (log / elicitation / sampling) run
        # on the upstream session's own task where get_context() cannot see
        # the caller, so they route through here instead. With concurrent
        # callers the most recent one is picked (documented caveat).
        self._callers: list[_Caller] = []

        self._apply_catalog(_run_sync(self._discover()))

    def _apply_catalog(self, catalog: _Catalog) -> None:
        # The `tools:` allowlist filters tools only; prompts/resources pass.
        self._tools = self._apply_allowlist({td.name: td for td in catalog.tools})
        self._prompts = {p.name: p for p in catalog.prompts}
        self._resources = {r.uri: r for r in catalog.resources}

    def _apply_allowlist(self, discovered: dict[str, ToolDef]) -> dict[str, ToolDef]:
        cfg = self._cfg
        if not cfg.tools:
            return discovered
        missing = [n for n in cfg.tools if n not in discovered]
        if missing:
            raise ValueError(
                f"{self._kind} target {cfg.name!r}: allowlisted tool(s) not found "
                f"on upstream server: {', '.join(missing)}"
            )
        return {n: discovered[n] for n in cfg.tools}

    def _transport(self, *, keep_alive: bool = True) -> ClientTransport:
        cfg = self._cfg
        if cfg.url:
            return PropagatingHttpTransport(
                cfg.url,
                headers=dict(cfg.headers),
                auth=_build_auth(cfg.auth),
                signer=build_signer(cfg, self._kind),
            )
        return StdioTransport(
            command=self._gw.resolved_command(cfg),
            args=cfg.args,
            env=self._gw.mcp_env(cfg),
            cwd=self._gw.resolved_cwd(cfg),
            keep_alive=keep_alive,
        )

    async def _discover(self) -> _Catalog:
        async with Client(self._transport(keep_alive=False), timeout=self._timeout) as client:
            tools = [
                ToolDef(
                    name=t.name,
                    description=t.description,
                    input_schema=t.inputSchema,
                    output_schema=t.outputSchema,
                    title=t.title,
                    annotations=t.annotations,
                    icons=t.icons,
                    meta=t.meta,
                )
                for t in await client.list_tools()
            ]
            # Prompts/resources only when the upstream advertises the
            # capability -- servers without them behave exactly as before
            # (no extra round trips, no errors).
            caps = client.initialize_result.capabilities if client.initialize_result else None
            prompts: list[PromptDef] = []
            resources: list[ResourceDef] = []
            if caps is not None and caps.prompts is not None:
                prompts = [
                    PromptDef(
                        name=p.name,
                        title=p.title,
                        description=p.description or "",
                        arguments=[
                            {"name": a.name, "description": a.description, "required": bool(a.required)}
                            for a in (p.arguments or [])
                        ],
                    )
                    for p in await _tolerate_unimplemented(client.list_prompts())
                ]
            if caps is not None and caps.resources is not None:
                resources = [
                    ResourceDef(
                        uri=str(r.uri),
                        title=r.title,
                        description=r.description or "",
                        mime_type=r.mimeType,
                    )
                    for r in await _tolerate_unimplemented(client.list_resources())
                ] + [
                    ResourceDef(
                        uri=t.uriTemplate,
                        title=t.title,
                        description=t.description or "",
                        mime_type=t.mimeType,
                        template=True,
                    )
                    for t in await _tolerate_unimplemented(client.list_resource_templates())
                ]
        return _Catalog(tools=tools, prompts=prompts, resources=resources)

    @property
    def name(self) -> str:
        return self._cfg.name

    def list_tools(self) -> list[ToolDef]:
        return list(self._tools.values())

    def list_prompts(self) -> list[PromptDef]:
        return list(self._prompts.values())

    def list_resources(self) -> list[ResourceDef]:
        return list(self._resources.values())

    async def resync(self) -> list[ToolDef]:
        """Re-run upstream discovery and re-apply the allowlist.

        The SynchronizeGatewayTargets analog (driven by ``POST /-/sync`` /
        ``lcgw sync``). Refreshes the prompt/resource catalog too (the
        gateway re-reads it via list_prompts()/list_resources()). An
        allowlisted tool name missing at resync time raises, which the
        gateway sync layer reports as that target's error. Uses a fresh
        short-lived connection like ``__init__``; the persistent invocation
        session is untouched.
        """
        self._apply_catalog(await self._discover())
        return list(self._tools.values())

    async def _connected_client(self) -> Client:
        """The persistent upstream client, opened lazily; re-opened if dead."""
        async with self._lock:
            if self._client is not None and (
                not self._client.is_connected() or getattr(self._client.transport, "session_lost", False)
            ):
                # is_connected() goes false once the client's background
                # session task unwound (dropped connection): discard and
                # rebuild from scratch. A restarted upstream does not know the
                # session any more and refuses it.
                await self._client.close()
                self._client = None
            if self._client is None:
                # The upstream-initiated flows (logging notifications,
                # elicitation, sampling) are forwarded to the current caller
                # -- the AgentCore passthrough behavior.
                client = Client(
                    self._transport(),
                    timeout=self._timeout,
                    log_handler=self._forward_log,
                    elicitation_handler=self._forward_elicitation,
                    sampling_handler=self._forward_sampling,
                )
                try:
                    await client.__aenter__()  # held open across calls; closed in aclose()
                except McpError as exc:
                    # Not the upstream's answer to the caller's request, which an McpError stands for.
                    raise RuntimeError(f"Client failed to connect: {exc}") from exc
                self._client = client
            return self._client

    @staticmethod
    def _current_caller() -> _Caller | None:
        """Who is calling, or None (direct invocation)."""
        try:
            return _Caller(get_context(), request_ctx.get(None))
        except RuntimeError:
            return None

    async def _forward_log(self, message: Any) -> None:
        """Upstream logging notification -> the current caller's session.

        No active caller (direct invocation, `lcgw invoke`, idle chatter
        between calls): dropped silently.
        """
        if not self._callers:
            return
        data = message.data
        text = data.get("msg") if isinstance(data, dict) and "msg" in data else str(data)
        extra = data.get("extra") if isinstance(data, dict) else None
        with self._callers[-1].active() as ctx:
            await ctx.log(str(text), level=message.level, logger_name=message.logger, extra=extra)

    def _interactive_caller(self, what: str) -> _Caller:
        """The caller an upstream {elicitation,sampling} request goes to."""
        if self._gw.server.stateless:
            raise RuntimeError(f"{what} passthrough requires sessions (set server.stateless: false)")
        if not self._callers:
            raise RuntimeError(f"{what} passthrough requires an in-flight gateway tool call")
        return self._callers[-1]

    async def _forward_elicitation(self, message: str, _response_type: Any, params: Any, _context: Any) -> ElicitResult:
        """Upstream elicitation request -> our caller, answer travels back."""
        caller = self._interactive_caller("elicitation")
        if not isinstance(params, ElicitRequestFormParams):
            # URL-mode elicitation REQUESTS: documented limitation (the
            # -32042 error form is forwarded, see call_tool).
            # RuntimeError (not TypeError): an unsupported-feature condition
            # surfaced to the downstream server, not a coding bug.
            raise RuntimeError("URL-mode elicitation passthrough is not supported")  # noqa: TRY004
        # ctx.session is the SDK ServerSession: the raw requestedSchema is
        # forwarded 1:1 (no re-typing), and the raw answer travels back.
        with caller.active() as ctx:
            res = await ctx.session.elicit_form(message, params.requestedSchema, related_request_id=ctx.request_id)
        return ElicitResult(action=res.action, content=res.content)

    async def _forward_sampling(self, _messages: Any, params: Any, _context: Any) -> Any:
        """Upstream sampling request -> our caller's LLM, result back down."""
        with self._interactive_caller("sampling").active() as ctx:
            return await ctx.session.create_message(
                messages=params.messages,
                max_tokens=params.maxTokens,
                system_prompt=params.systemPrompt,
                include_context=params.includeContext,
                temperature=params.temperature,
                stop_sequences=params.stopSequences,
                metadata=params.metadata,
                model_preferences=params.modelPreferences,
                related_request_id=ctx.request_id,
            )

    def _exchange(self) -> Exchange:
        """This call's propagation.

        Enter it only once the client is connected: the session's task keeps
        a copy of the context it was started in.
        """
        return Exchange(self._cfg.metadata_configuration, self._cfg.name)

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if tool_name not in self._tools:
            return ToolOutcome(
                payload={
                    "errorMessage": f"unknown tool {tool_name!r} on target {self._cfg.name!r}",
                    "errorType": "ToolNotFound",
                },
                is_error=True,
            )
        # The caller (None when invoked outside a server request,
        # e.g. `lcgw invoke` or direct target calls in tests): upstream
        # progress re-emits through it, and it anchors the log/elicitation/
        # sampling forwarding for the duration of the call.
        caller = self._current_caller()
        progress_handler = None
        if caller is not None:
            self._callers.append(caller)

            async def progress_handler(  # matches fastmcp's ProgressHandler
                progress: float, total: float | None, message: str | None
            ) -> None:
                # No-op unless OUR caller sent a progressToken (the SDK keys
                # the notification to it) -- faithful passthrough semantics.
                with caller.active() as ctx:
                    await ctx.report_progress(progress, total, message)

        try:
            client = await self._connected_client()
            # call_tool_mcp (not call_tool): the raw protocol result carries
            # isError as data instead of raising, which maps 1:1 onto
            # ToolOutcome.
            # The SDK's client looks up the tool's output schema in its first
            # tools/list page only, and warns on every call of a later tool.
            schemas = getattr(client.session, "_tool_output_schemas", {})
            schemas[tool_name] = self._tools[tool_name].output_schema
            with self._exchange():
                res = await client.call_tool_mcp(tool_name, arguments, progress_handler=progress_handler)
        except Exception as exc:  # noqa: BLE001  # any failure -> tool error
            payload: dict[str, Any] = {"errorMessage": str(exc), "errorType": type(exc).__name__}
            refusal = _refusal(exc)
            if refusal is None:
                return ToolOutcome(payload=payload, is_error=True)
            elicitation = _first_url_elicitation(refusal)
            if elicitation is None:
                text = self._describe("MCP invocation", refusal.message)
                return ToolOutcome(payload=text, is_error=True, always_shown=True)
            payload["elicitation"] = elicitation.model_dump(by_alias=True, exclude_none=True)
            return ToolOutcome(payload=payload, is_error=True, url_elicitation=elicitation)
        finally:
            if caller is not None:
                self._callers.remove(caller)
        if res.isError:
            text = "".join(getattr(b, "text", "") for b in (res.content or []))
            return ToolOutcome(
                payload={"errorMessage": text or f"tool {tool_name!r} returned an error", "errorType": "ToolError"},
                is_error=True,
                mcp_result=res,
            )
        payload = res.structuredContent
        if payload is None:
            payload = "".join(getattr(b, "text", "") for b in (res.content or []))
        return ToolOutcome(payload=payload, is_error=False, mcp_result=res)

    @contextlib.contextmanager
    def _upstream_errors(self, operation: str) -> Iterator[None]:
        """Give an error the upstream answered with AWS's text; its code and data stay."""
        try:
            yield
        except Exception as exc:
            refusal = _refusal(exc)
            if refusal is None:
                raise
            if refusal.code != URL_ELICITATION_REQUIRED:
                refusal = refusal.model_copy(update={"message": self._describe(operation, refusal.message)})
            raise UpstreamError(refusal) from exc

    async def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        """``prompts/get``, proxied live to the upstream (AgentCore behavior)."""
        with self._upstream_errors("MCP getPrompt"):
            client = await self._connected_client()
            with self._exchange():
                return await client.get_prompt(name, arguments)

    async def read_resource(self, uri: str) -> Any:
        """``resources/read``, proxied live to the upstream."""
        with self._upstream_errors("MCP readResource"):
            client = await self._connected_client()
            with self._exchange():
                return await client.read_resource(uri)

    async def aclose(self) -> None:
        async with self._lock:
            if self._client is not None:
                # close() (not __aexit__): force-disconnects the session AND
                # closes the transport (stdio: terminates the subprocess,
                # which __aexit__ would keep alive for reuse).
                await self._client.close()
                self._client = None
