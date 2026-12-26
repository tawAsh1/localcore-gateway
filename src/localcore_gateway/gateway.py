"""Builds the aggregated MCP gateway on top of FastMCP 3.x.

We do NOT hand-roll JSON-RPC / streamable HTTP -- FastMCP provides the wire
surface AgentCore Gateway also exposes (streamable HTTP at ``/mcp``). Our thin
AgentCore-compat layer is just:

* register every ``(target, tool)`` as one MCP tool named
  ``<target>___<tool>`` (AgentCore's triple-underscore convention) with the
  tool's explicit JSON Schema and a closure that dispatches into the target;
* for MCP-server targets, also index prompts (same ``<target>___`` naming --
  AWS documents the convention for prompts too) and resources (URIs
  verbatim; a URI exposed by several targets is served by the lowest
  ``resource_priority``, the AgentCore ``resourcePriority`` analog), with
  ``prompts/get`` / ``resources/read`` forwarded live to the owning
  upstream.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import time
from collections.abc import Callable, Iterator
from typing import Any, Literal

import jsonschema
import mcp.types as mt
from fastmcp import FastMCP
from fastmcp.exceptions import FastMCPError, NotFoundError
from fastmcp.prompts import Message, Prompt, PromptArgument, PromptResult
from fastmcp.resources import Resource, ResourceContent, ResourceResult, ResourceTemplate
from fastmcp.tools import Tool, ToolResult
from mcp.shared.exceptions import McpError, UrlElicitationRequiredError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS, ErrorData
from mcp.types import Tool as MCPTool
from pydantic import AnyUrl, field_validator
from pydantic.json_schema import SkipJsonSchema
from referencing.exceptions import Unresolvable

from localcore_gateway.config import GatewayConfig
from localcore_gateway.history import InvocationLog
from localcore_gateway.targets.base import NAME_SEP, PromptDef, ResourceDef, Target, ToolDef, ToolOutcome
from localcore_gateway.targets.lambda_target import LambdaTarget
from localcore_gateway.targets.mcp_target import UpstreamError
from localcore_gateway.validation import argument_error

log = logging.getLogger("lcgw")

__all__ = ["NAME_SEP", "build_gateway", "build_targets", "full_name", "sync_targets"]

ContractChecks = Literal["off", "warn", "error"]
ExceptionLevel = Literal["DEBUG", "NONE"]

# What AWS's clients get instead of the details unless `exceptionLevel` is DEBUG.
GENERIC_ERROR = "An internal error occurred. Please retry later."

_BAD_CURSOR = (
    "Invalid parameters: The nextToken value that you provided is invalid or has expired. "
    "Get a new nextToken value and retry your request with it."
)


def _to_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)


def error_text(payload: Any) -> str:
    return payload if isinstance(payload, str) else _to_json(payload)


def _to_error_result(text: str, level: str, debug_meta: bool) -> ToolResult:
    """A failure the gateway reports itself, in AWS's form for the exception level."""
    if level == "NONE":
        return ToolResult(content=GENERIC_ERROR, is_error=True)
    if not debug_meta:
        return ToolResult(content=text, is_error=True)
    return ToolResult(content=text, meta={"debug": {"type": "text", "text": text}}, is_error=True)


@contextlib.contextmanager
def _exception_level(what: str, level: str) -> Iterator[None]:
    """Apply the exception level to a failing prompts/get or resources/read.

    An error the upstream answered with passes, like that of a tool call.
    """
    try:
        yield
    except Exception as exc:
        if level != "NONE" or isinstance(exc, UpstreamError):
            raise
        log.warning("%s failed: %s: %s", what, type(exc).__name__, exc)
        raise McpError(ErrorData(code=INTERNAL_ERROR, message=GENERIC_ERROR)) from exc


def _violation(instance: Any, schema: dict[str, Any], what: str) -> str | None:
    """One line describing the first JSON-Schema violation, or None."""
    try:
        jsonschema.validate(instance=instance, schema=schema)
    except jsonschema.ValidationError as e:
        path = "/".join(str(p) for p in e.absolute_path)
        return f"{what}{'/' + path if path else ''}: {e.message}"
    except jsonschema.SchemaError as e:
        # The declared schema itself is broken: report it, don't crash the call.
        return f"{what}: declared schema is invalid: {e.message}"
    except Unresolvable as e:
        return f"{what}: declared schema is invalid: unresolvable $ref ({e})"
    return None


