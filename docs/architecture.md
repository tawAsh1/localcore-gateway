# Architecture

## What this is

A local stand-in for **AWS Bedrock AgentCore Gateway**. The gateway is, on the
wire, just an MCP server (Streamable HTTP) that aggregates many *targets* into
one tool catalog and translates MCP tool calls into backend invocations. We
reproduce that contract locally, with a pluggable local Lambda backend.

We do **not** hand-roll the MCP protocol — the wire surface is provided by
[FastMCP](https://github.com/jlowin/fastmcp) 3.x. Our code is a thin
AgentCore-compat layer on top.

## Request flow

```
MCP client / agent
   │  MCP Streamable HTTP  (POST /mcp, JSON-RPC)
   ▼
interceptors (if configured): REQUEST before, RESPONSE after everything below
   ▼
FastMCP server  (no inbound auth — local dev tool)
   │  tools/list  → aggregated catalog: "<target>___<tool>"
   │  tools/call  → GatewayTool.run(arguments): validates them, then
   ▼
GatewayTool.dispatch  →  Target.call_tool(tool, arguments)
   ▼
LambdaTarget
   │  event          = tool arguments
   │  client_context = {bedrockAgentCoreToolName: <target>___<tool>, ...}
   ▼
LambdaInvoker  ──┬── native  (subprocess worker per target, no Docker)
                 └── sam     (sam local start-lambda → real Lambda runtime)
   ▼
return value  →  MCP tool result   (errors → MCP isError;
                                    MCP targets → upstream result verbatim)
```

## AgentCore contract mapping

| AgentCore Gateway | Here |
|---|---|
| MCP Streamable HTTP at `/mcp`, sessions (`Mcp-Session-Id`) + SSE streaming (since May 2026) | `FastMCP.http_app(path="/mcp")` in session/SSE mode by default; `server.stateless: true` restores the pre-May-2026 buffered-JSON behavior |
| Response form follows `Accept`: SSE for clients that accept `text/event-stream`, one buffered JSON response for all others | `accept.AcceptCompatMiddleware` in front of the MCP SDK, which alone answers 406 (see [connecting-agents.md](connecting-agents.md#raw-http-the-accept-header)) |
| `metadataConfiguration`: allowlisted request headers, query parameters and response headers propagated per target; `propagatedHeadersEncoding` for Lambda | `metadata_configuration` / `lambda.propagated_headers_encoding`; see [Propagation](#header-and-query-parameter-propagation) |
| Tool naming `target___tool` | `gateway.NAME_SEP = "___"`, one MCP tool per `(target, tool)` |
| Lambda target: args as event | `LambdaTarget.call_tool` passes `arguments` as the Lambda `event` |
| `context.client_context.custom['bedrockAgentCoreToolName']` | injected by `LambdaTarget` (plus `bedrockAgentCoreGatewayId`, `bedrockAgentCoreTargetId`, …) |
| Arguments validated against the input schema before the target is called | `validation.argument_error`, called by `GatewayTool.run`; off for `aws-gateway` targets (`Target.validates_arguments`) |
| Lambda return → tool result: compact JSON text, or the MCP result the function returned | `lambda_target.lambda_outcome`, `GatewayTool.run` |
| Malformed `tools/call` → HTTP 400; unknown names → JSON-RPC error `-32602` | `wire.RequestCheckMiddleware`; `gateway.GatewayServer` |
| `outputSchema` in `tools/list` for MCP-server targets only | `Target.shows_output_schema` |
| `tools/list` and the prompt and resource lists in pages of 30, ordered by name or URI; `disableMcpListToolsPagination` | `gateway.GatewayServer`; `server.tools_page_size` (`0` = no paging) |
| `supportedVersions`: version negotiation, HTTP 400 for other versions | `wire.RequestCheckMiddleware`; `server.supported_versions`. Unset = all the SDK knows, unlike AWS |
| `toolSchema.inlinePayload` | each `ToolSpec.input_schema` in config |
| `exceptionLevel`: detailed errors plus `_meta.debug` with `DEBUG`, else a generic message | `server.exception_level`, applied in `GatewayTool` / `GatewayPrompt` / `GatewayResource`, after history and log got the detail. Default `DEBUG`, unlike AWS's API; see [configuration.md](configuration.md#exception_level--error-detail-for-clients-exceptionlevel) |
| Outbound IAM auth (`iamCredentialProvider`: `service`, `region`) for OpenAPI and MCP targets | `auth.type: sigv4`; signs with the local AWS credential chain or `auth.profile` instead of the gateway's service role |
| `interceptorConfigurations`: REQUEST and RESPONSE Lambda functions around every MCP request | `interceptors.InterceptorMiddleware`; see [Interceptors](#interceptors) |
| Inbound authorizer (OAuth/JWT \| IAM) | **not implemented** — no inbound auth (local dev tool) |
| `x_amz_bedrock_agentcore_search` | **not implemented** (intentionally omitted) |
| `SynchronizeGatewayTargets` (`PUT /gateways/{id}/synchronize`, 202 + async) | `POST /-/sync` / `lcgw sync` — **synchronous**, returns the per-target diff directly |
| MCP targets: prompts + resources indexed (`prompts/list`, `resources/list`, `resources/templates/list`); prompt naming `target___prompt`; resource URIs as-is with `resourcePriority` routing | same: `MCPTarget` discovery + `gateway._resource_owner_map`; `prompts/get` / `resources/read` proxied live to the upstream |
| MCP targets: tool metadata and results as the upstream sent them | `ToolDef` carries `title` / `annotations` / `icons` / `_meta`; `ToolOutcome.mcp_result` carries the raw result, which `GatewayTool` prefers over `payload` |
| MCP targets: progress + logging notifications forwarded; elicitation + sampling passed through to the client | `MCPTarget` re-emits via the caller's server Context (`report_progress` / `log`) and relays elicitation (form mode) / sampling via `ctx.session` — needs the default session/SSE mode |
| MCP targets: URL elicitation as JSON-RPC error `-32042`, first URL elicitation only, generic error message | `ToolOutcome.url_elicitation`, re-raised by `GatewayTool` as a protocol error |
| Smithy targets: Smithy 2.0 JSON AST, restJson1 only, 10 MB cap, operation shape name as the tool name | `SmithyTarget`: same constraints enforced at build; any restJson1 model accepted locally (AWS restricts to AWS services); `base_url` required (no endpoint rule sets) |

Forward note: the MCP spec's
[2026-07-28 release](https://blog.modelcontextprotocol.io/posts/2026-07-28-release-candidate/)
(final July 28, 2026) removes `Mcp-Session-Id`, the initialize handshake,
and protocol-level sessions (stateless redesign; server-initiated
interactivity becomes an InputRequiredResult/requestState retry pattern).
The real gateway accepts that version if it is configured. The MCP SDK we
build on ends at 2025-11-25, so `server.supported_versions` rejects it until
the SDK supports it.

The admin surface (`POST /-/sync`, `GET /-/invocations` — invocation history
for `lcgw tail`) lives outside the MCP path on the same app. It is local-only
and unauthenticated by design (see SECURITY.md); AgentCore's control plane is
a separate API, so it has no wire-level analog.

## Header and query parameter propagation

[configuration.md](configuration.md#metadata_configuration-metadataconfiguration)
describes the behavior; this is how it is built.

- **`request_context`** is where targets get the client's request from:
  `current_request()`, which is `None` outside HTTP. `use_request()` replaces
  what it returns, for layers that change headers between client and target.
- **`propagation.Exchange`** holds what one call propagates. It is resolved
  from the allowlist in the caller's context, when the target is called.
- **Header spelling**: ASGI servers lower-case header names, but AWS hands them
  to a Lambda as the client spelled them. `HeaderNamesProtocol`, the uvicorn
  protocol class used by `lcgw` and `localcore_gateway.testing`, notes the
  original names in the ASGI scope.
- **HTTP targets** apply it in a transport wrapped around httpx's own. httpx
  logs request URLs and puts them in exceptions; both happen above that
  layer, so propagated values reach neither the logs nor the invocation
  history. SigV4 signs in the same place, over the request as sent.
- **MCP targets** share one upstream session between all callers, and the MCP
  SDK POSTs from that session's task, which cannot see who is calling. Each
  call is therefore registered under its JSON-RPC request ID, and the
  transport looks up the ID found in the message it is about to send. Requests
  that serve every caller (`initialize`, discovery, notifications) are never
  registered.
- **Response headers** travel back through an object in the ASGI scope.
  `ResponseHeadersMiddleware` holds back the start of the response until the
  first body chunk, because an SSE response otherwise starts before the tool
  runs. It is only installed when a target allowlists response headers.

## Interceptors

[configuration.md](configuration.md#interceptor_configurations-interceptorconfigurations)
describes the behavior; this is how it is built.

- **`InterceptorMiddleware`** is the outermost layer, so interceptors see requests
  before `RequestCheckMiddleware` refuses any, and responses in the form the
  client gets. It is only installed when an interceptor is configured.
- **Without a RESPONSE interceptor** the response is not touched, so streams and
  elicitation work as usual. With one, the start of the response is held back
  until the interceptor has run, since it can change the status code.
- **Headers for targets** are noted in the ASGI scope, where `current_request()`
  finds them. The MCP SDK runs tools in the session's task, so a context variable
  set in the middleware would not arrive, or be another request's.
- **`Authorization`** is a field of its own in `RequestMetadata` and `Exchange`,
  so the client's own value, which is never forwarded, cannot be mistaken for the
  interceptor's.
- **Shutdown**: the middleware closes its functions on the ASGI lifespan's
  shutdown, under `lcgw serve`, `lcgw dev` and `localcore_gateway.testing` alike.

## Component map

| Module | Responsibility |
|---|---|
| `localcore_gateway.config` | YAML → validated pydantic models (`GatewayConfig`, …) |
| `localcore_gateway.gateway` | builds the FastMCP server, `GatewayTool`, target aggregation |
| `localcore_gateway.interceptors` | runs REQUEST and RESPONSE interceptors around the MCP endpoint |
| `localcore_gateway.wire` | refuses malformed MCP requests and unsupported protocol versions with HTTP 400 before the MCP SDK sees them |
| `localcore_gateway.validation` | argument validation with AWS's error texts |
| `localcore_gateway.accept` | serves MCP POSTs whatever their `Accept` header (SSE, or buffered JSON) |
| `localcore_gateway.request_context` | the client's HTTP request as targets see it, and the headers going back |
| `localcore_gateway.propagation` | applies a target's `metadata_configuration` to one call; the httpx transport that adds the values and signs |
| `localcore_gateway.sigv4` | SigV4 outbound auth for OpenAPI, Smithy, MCP and aws-gateway targets (`aws` extra) |
| `localcore_gateway.targets.base` | `Target` interface, `ToolDef`, `ToolOutcome` |
| `localcore_gateway.targets.lambda_target` | AgentCore MCP ↔ Lambda translation |
| `localcore_gateway.targets.openapi_target` | OpenAPI → MCP (schemas, requests and results in AWS's form, verbatim `operationId` naming, outbound auth) |
| `localcore_gateway.targets.mcp_target` | MCP-passthrough: proxies another MCP server's tools, prompts, and resources (streamable HTTP, or local stdio as a convenience), verbatim remote names |
| `localcore_gateway.targets.aws_gateway_target` | proxies a REAL deployed AgentCore Gateway (hybrid debugging): MCPTarget subclass, un-prefixed verbatim names, bearer/SigV4 auth |
| `localcore_gateway.targets.mock_target` | mock target: config-declared tools with canned responses/errors (local-only, no AWS analog) |
| `localcore_gateway.targets.smithy_target` | Smithy 2.0 JSON AST → MCP tools (restJson1 bindings via httpx, shape-name tool naming, SigV4 or local auth) |
| `localcore_gateway.lambda_emu.base` | `LambdaInvoker` interface, `make_invoker` factory |
| `localcore_gateway.lambda_emu.native` | subprocess-worker manager (default) |
| `localcore_gateway.lambda_emu._worker` | the per-target subprocess runtime |
| `localcore_gateway.lambda_emu.sam` | drives `sam local start-lambda` |
| `localcore_gateway.lambda_emu.aws` | invokes a REAL deployed function via boto3 (`aws` extra) |
| `localcore_gateway.aws_deps` | optional-`aws`-extra gate (actionable error when boto3 is missing) |
| `localcore_gateway.history` | in-memory invocation ring buffer (`lcgw tail` backend) |
| `localcore_gateway.testing` | **public** pytest helpers: `serve_gateway` / `call_tool` / `serve_asgi` (see [testing.md](testing.md)) |
| `localcore_gateway.preflight` | config-only checks against real-AgentCore deploy constraints (`lcgw preflight`) |
| `localcore_gateway.app` | ASGI app assembly (MCP endpoint + `/-/sync`, `/-/invocations` admin routes) + uvicorn `--factory` entrypoint |
| `localcore_gateway.__main__` | `lcgw` CLI |

## Design decisions

- **FastMCP 3.x, pinned `>=3.4.10,<3.5`.** The MCP/aggregation surface is reused,
  not reimplemented. Pinned because the 3.x API moves fast.
- **One `LambdaInvoker` interface, three backends.** `native` runs one
  subprocess worker per target (no Docker, real `sys.path`/`sys.modules`
  isolation → monorepo-safe, hard timeout); `sam` gives full Linux-runtime
  fidelity; `aws` invokes the real deployed function (hybrid debugging;
  boto3 via the optional `aws` extra, retries off so a side-effecting invoke
  is never silently retried). Switch per target via config.
- **Tools registered directly, not via FastMCP mount/namespace.** Each
  `(target, tool)` becomes a `GatewayTool` named `target___tool` with the
  tool's explicit JSON Schema and a closure that dispatches into the target.
  This gives exact AgentCore naming with no dependence on FastMCP's namespace
  separator internals. One exception: `aws-gateway` passthrough targets set
  `Target.prefix_tools = False` and register the remote gateway's
  already-prefixed names **verbatim** (re-prefixing would double them);
  build and `lcgw sync` reject name collisions instead of shadowing.
- **boto3 is optional.** The core gateway stays AWS-SDK-free; the real-AWS
  passthrough features gate their imports through
  `localcore_gateway.aws_deps` so a missing extra fails with the install
  command in the message.
- **Arguments are always validated, results only on request.** That is what the
  real gateway was [measured to do](aws-observed-behavior.md), so
  `server.contract_checks`, which covers results, defaults to off. The MCP SDK's wire layer would independently hard-error
  on output-schema violations; the gateway bypasses that (results are sent
  as full CallToolResults — viable because fastmcp is pinned `<3.5`) so the
  default stays faithful and one switch controls the checks. Note the
  python MCP SDK's *client* also validates results on its own — that's the
  consuming agent's stack, out of the gateway's hands.

## Known limitations

- `native` is process-isolated but **not a security sandbox** (no
  filesystem/network jail); it serializes invokes per target (one warm
  environment — no concurrent-environment scaling).
- `sam` per-invoke logs surface in the `sam local` console (out-of-band for
  the Invoke API), so that backend reports only an invoke summary.
- AgentCore's builtin semantic tool search
  (`x_amz_bedrock_agentcore_search`) is intentionally not implemented.
- All four real target types are implemented — Lambda, OpenAPI, Smithy, and
  MCP-passthrough (plus local-only mock targets). OpenAPI builds
  tool schemas and requests itself, because AWS's differ from FastMCP's;
  outbound auth is static API key (header/query),
  bearer or SigV4 (no OAuth 2LO). Smithy accepts any restJson1 model locally
  (AWS restricts custom models to AWS services), requires `base_url` (no
  endpoint rule sets), and sends proper restJson1 requests where AWS's are not.
- The hybrid features (`type: aws-gateway`, `lambda.backend: aws`) talk to
  real AWS and have no AgentCore analog as *local* concepts; they need the
  `aws` extra and credentials, and inherit AWS-side behavior (cold starts,
  IAM, service quotas) that is out of this project's hands.
- MCP-passthrough keeps one persistent upstream `Client` session (opened
  lazily on first call); a call that hits a dead session (upstream
  restart/dropped connection) fails as a tool error, then the session is
  re-opened on a later call. Upstream catalog changes (tools, prompts,
  resources) are picked up via `lcgw sync`, not automatically. Outbound auth
  (streamable HTTP mode) reuses the OpenAPI targets' engine — static
  headers, bearer, an API key in a header/query param, or SigV4. The stdio
  `command` mode is a local-only convenience with no AgentCore analog.
- Invocation history (`lcgw tail`) is an in-memory ring buffer
  (`server.history` entries, 4 KB per args/payload preview) — no
  persistence, gone on restart. It records tool calls only; `prompts/get`
  and `resources/read` passthroughs are not recorded.
- Propagated values are sent with `tools/call`, `prompts/get` and
  `resources/read`, not with the `initialize` of the shared upstream session.
  This includes an `Authorization` header from an interceptor.
- Interceptors: no `context.identity` (there is no inbound auth), and one run at
  a time per function with the `native` backend.
- Sessions are the MCP SDK's in-memory ones: no per-user scoping and no
  1-hour timeout emulation (AWS scopes sessions per authenticated user).
  URL-mode `elicitation/create` passthrough is unsupported (the `-32042`
  error form is forwarded); with concurrent calls through one MCP target,
  upstream log/elicitation/sampling traffic routes to the most recent
  in-flight caller.