class _ProtocolError(FastMCPError, UrlElicitationRequiredError):
    """A tools/call answered with a JSON-RPC error instead of a result.

    fastmcp rewraps every exception but its own as a ToolError, and the MCP
    SDK turns every exception but UrlElicitationRequiredError into an isError
    result; being both reaches the client as the protocol error, whatever its
    code.
    """

    def __init__(self, error: ErrorData) -> None:
        McpError.__init__(self, error)
        self.log_level = logging.INFO  # read by fastmcp; a normal flow, not a failure


def _unknown_name(name: str) -> ErrorData:
    """AWS's error for a name it does not know; it says "tool" for prompts and resources too."""
    return ErrorData(code=INVALID_PARAMS, message=f"Unknown tool: {name}")


def _cursor(last: str) -> str:
    """Opaque to clients. A name, unlike an offset, stays right when a sync changes the catalog."""
    return base64.urlsafe_b64encode(json.dumps({"after": last}).encode()).decode()


def _after(cursor: str) -> str:
    try:
        after = json.loads(base64.b64decode(cursor, altchars=b"-_", validate=True))["after"]
        if isinstance(after, str):
            return after
    except (ValueError, KeyError, TypeError):
        pass
    raise McpError(ErrorData(code=INVALID_PARAMS, message=_BAD_CURSOR))


class GatewayServer(FastMCP):
    """FastMCP with AgentCore's paging and capabilities, and its answers to requests that no target handles."""

    def __init__(self, *args: Any, tools_page_size: int, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._page_size = tools_page_size  # 0: no paging
        sdk_server: Any = self._mcp_server
        capabilities = sdk_server.get_capabilities

        def advertised(*args: Any) -> mt.ServerCapabilities:
            # AWS has none of what fastmcp adds: logging, tasks, MCP Apps. The handlers stay.
            found = capabilities(*args)
            return mt.ServerCapabilities(prompts=found.prompts, resources=found.resources, tools=found.tools)

        sdk_server.get_capabilities = advertised

    # Not fastmcp's list_page_size: its order and cursors differ.
    def _page(self, request: Any, items: list[Any], key: Callable[[Any], str]) -> tuple[list[Any], str | None]:
        """One page of a list, in AWS's order, and the cursor of the next."""
        items = sorted(items, key=key)
        if request is None:  # the MCP SDK filling its tool cache: it needs them all
            return items, None
        cursor = request.params.cursor if request.params else None
        if cursor is not None:
            after = _after(cursor)
            items = [i for i in items if key(i) > after]
        page = items[: self._page_size or None]
        return page, _cursor(key(page[-1])) if len(page) < len(items) else None

    # The MCP SDK reads the annotations of these four.
    async def _list_tools_mcp(self, request: mt.ListToolsRequest) -> mt.ListToolsResult:
        page, cursor = self._page(request, (await super()._list_tools_mcp(None)).tools, lambda t: t.name)
        return mt.ListToolsResult(tools=page, nextCursor=cursor)

    async def _list_prompts_mcp(self, request: mt.ListPromptsRequest) -> mt.ListPromptsResult:
        everything = await super()._list_prompts_mcp(mt.ListPromptsRequest())
        page, cursor = self._page(request, everything.prompts, lambda p: p.name)
        return mt.ListPromptsResult(prompts=page, nextCursor=cursor)

    async def _list_resources_mcp(self, request: mt.ListResourcesRequest) -> mt.ListResourcesResult:
        everything = await super()._list_resources_mcp(mt.ListResourcesRequest())
        page, cursor = self._page(request, everything.resources, lambda r: str(r.uri))
        return mt.ListResourcesResult(resources=page, nextCursor=cursor)

    async def _list_resource_templates_mcp(
        self, request: mt.ListResourceTemplatesRequest
    ) -> mt.ListResourceTemplatesResult:
        everything = await super()._list_resource_templates_mcp(mt.ListResourceTemplatesRequest())
        page, cursor = self._page(request, everything.resourceTemplates, lambda t: t.uriTemplate)
        return mt.ListResourceTemplatesResult(resourceTemplates=page, nextCursor=cursor)

    async def _call_tool_mcp(self, key: str, arguments: dict[str, Any]) -> Any:
        try:
            return await super()._call_tool_mcp(key, arguments)
        except NotFoundError as exc:
            raise _ProtocolError(_unknown_name(key)) from exc

    async def _get_prompt_mcp(self, name: str, arguments: dict[str, Any] | None) -> Any:
        try:
            return await super()._get_prompt_mcp(name, arguments)
        except NotFoundError as exc:
            raise McpError(_unknown_name(name)) from exc

    async def _read_resource_mcp(self, uri: AnyUrl | str) -> Any:
        try:
            return await super()._read_resource_mcp(uri)
        except McpError as exc:
            if isinstance(exc.__cause__, NotFoundError):  # else the upstream's own answer
                raise McpError(_unknown_name(str(uri))) from exc
            raise


class GatewayTool(Tool):
    """A FastMCP tool with an explicit JSON Schema and a custom dispatcher."""

    dispatch: SkipJsonSchema[Callable[[dict[str, Any]], Any]]
    history: SkipJsonSchema[Any]  # InvocationLog (Any: pydantic can't schema it)
    contract_checks: SkipJsonSchema[str] = "off"  # server.contract_checks
    # The declared output schema, for the contract checks. Tool.output_schema
    # is what tools/list shows.
    result_schema: SkipJsonSchema[dict[str, Any] | None] = None
    validates_arguments: SkipJsonSchema[bool] = True
    exception_level: SkipJsonSchema[str]  # server.exception_level
    # The upstream tool's `_meta`. Deliberately not Tool.meta: fastmcp acts on
    # keys in there (`fastmcp`, `ui`), and this is another server's data.
    upstream_meta: SkipJsonSchema[dict[str, Any] | None] = None

    def get_meta(self) -> dict[str, Any]:
        return dict(self.upstream_meta) if self.upstream_meta is not None else super().get_meta()

    def to_mcp_tool(self, **overrides: Any) -> MCPTool:
        # fastmcp would fill a missing title from annotations.title.
        overrides.setdefault("title", self.title)
        return super().to_mcp_tool(**overrides)

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        checks = self.contract_checks
        start = time.monotonic()

        # Like AWS, validate the arguments always. This is the only place that
        # does: fastmcp's strict_input_validation is off by default. Results
        # AWS never validates, so for them it is opt-in.
        violation = None
        invalid = argument_error(self.name, arguments, self.parameters) if self.validates_arguments else None
        if invalid is not None:
            outcome = ToolOutcome(payload=invalid, is_error=True, always_shown=True)
        else:
            try:
                outcome = await self.dispatch(arguments)
            except Exception as exc:  # targets return their failures: this is a bug in one
                log.exception("%s: unexpected exception", self.name)
                outcome = ToolOutcome(
                    payload={"errorMessage": str(exc), "errorType": type(exc).__name__}, is_error=True
                )
            if checks != "off" and not outcome.is_error and self.result_schema is not None:
                violation = _violation(outcome.payload, self.result_schema, "result")
                if violation is not None and checks == "error":
                    outcome = ToolOutcome(payload=_contract_error(violation), is_error=True, logs=outcome.logs)

        duration_ms = (time.monotonic() - start) * 1000
        for line in outcome.logs:
            log.info("[%s] %s", self.name, line)
        if violation is not None:
            log.warning("%s contract violation: %s", self.name, violation)
        # Record uniformly across target types (backs `lcgw tail`), and log
        # a one-line summary (the target logs above are already logged --
        # this is just the invoke itself).
        self.history.record(
            tool=self.name,
            arguments=arguments,
            payload=outcome.payload,
            is_error=outcome.is_error,
            duration_ms=duration_ms,
            logs=outcome.logs,
            contract_violation=violation,
        )
        log.info("%s %s in %.0f ms", self.name, "ERROR" if outcome.is_error else "OK", duration_ms)
        if outcome.url_elicitation is not None:
            # With the SDK's default message, not the upstream's: AWS also
            # replaces it with a generic one (its wording is undocumented).
            raise _ProtocolError(UrlElicitationRequiredError([outcome.url_elicitation]).error)
        if outcome.is_error and outcome.mcp_result is None:
            text = error_text(outcome.payload)
            log.warning("%s failed: %s", self.name, text)
            level = "DEBUG" if outcome.always_shown else self.exception_level
            return _to_error_result(text, level, outcome.debug_meta and not outcome.always_shown)
        # The MCP SDK's wire layer independently hard-errors on
        # output-schema violations -- but only when the result flows as a
        # (content, structured) tuple; a full CallToolResult (meta set)
        # bypasses it (pinned <3.5). The real gateway does no output
        # validation, so bypass whenever an output schema is advertised and
        # let `server.contract_checks` be the single, opt-in gate.
        meta = {"lcgw": {"contractChecks": checks}} if self.output_schema is not None else None
        if (res := outcome.mcp_result) is not None:
            return ToolResult(
                content=res.content,
                structured_content=res.structuredContent,
                meta={**(res.meta or {}), **(meta or {})} or None,
                is_error=res.isError,
            )
        # As on AWS, compact JSON text and no structured content.
        return ToolResult(content=_to_json(outcome.payload), meta=meta)


def _contract_error(violation: str) -> dict[str, str]:
    return {"errorMessage": f"contract violation: {violation}", "errorType": "ContractViolation"}


def _make_dispatch(target: Target, tool_name: str):
    async def dispatch(arguments: dict[str, Any]):
        return await target.call_tool(tool_name, arguments)

    return dispatch


def full_name(target: Target, tool_name: str) -> str:
    """The registered MCP tool name; verbatim for prefix_tools=False targets."""
    return f"{target.name}{NAME_SEP}{tool_name}" if target.prefix_tools else tool_name


def _make_gateway_tool(
    target: Target,
    td: ToolDef,
    history: InvocationLog,
    contract_checks: ContractChecks,
    exception_level: ExceptionLevel,
) -> GatewayTool:
    kw: dict[str, Any] = {}
    if td.output_schema is not None and target.shows_output_schema:
        kw["output_schema"] = td.output_schema
    return GatewayTool(
        name=full_name(target, td.name),
        description=td.description,
        parameters=td.input_schema or {"type": "object"},
        dispatch=_make_dispatch(target, td.name),
        history=history,
        contract_checks=contract_checks,
        result_schema=td.output_schema,
        validates_arguments=target.validates_arguments,
        exception_level=exception_level,
        title=td.title,
        annotations=td.annotations,
        icons=td.icons,
        upstream_meta=td.meta,
        **kw,
    )


class GatewayPrompt(Prompt):
    """A FastMCP prompt forwarding ``prompts/get`` live to the owning upstream."""

    dispatch: SkipJsonSchema[Callable[[dict[str, Any] | None], Any]]
    exception_level: SkipJsonSchema[str]

    async def render(self, arguments: dict[str, Any] | None = None) -> PromptResult:
        with _exception_level(f"prompt {self.name}", self.exception_level):
            res = await self.dispatch(arguments)  # mcp.types.GetPromptResult
            return PromptResult(
                [Message(m.content, role=m.role) for m in res.messages],
                description=res.description,
            )


class _UpstreamContent(ResourceContent):
    """Resource content whose MIME type stays missing if the upstream sent none."""

    def __init__(self, content: str | bytes, mime_type: str | None) -> None:
        super().__init__(content, mime_type)
        self.mime_type = mime_type

    def to_mcp_resource_contents(self, uri: AnyUrl | str) -> mt.TextResourceContents | mt.BlobResourceContents:
        return super().to_mcp_resource_contents(uri).model_copy(update={"mimeType": self.mime_type})


def _to_resource_result(contents: Any) -> ResourceResult:
    """Upstream resources/read contents -> a fastmcp ResourceResult, verbatim."""
    items = [
        _UpstreamContent(c.text if hasattr(c, "text") else base64.b64decode(c.blob), mime_type=c.mimeType)
        for c in contents
    ]
    return ResourceResult(items)


class GatewayResource(Resource):
    """A FastMCP resource forwarding ``resources/read`` live to the owning upstream."""

    dispatch: SkipJsonSchema[Callable[[str], Any]]
    exception_level: SkipJsonSchema[str]
    mime_type: str | None = None

    @field_validator("mime_type", mode="before")
    @classmethod
    def set_default_mime_type(cls, mime_type: str | None) -> str | None:
        return mime_type  # in place of FastMCP's text/plain: as on AWS, a missing one stays missing

    async def read(self) -> ResourceResult:
        with _exception_level(f"resource {self.uri}", self.exception_level):
            return _to_resource_result(await self.dispatch(str(self.uri)))


class GatewayResourceTemplate(ResourceTemplate):
    """A FastMCP resource template forwarding reads of concrete URIs upstream."""

    dispatch: SkipJsonSchema[Callable[[str], Any]]
    exception_level: SkipJsonSchema[str]
    mime_type: str | None = None

    @field_validator("mime_type", mode="before")
    @classmethod
    def set_default_mime_type(cls, mime_type: str | None) -> str | None:
        return mime_type  # in place of FastMCP's text/plain: as on AWS, a missing one stays missing

    async def create_resource(self, uri: str, params: dict[str, Any]) -> Resource:  # noqa: ARG002  # the concrete URI is forwarded whole
        # The server hands us the already-concrete URI; the upstream matches
        # it against its own template, so the parameters travel inside it.
        return GatewayResource(
            uri=uri,
            name=self.name,
            description=self.description,
            mime_type=self.mime_type,
            dispatch=self.dispatch,
            exception_level=self.exception_level,
        )


def _make_prompt_dispatch(target: Target, prompt_name: str):
    async def dispatch(arguments: dict[str, Any] | None):
        return await target.get_prompt(prompt_name, arguments)

    return dispatch


def _make_resource_dispatch(target: Target):
    async def dispatch(uri: str):
        return await target.read_resource(uri)

    return dispatch


def _make_gateway_prompt(target: Target, pd: PromptDef, exception_level: ExceptionLevel) -> GatewayPrompt:
    return GatewayPrompt(
        name=full_name(target, pd.name),
        title=pd.title,
        description=pd.description,
        arguments=[PromptArgument(**a) for a in pd.arguments],
        dispatch=_make_prompt_dispatch(target, pd.name),
        exception_level=exception_level,
    )


def _register_resource(mcp: FastMCP, target: Target, rd: ResourceDef, exception_level: ExceptionLevel) -> None:
    dispatch = _make_resource_dispatch(target)
    if rd.template:
        mcp.add_template(
            GatewayResourceTemplate(
                uri_template=rd.uri,
                name=rd.uri,
                title=rd.title,
                description=rd.description,
                mime_type=rd.mime_type,
                parameters={},  # remote templates carry no local schema (fastmcp precedent)
                dispatch=dispatch,
                exception_level=exception_level,
            )
        )
    else:
        mcp.add_resource(
            GatewayResource(
                uri=rd.uri,
                name=rd.uri,
                title=rd.title,
                description=rd.description,
                mime_type=rd.mime_type,
                dispatch=dispatch,
                exception_level=exception_level,
            )
        )


def _unregister_resource(mcp: FastMCP, rd: ResourceDef) -> None:
    if rd.template:
        mcp.local_provider.remove_template(rd.uri)
    else:
        mcp.local_provider.remove_resource(rd.uri)


def _resource_owner_map(targets: list[Target]) -> dict[str, tuple[Target, ResourceDef]]:
    """URI -> the (target, def) that serves it.

    AWS documents priority routing for shared resource URIs (not an error):
    the target with the lowest ``resourcePriority`` wins. Ties: first target
    in config order wins (on AWS it was the older target, see docs/aws-observed-behavior.md) with a WARNING.
    """
    owners: dict[str, tuple[Target, ResourceDef]] = {}
    for target in targets:  # config order
        for rd in target.list_resources():
            current = owners.get(rd.uri)
            if current is None or target.resource_priority < current[0].resource_priority:
                owners[rd.uri] = (target, rd)
            elif target.resource_priority == current[0].resource_priority:
                log.warning(
                    "resource %r exposed by targets %r and %r at equal resource_priority %d; "
                    "serving %r (config order; on AWS it was the older target)",
                    rd.uri,
                    current[0].name,
                    target.name,
                    target.resource_priority,
                    current[0].name,
                )
    return owners


def _build_target(tc: Any, cfg: GatewayConfig) -> Target:
    if tc.type == "lambda":
        return LambdaTarget(tc, cfg)
    if tc.type == "openapi":
        from localcore_gateway.targets.openapi_target import OpenAPITarget

        return OpenAPITarget(tc, cfg)
    if tc.type == "mcp":
        from localcore_gateway.targets.mcp_target import MCPTarget

        return MCPTarget(tc, cfg)
    if tc.type == "aws-gateway":
        from localcore_gateway.targets.aws_gateway_target import AWSGatewayTarget

        return AWSGatewayTarget(tc, cfg)
    if tc.type == "mock":
        from localcore_gateway.targets.mock_target import MockTarget

        return MockTarget(tc)
    if tc.type == "smithy":
        from localcore_gateway.targets.smithy_target import SmithyTarget

        return SmithyTarget(tc, cfg)
    raise ValueError(f"unsupported target type: {tc.type!r}")  # pragma: no cover - config validation prevents this


def build_targets(cfg: GatewayConfig) -> list[Target]:
    targets: list[Target] = []
    for tc in cfg.targets:
        try:
            targets.append(_build_target(tc, cfg))
        except Exception as exc:
            if repr(tc.name) not in str(exc):
                exc.add_note(f"target {tc.name!r} ({tc.type})")
            raise
    return targets


def build_gateway(cfg: GatewayConfig, history: InvocationLog | None = None) -> tuple[FastMCP, list[Target]]:
    """Construct the FastMCP server and the live targets behind it.

    ``history`` is the invocation ring buffer every tool records into; pass
    your own to read it back (the app layer does, for ``/-/invocations``),
    else a private one is created.
    """
    # No inbound auth: this is a local dev tool. Front it externally if you
    # ever expose it (see SECURITY.md).
    mcp = GatewayServer(
        name=cfg.server.name,
        instructions=cfg.server.instructions,
        tools_page_size=cfg.server.tools_page_size,
    )
    targets = build_targets(cfg)
    level = cfg.server.exception_level
    if history is None:
        history = InvocationLog(cfg.server.history)

    # Registered name -> owning target. Prefixed names can only collide when
    # two targets share a name; verbatim (aws-gateway) names can collide with
    # anything -- both are config errors, caught here rather than silently
    # shadowed in FastMCP's registry. Same rule for prompts. Resource URIs
    # are the exception: sharing one is NOT an error (priority routing, see
    # _resource_owner_map).
    owners: dict[str, str] = {}
    prompt_owners: dict[str, str] = {}
    tool_count = 0
    for target in targets:
        for td in target.list_tools():
            full = full_name(target, td.name)
            if full in owners:
                raise ValueError(
                    f"tool name collision: {full!r} from target {target.name!r} "
                    f"is already registered by target {owners[full]!r}"
                )
            owners[full] = target.name
            mcp.add_tool(_make_gateway_tool(target, td, history, cfg.server.contract_checks, level))
            tool_count += 1
        for pd in target.list_prompts():
            full = full_name(target, pd.name)
            if full in prompt_owners:
                raise ValueError(
                    f"prompt name collision: {full!r} from target {target.name!r} "
                    f"is already registered by target {prompt_owners[full]!r}"
                )
            prompt_owners[full] = target.name
            mcp.add_prompt(_make_gateway_prompt(target, pd, level))

    resource_owners = _resource_owner_map(targets)
    for owner, rd in resource_owners.values():
        _register_resource(mcp, owner, rd, level)

    log.info(
        "gateway %r ready: %d tool(s), %d prompt(s), %d resource(s) across %d target(s)",
        cfg.server.name,
        tool_count,
        len(prompt_owners),
        len(resource_owners),
        len(targets),
    )
    return mcp, targets


def _diff(old: dict[str, Any], new: dict[str, Any]) -> tuple[list[str], list[str], list[str]]:
    """(added, removed, updated) keys between two def maps (dataclass equality)."""
    added = sorted(set(new) - set(old))
    removed = sorted(set(old) - set(new))
    updated = sorted(k for k in set(new) & set(old) if old[k] != new[k])
    return added, removed, updated


async def _resync_target(  # one reconciliation pass, three catalogs
    mcp: FastMCP,
    target: Target,
    history: InvocationLog,
    taken: dict[str, str],
    taken_prompts: dict[str, str],
    targets: list[Target],
    contract_checks: ContractChecks,
    exception_level: ExceptionLevel,
) -> dict[str, Any] | None:
    """Run ``target.resync()`` and reconcile the live registry; None = static.

    ``taken`` / ``taken_prompts`` map every OTHER target's registered
    tool/prompt name to its owner, so a newly appearing name that collides
    (possible for verbatim aws-gateway names, or when two targets share a
    name) errors instead of shadowing. Resources never error: ownership of
    shared URIs is re-evaluated across ALL ``targets`` (priority routing) --
    e.g. the winner losing a URI flips serving to the next target's copy.
    """
    old = {td.name: td for td in target.list_tools()}
    old_prompts = {p.name: p for p in target.list_prompts()}
    had_resources = bool(target.list_resources())
    old_resources = _resource_owner_map(targets)

    fresh = await target.resync()
    if fresh is None:
        return None

    new = {td.name: td for td in fresh}
    added, removed, updated = _diff(old, new)
    new_prompts = {p.name: p for p in target.list_prompts()}
    p_added, p_removed, p_updated = _diff(old_prompts, new_prompts)

    # All collision checks BEFORE any registry mutation.
    collisions = [n for n in added if full_name(target, n) in taken]
    if collisions:
        # Registry left untouched. The target's own discovered set is now
        # ahead of it, so after resolving the collision (a config change on
        # the owning target) restart the gateway -- say so in the error.
        detail = ", ".join(
            f"{full_name(target, n)!r} (owned by target {taken[full_name(target, n)]!r})" for n in collisions
        )
        raise ValueError(f"tool name collision: {detail}; resolve it and restart the gateway")
    p_collisions = [n for n in p_added if full_name(target, n) in taken_prompts]
    if p_collisions:
        detail = ", ".join(
            f"{full_name(target, n)!r} (owned by target {taken_prompts[full_name(target, n)]!r})" for n in p_collisions
        )
        raise ValueError(f"prompt name collision: {detail}; resolve it and restart the gateway")

    for n in removed + updated:
        mcp.local_provider.remove_tool(full_name(target, n))
    for n in updated + added:
        mcp.add_tool(_make_gateway_tool(target, new[n], history, contract_checks, exception_level))
    for n in p_removed + p_updated:
        mcp.local_provider.remove_prompt(full_name(target, n))
    for n in p_updated + p_added:
        mcp.add_prompt(_make_gateway_prompt(target, new_prompts[n], exception_level))

    # Resources: registry-level reconciliation (ownership may flip).
    new_resources = _resource_owner_map(targets)
    r_added, r_removed, r_updated = _diff(
        {uri: (owner.name, rd) for uri, (owner, rd) in old_resources.items()},
        {uri: (owner.name, rd) for uri, (owner, rd) in new_resources.items()},
    )
    for uri in r_removed + r_updated:
        _unregister_resource(mcp, old_resources[uri][1])
    for uri in r_updated + r_added:
        _register_resource(mcp, *new_resources[uri], exception_level)

    result: dict[str, Any] = {"added": added, "removed": removed, "updated": updated}
    if old_prompts or new_prompts:
        result["prompts"] = {"added": p_added, "removed": p_removed, "updated": p_updated}
    if had_resources or target.list_resources() or r_added or r_removed or r_updated:
        result["resources"] = {"added": r_added, "removed": r_removed, "updated": r_updated}
    return result


async def sync_targets(
    mcp: FastMCP,
    targets: list[Target],
    history: InvocationLog,
    only: str | None = None,
    contract_checks: ContractChecks = "off",
    exception_level: ExceptionLevel = "DEBUG",
) -> dict[str, Any]:
    """Local SynchronizeGatewayTargets analog (POST /-/sync, `lcgw sync`).

    Divergence from AWS: the real API (PUT /gateways/{id}/synchronize) is
    asynchronous (202 + poll); this is synchronous and returns the result
    directly. Per-target value: ``{"added", "removed", "updated"}`` name
    lists (plus ``prompts`` / ``resources`` sub-objects of the same shape,
    only when the target has any), the string ``"static"`` (nothing to
    re-discover), or ``{"error": ...}`` -- one failing target does not fail
    the others.
    """
    results: dict[str, Any] = {}
    for target in targets:
        if only is not None and target.name != only:
            continue
        taken = {full_name(t, td.name): t.name for t in targets if t is not target for td in t.list_tools()}
        taken_prompts = {full_name(t, pd.name): t.name for t in targets if t is not target for pd in t.list_prompts()}
        try:
            diff = await _resync_target(
                mcp, target, history, taken, taken_prompts, targets, contract_checks, exception_level
            )
        except Exception as exc:  # noqa: BLE001  # per-target error, keep going
            results[target.name] = {"error": str(exc)}
            continue
        results[target.name] = "static" if diff is None else diff
    if only is not None and only not in results:
        results[only] = {"error": f"unknown target {only!r}"}
    return results
