# Configuration reference

The gateway is driven by one YAML file (`-c path/to/config.yaml`). It is parsed
into validated pydantic models (`localcore_gateway.config`). Paths are resolved relative to
the **config file's directory** unless absolute.

Full working example: [`examples/config.yaml`](../examples/config.yaml).

Editor support: `lcgw schema --output gateway.schema.json` emits this file's
JSON Schema; point the yaml-language-server at it with a
`# yaml-language-server: $schema=./gateway.schema.json` modeline for
completion and inline validation. `lcgw preflight` additionally checks a
config against real-AgentCore deploy constraints (see [cli.md](cli.md)).

## Environment variable expansion

`${VAR}` in any string value is replaced with the environment variable `VAR`
when the config is loaded — the local analog of AgentCore's credential
providers: secrets stay out of the config file. A reference to an **unset**
variable is a config error (so a placeholder is never sent as a credential).
Escape with `$${VAR}` to get a literal `${VAR}`; bare `$VAR` (no braces) is
left untouched. Expansion applies to the config file itself only — not to
files it references (`spec_file`, `tool_schema_file`, `env_file`).

## Top level (`GatewayConfig`)

| Key | Type | Default | Notes |
|---|---|---|---|
| `server` | object | see below | HTTP server / MCP endpoint |
| `interceptor_configurations` | list | `[]` | Lambda functions run on every request and response ([below](#interceptor_configurations-interceptorconfigurations)) |
| `targets` | list | `[]` | gateway targets; each is `type: lambda`, `type: openapi`, `type: smithy`, `type: mcp`, `type: aws-gateway`, or `type: mock` (mixable) |

A misspelled key is ignored, with a warning in the log that names it. Top-level
or nested keys starting with `x-` are ignored silently, e.g. to hold YAML anchors.

## `server` (`ServerConfig`)

| Key | Type | Default | Notes |
|---|---|---|---|
| `name` | string | `localcore-gateway` | |
| `host` | string | `127.0.0.1` | |
| `port` | int | `8080` | |
| `path` | string | `/mcp` | |
| `stateless` | bool | `false` | serving mode (below). **Default changed in 0.x**: sessions + SSE |
| `history` | int | `1000` | invocation-history ring buffer size (backs `lcgw tail` / `GET /-/invocations`) |
| `contract_checks` | `off` \| `warn` \| `error` | `off` | validate tool results against the declared output schemas (below) |
| `exception_level` | `DEBUG` \| `NONE` | `DEBUG` | detail of the errors clients get, AgentCore's `exceptionLevel` (below). AWS's API default corresponds to `NONE` |
| `supported_versions` | list of `2025-03-26`, `2025-06-18`, `2025-11-25` | – (all) | MCP protocol versions clients may use, AgentCore's `supportedVersions` (below). AWS's default is `2025-03-26` only |
| `instructions` | string | – | instructions clients get on `initialize`, AgentCore's `protocolConfiguration.mcp.instructions` |
| `tools_page_size` | int | `30` | entries per page of `tools/list` and the other lists (below); `0` returns all at once |

### `stateless` — serving mode

Since May 2026 a real gateway can maintain **stateful MCP sessions**
(`Mcp-Session-Id` issued on initialize) and **stream responses over SSE**. It has
to be created with
[`sessionConfiguration`](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-sessions.html) and
[`streamingConfiguration.enableResponseStreaming`](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-mcp-streaming.html)
for that.

- `stateless: false` (the default) reproduces a gateway with both. Mid-call
  progress and logging notifications, elicitation and sampling need them.
  `lcgw preflight` reminds you of the two settings if `stateless` is not set.
- `stateless: true` reproduces a gateway with neither: buffered JSON responses,
  no sessions (mid-call notifications are buffered away; elicitation/sampling
  passthrough is rejected).

AWS's two settings are independent; here one switch sets both.

> **Breaking default (0.x):** older versions always served stateless.
> Set `server: { stateless: true }` to restore the old behavior exactly.

Fidelity notes: AWS scopes sessions per authenticated user with a 1-hour
default timeout; this local gateway has no inbound auth, so sessions are
the SDK's in-memory ones — no per-user scoping or timeout emulation.

Forward note: the MCP spec's
[2026-07-28 release](https://blog.modelcontextprotocol.io/posts/2026-07-28-release-candidate/)
(final July 28, 2026) removes `Mcp-Session-Id`, the initialize handshake,
and protocol-level sessions entirely (server-initiated interactivity becomes
an InputRequiredResult/requestState retry pattern). The real gateway accepts
that version if it is configured. The MCP SDK used here ends at 2025-11-25, so
this gateway cannot serve it yet.

### `supported_versions` — protocol versions

The analog of AgentCore's
[`protocolConfiguration.mcp.supportedVersions`](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_MCPGatewayConfiguration.html):

```yaml
server:
  supported_versions: [2025-03-26, 2025-06-18, 2025-11-25]
```

- **Not set** (the default), clients may use every version the MCP SDK knows,
  2024-11-05 included. A real gateway created without `supportedVersions`
  accepts **2025-03-26 only**; `lcgw preflight` reminds you of that.
- `initialize` answers with the requested version if it is listed, otherwise
  with the newest one listed.
- Any other request in a version that is not listed gets HTTP 400 and JSON-RPC
  error `-32600`, `Unsupported protocol version: ...`. Without an
  `MCP-Protocol-Version` header a request counts as 2025-03-26.
- `2026-07-28` is a config error: AWS supports it, this gateway does not yet.

### `tools_page_size` — paging of the lists

Like the real gateway, `tools/list` returns 30 tools at a time, ordered by full
name, with a `nextCursor` while there are more. `prompts/list`, `resources/list`
and `resources/templates/list` do the same. A client that ignores the cursor
sees the first page only, here as on AWS. `tools_page_size: 0` turns paging off,
like AgentCore's `disableMcpListToolsPagination: true`; other sizes have no AWS
analog and help to test a client's paging with few tools.

### `contract_checks` — catching schema drift locally

A local dev aid, **off by default for fidelity**: the real gateway does not
validate results, and neither does this stack by default (note: the python MCP
SDK's *client* validates the results of MCP targets on its own — that's the
consumer's stack, not the gateway). With checks on, successful results are
validated against `outputSchema`, when declared:

- `warn` — the payload still passes through, but a WARNING is logged and the
  invocation record gets a `contract_violation` field (`lcgw tail` marks the
  line with `[contract: ...]`).
- `error` — the call returns the standard error envelope with
  `errorType: "ContractViolation"` instead of the result.

Arguments are validated against `inputSchema` before the target is called,
**whatever this setting says**, because the real gateway does that too. The
caller gets AWS's error text (`ValidationException - Parameter validation
failed: ...`, see [aws-observed-behavior.md](aws-observed-behavior.md#arguments)).

### `exception_level` — error detail for clients (`exceptionLevel`)

AWS returns detailed errors only from gateways created with `exceptionLevel:
DEBUG`
([debug messages](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-debug-messages.html)).
Its API leaves that off unless you ask for it; **the default here is `DEBUG`**.
Set `NONE` to see what your agent makes of the errors it gets from a gateway
without debugging.

- `DEBUG` — a failed tool call returns the full error (for a Lambda, the
  envelope with its stack trace) as text, and again in `_meta.debug` (not for
  HTTP 5xx answers to OpenAPI targets and error answers to Smithy targets, as
  on AWS).
- `NONE` — it returns `isError: true` with exactly
  `An internal error occurred. Please retry later.` The detail goes to the
  gateway's log and the invocation history (`lcgw tail`) only.

This covers every failure the gateway reports for a target, whatever its type:
function errors, HTTP errors, unreachable or timed-out backends, and the canned
errors of mock targets, which stand in for these. `lcgw invoke` always shows the detail.

Not covered:

| Case | `DEBUG` | `NONE` |
|---|---|---|
| Invalid arguments ([measured](aws-observed-behavior.md#arguments)) | detailed, no `_meta.debug` | same |
| `mcp`, `aws-gateway`: the upstream answers with a JSON-RPC error, an HTTP error or something unreadable ([measured](aws-observed-behavior.md#mcp-server-targets) for JSON-RPC errors, 401 and 403) | the upstream's message, no `_meta.debug`. For `prompts/get` and `resources/read` a JSON-RPC error | same |
| Unknown tool, prompt or resource name ([measured](aws-observed-behavior.md#unknown-names)) | JSON-RPC error `-32602` | same |
| `isError: true` result of an upstream MCP server (`mcp`, `aws-gateway`) | unchanged | unchanged: it is the tool's own answer |
| URL elicitation (JSON-RPC error `-32042`) | forwarded | forwarded: the client has to act on it |
| `ContractViolation` from `contract_checks: error` | detailed | generic message |
| `prompts/get`, `resources/read`: any other failure (unreachable, timeout) | JSON-RPC error with the detail | JSON-RPC error `-32603` with the generic message |

An upstream error with code `-32000` counts as "any other failure": the MCP
SDK reports a dropped connection with the same code.

The MCP endpoint is `http://{host}:{port}{path}`. The server also exposes a
small local **admin surface** outside the MCP path — `POST /-/sync` (target
re-sync) and `GET /-/invocations` (invocation history) — used by `lcgw sync`
/ `lcgw tail` (see [cli.md](cli.md)). It is local-only and unauthenticated by
design, and has no AWS analog (AgentCore's control plane is a separate API).

There is **no inbound authentication** (this is a local dev tool). Bind to
loopback only; front it with your own proxy/auth if you must expose it. See
[connecting-agents.md](connecting-agents.md#authentication).

`targets` is a list; each entry is discriminated by `type` (`lambda`,
`openapi`, `smithy`, `mcp`, `aws-gateway`, or `mock`). You can mix any of
these.

## A Lambda target (`type: lambda`)

| Key | Type | Default | Notes |
|---|---|---|---|
| `type` | `lambda` | `lambda` | |
| `name` | string | required | tools are exposed as `<name>___<tool>` |
| `lambda` | object | required | the Lambda behind this target (below) |
| `tools` | list | `[]` | inline tool specs (below) |
| `tool_schema_file` | string | – | path to a JSON file of tool specs (AgentCore `toolSchema.inlinePayload` shape) — a **list** or a **single** tool-spec object. Merged with `tools`; inline wins on name clash. Relative to the config dir |
| `metadata_configuration` | object | – | headers and query parameters to propagate ([below](#metadata_configuration-metadataconfiguration)) |

At least one of `tools` / `tool_schema_file` is required.

## An OpenAPI target (`type: openapi`)

A REST API's OpenAPI spec becomes MCP tools. **Faithful to AgentCore**: the
tool name is each operation's `operationId` **verbatim** (operationId is
**required** on every operation — a missing one is a config error), and the
spec's own `securitySchemes` are ignored — outbound auth is configured here.
Tool schemas and requests follow what AWS was
[measured to do](aws-observed-behavior.md#openapi-targets) with OpenAPI 3.0 and
3.1 specs: `$ref`s inlined, a parameter and a body property of the same name as
one argument, arrays in a query comma-joined.

| Key | Type | Default | Notes |
|---|---|---|---|
| `type` | `openapi` | `openapi` | |
| `name` | string | required | tools are `<name>___<operationId>` |
| `spec` | object | – | inline OpenAPI 3.0/3.1 spec |
| `spec_file` | string | – | path to a spec (JSON/YAML), relative to the config dir |
| `base_url` | string | spec `servers[0].url` | override the API base URL |
| `timeout_sec` | float | `30.0` | per-request timeout |
| `auth` | object | `{type: none}` | outbound auth (below) |
| `metadata_configuration` | object | – | headers and query parameters to propagate ([below](#metadata_configuration-metadataconfiguration)) |

Exactly one of `spec` / `spec_file` is required.

### `auth` (`OpenAPIAuthConfig`) — outbound

| Key | Type | Default | Notes |
|---|---|---|---|
| `type` | `none` \| `apikey` \| `bearer` \| `sigv4` | `none` | |
| `in` | `header` \| `query` | `header` | where the API key goes (`apikey`) |
| `name` | string | `X-API-Key` | header/query param name (`apikey`) |
| `value` | string | – | the key / token (required for `apikey` / `bearer`) |
| `service` | string | – | `sigv4` (**required**): the signing scope — the AWS service behind the target, e.g. `execute-api`, `lambda` |
| `region` | string | profile chain's region | `sigv4`: signing region (AWS: the gateway's region); no region anywhere is a startup error |
| `profile` | string | default credential chain | `sigv4`: AWS profile (local-only) |

`bearer` sends `Authorization: Bearer <value>`. OAuth 2LO is not supported
(intentionally out of scope locally).

`sigv4` is AgentCore's
[`iamCredentialProvider`](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-outbound-auth.html):
every request is signed for `service` in `region`, body included. AWS signs
with the gateway's service role; here the credentials come from `profile` or
the default chain, so they may be allowed more or less than that role. Missing
credentials are a startup error. Requires the `aws` extra
(`pip install 'localcore-gateway[aws]'`).

```yaml
    auth: { type: sigv4, service: execute-api, region: us-east-1 }
```

```yaml
targets:
  - type: openapi
    name: weather
    spec_file: openapi.yaml
    # ${KEY} is expanded from the environment at load time (see
    # "Environment variable expansion" above).
    auth: { type: apikey, in: header, name: X-API-Key, value: "${KEY}" }
```

## An MCP-passthrough target (`type: mcp`)

Another MCP server's **whole catalog**, proxied: tools, prompts
(`prompts/list`), and resources (`resources/list` +
`resources/templates/list`) — the same set the real gateway indexes from an
MCP server target
([devguide](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-target-MCPservers.html)).
Remote tool names are used **verbatim**; the gateway adds the `<name>___`
prefix uniformly (same as the other target types). **Faithful to AgentCore**
for the `url` mode: the real gateway only ever speaks streamable HTTP to the
upstream server. The `command` (stdio) mode is a **local-only convenience**
with no AWS analog — it spawns a local MCP server subprocess instead of
requiring one to already be listening over HTTP.

Exactly one of `url` / `command` is required.

| Key | Type | Default | Notes |
|---|---|---|---|
| `type` | `mcp` | `mcp` | |
| `name` | string | required | tools are `<name>___<tool>` |
| `url` | string | – | upstream MCP server endpoint (streamable HTTP). Mutually exclusive with `command` |
| `headers` | map<str,str> | `{}` | static headers sent with every request (`url` mode only) |
| `auth` | object | `{type: none}` | outbound auth (below); `url` mode only |
| `command` | string | – | command to spawn a local MCP server over stdio: a PATH command (e.g. `python3`), or a path resolved against the config dir with symlinks **not** followed (same rule as `lambda.python` — a venv's `bin/python` must stay a venv path). Mutually exclusive with `url` |
| `args` | list[string] | `[]` | arguments passed to `command` (`command` mode only). Opaque to the gateway: script paths in here are resolved by the **child**, relative to its `cwd` |
| `env` | map<str,str> | `{}` | extra environment variables for the subprocess (`command` mode only) |
| `env_file` | string | – | `.env`-style file (KEY=VALUE per line) merged into the subprocess env; `env` overrides it (`command` mode only). Relative to the config dir |
| `cwd` | string | – | subprocess working directory (`command` mode only), relative to the config dir; **defaults to the config dir** |
| `timeout_sec` | float | `30.0` | per-request timeout |
| `tools` | list[string] | `[]` | optional allowlist of upstream tool names to expose; unlisted tools are hidden. A name not found on the upstream server is a config-time error. **Tools only** — prompts/resources are never filtered |
| `resource_priority` | int (0–1000) | `1000` | AgentCore `resourcePriority` analog (same range and default): when several targets expose the same resource URI, the **lowest** value serves it (below) |
| `metadata_configuration` | object | – | headers and query parameters to propagate ([below](#metadata_configuration-metadataconfiguration)) |

Validation rejects mixed-mode fields rather than silently ignoring them:
`headers` / `auth` / `metadata_configuration` require `url` (stdio has no
HTTP headers); `env` / `env_file` / `cwd` require `command` (not applicable to `url`).

### Tool metadata & results

Both pass through as the upstream sent them:

- **Catalog:** each tool's `title`, `annotations`, `icons` and `_meta` are
  exposed along with its description and schemas; a change to any of them
  counts as `updated` on `lcgw sync`.
- **Results:** every content block (text, image, audio, embedded resource,
  resource link) in order, `structuredContent`, `_meta` and `isError`. For
  tools with an output schema the gateway adds its own `lcgw` key to `_meta`.
  `lcgw invoke` and `lcgw tail` show a reduced view: the structured content,
  else the joined text.
- A JSON-RPC error of the upstream becomes an `isError` result reading
  `McpException - MCP invocation failed: <message>`, as on AWS.
- Errors the gateway itself raises (upstream unreachable, timeout, contract
  violation) are still a JSON `{"errorMessage", "errorType"}` text block, or
  the generic message with [`exception_level: NONE`](#exception_level--error-detail-for-clients-exceptionlevel).

### Prompts & resources passthrough

If the upstream advertises the capabilities, its prompts and resources
(including templates) join the catalog; upstreams without them behave
exactly as before. `prompts/get` and `resources/read` are proxied **live**
to the upstream over the same persistent session as tools.

- **Prompts** are named `<name>___<prompt>` — the convention AWS documents
  for prompts as well as tools
  ([prompts/get](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-using-mcp-prompts-get.html)).
  Prompt-name collisions are errors, like tool names.
- **Resource URIs are verbatim** — AWS: "The original URI from the MCP
  server is returned as-is"
  ([resources/list](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-using-mcp-resources-list.html)).
  When several targets expose the **same URI**, the target with the lowest
  `resource_priority` serves it, per AWS's documented `resourcePriority`
  routing
  ([resources/read](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-using-mcp-resources-read.html)).
  Range (0–1000) and default (1000, i.e. last) are
  [AWS's](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_McpServerTargetConfiguration.html).
  AWS documents no tie-break (we serve the first target in config order and
  log a WARNING). Ownership is re-evaluated on `lcgw sync`.
- **Caution (from AWS's docs, and true here too):** resource URIs come from
  the downstream server unvalidated — don't auto-fetch untrusted URIs, they
  can point anywhere (SSRF).

**Subprocess environment (`command` mode):** the child does **not** inherit
the gateway's full environment. The MCP SDK spawns it with only a safe
default subset (`HOME`, `PATH`, `SHELL`, `TERM`, `USER`, `LOGNAME` on POSIX),
plus `env_file` then inline `env` merged on top (inline wins). Anything else
the server needs must be passed explicitly.

### Mid-call passthrough: progress, logging, elicitation, sampling

Matching the real gateway, an MCP target relays the interactive parts of a
tool call, not just the result:

- **Progress notifications**
  ([progress](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-mcp-progress.html)):
  upstream `ctx.report_progress` re-emits to the calling client as it
  arrives, keyed to the caller's own `progressToken` (no token → dropped,
  standard MCP semantics).
- **Logging notifications**
  ([logging](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-mcp-logging.html)):
  upstream log messages forward to the caller with their level preserved.
- **Elicitation**
  ([elicitation](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-mcp-elicitation.html)):
  a downstream server's form-mode elicitation request travels up to YOUR
  client (raw `requestedSchema`, forwarded 1:1) and the answer back down.
  URL mode works in its error form: when the upstream fails the call with
  JSON-RPC error `-32042` (URL elicitation required), your client gets that
  error with the URL, elicitation ID and the elicitation's `message`. As on
  AWS, only the first URL elicitation is forwarded and the error's own
  message is replaced by a generic one. **URL-mode `elicitation/create`
  requests are not supported** (documented limitation).
- **Sampling**
  ([sampling](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-mcp-sampling.html)):
  a downstream `sampling/createMessage` request is relayed to your client's
  LLM and the completion returned downstream.

These need the default session/SSE serving mode (`server.stateless: false`,
above): in stateless mode notifications are buffered away and
elicitation/sampling requests fail with a "requires sessions" error (the
`-32042` error works in both modes). Outside a gateway request (`lcgw
invoke`, direct target calls) notifications are dropped silently. With
**concurrent** calls through one target, upstream log/elicitation/sampling
traffic routes to the most recent in-flight caller (a local simplification;
the real gateway scopes by user session).

### `auth` (`OpenAPIAuthConfig`) — outbound, `url` mode only

Reuses the same shape **and** engine as the OpenAPI target's `auth` (see
above): bearer, a static API key in a header or query param, or `sigv4`. It is
applied to every request the MCP client transport makes, so query-param keys
work here too, and with `sigv4` the whole session is signed: `initialize`,
notifications, the GET stream and the closing DELETE, not only calls. For an
MCP server hosted on AgentCore Runtime, `service` is `bedrock-agentcore`.

```yaml
targets:
  # remote, streamable HTTP (AgentCore-faithful)
  - type: mcp
    name: mytools
    url: http://127.0.0.1:9000/mcp
    auth: { type: bearer, value: "${TOKEN}" }   # expanded from the environment
    tools: [tool_a, tool_b]   # optional allowlist

  # local, stdio (convenience only; no AWS analog)
  - type: mcp
    name: localtools
    command: python       # PATH command; a path would resolve against this file's dir
    args: [server.py]     # run by the child in its cwd (default: this file's dir)
    env: { FOO: bar }
    env_file: local.env   # optional; inline `env` wins
```

**Known limitations:**

- Invocation keeps one persistent upstream session (opened lazily on first
  call). If it dies (upstream restart, dropped connection), the call that
  hits the dead session fails — surfaced as a tool error — and the session is
  re-opened on a later call once the client has noticed the death.
- Discovery (tools, prompts, resources) happens at construction, connecting
  and disconnecting separately from the persistent invocation session; for
  `command` (stdio) mode this means the subprocess is spawned twice (once at
  startup for discovery, once lazily on first call for invocation). Upstream
  catalog changes after startup are not picked up automatically — run
  `lcgw sync` (the SynchronizeGatewayTargets analog; see [cli.md](cli.md))
  to re-discover without a restart.
- The invocation history (`lcgw tail`) records tool calls only;
  `prompts/get` and `resources/read` are not recorded.

## An AWS-gateway passthrough target (`type: aws-gateway`)

A **real deployed AgentCore Gateway**, proxied into the local one. No AWS
analog as a target type — it exists purely for **hybrid debugging**: run the
one target you're developing locally (any type above) while every other tool
of your production toolset passes through to the deployed gateway, all
behind one local MCP endpoint your agent points at. Requires the `aws` extra
for `sigv4` auth (`pip install 'localcore-gateway[aws]'`).

**Naming:** the deployed gateway's tools and prompts already carry
AgentCore's `remoteTarget___name` form and are exposed **verbatim** — no
local `<name>___` prefix (re-prefixing would double it). `name` is for
identification/logging only (`lcgw sync --target`, log lines). A tool or
prompt name collision with any other target is an error: at build a
`ValueError`, at `lcgw sync` that target's error in the response (resolve
the collision and restart). Resource URIs follow the same priority routing
as `mcp` targets (above).

| Key | Type | Default | Notes |
|---|---|---|---|
| `type` | `aws-gateway` | `aws-gateway` | |
| `name` | string | required | identification/logging only; tools are NOT prefixed |
| `url` | string | required | the deployed gateway's MCP endpoint (streamable HTTP) |
| `headers` | map<str,str> | `{}` | static headers sent with every request |
| `auth` | object | `{type: none}` | `bearer` or `sigv4` (below) |
| `timeout_sec` | float | `30.0` | per-request timeout |
| `tools` | list[string] | `[]` | optional allowlist of remote tool names (already-prefixed form). Tools only — prompts/resources are never filtered |
| `resource_priority` | int (0–1000) | `1000` | same semantics as on `mcp` targets |
| `metadata_configuration` | object | – | headers and query parameters to propagate ([below](#metadata_configuration-metadataconfiguration)) |

Everything else (eager discovery of tools/prompts/resources, one persistent
re-opened session, `lcgw sync` re-discovery, error mapping) behaves exactly
like an `mcp` target.

### `auth` (`AWSGatewayAuthConfig`)

| Key | Type | Default | Notes |
|---|---|---|---|
| `type` | `none` \| `bearer` \| `sigv4` | `none` | |
| `value` | string | – | the token (required for `bearer`) — OAuth/JWT-configured gateways |
| `region` | string | profile chain's region | `sigv4`: signing region; no region anywhere is a startup error |
| `profile` | string | default credential chain | `sigv4`: AWS profile |

`sigv4` (IAM-configured gateways) SigV4-signs every request for the
`bedrock-agentcore` service via botocore, body hash included.

```yaml
targets:
  - type: aws-gateway
    name: prod
    url: https://<gateway-id>.gateway.bedrock-agentcore.us-east-1.amazonaws.com/mcp
    auth: { type: sigv4, region: us-east-1 }
```

Full hybrid workflow example: [`examples/hybrid_config.yaml`](../examples/hybrid_config.yaml).

## A mock target (`type: mock`)

Tools declared entirely in config with **canned outcomes** — develop and
test the agent before the real tools exist, then swap the target type
without touching the agent. **Local-only, no AWS analog.** Static for
`lcgw sync` purposes.

| Key | Type | Default | Notes |
|---|---|---|---|
| `type` | `mock` | `mock` | |
| `name` | string | required | tools are exposed as `<name>___<tool>` |
| `tools` | list | required, non-empty | mocked tools (below) |

Each tool is a normal [ToolSpec](#a-tool-toolspec) (name / description /
`inputSchema` / `outputSchema`) plus **exactly one** of:

| Key | Type | Notes |
|---|---|---|
| `response` | any YAML value | handled like a Lambda function's [return value](lambda-handlers.md#return-values--mcp-result) (`response: null` is a valid canned value) |
| `error` | `{message, type}` | returned as the standard error envelope (`errorMessage`/`errorType`); `type` defaults to `MockError` |

Arguments are validated against `inputSchema`, then ignored.

```yaml
targets:
  - type: mock
    name: billing
    tools:
      - name: invoice
        description: Canned invoice while the real tool is being built.
        inputSchema:
          type: object
          properties: { order_id: { type: string } }
        response: { total: 12.5, currency: USD }
      - name: refund
        error: { message: refunds not implemented yet, type: NotImplemented }
```

Pairs well with [`localcore_gateway.testing`](testing.md) for pytest use.

## A Smithy target (`type: smithy`)

A **Smithy 2.0 model**'s operations become MCP tools — the last of the real
gateway's target types
([devguide](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-building-smithy-targets.html)).
**Faithful to AgentCore**: the model is the Smithy 2.0 **JSON AST**
(`{"smithy": "2.0", "shapes": {...}}`), the service must use
`aws.protocols#restJson1` (the only supported protocol — restXml, awsJson,
awsQuery, ec2Query and streaming operations are rejected by the real gateway
and by us, at build time), and models are capped at **10 MB** (build error
here; `lcgw preflight` flags it as ERROR too). The tool name is the
operation's **shape name without its namespace**
(`example.weather#GetCurrentWeather` → `weather___GetCurrentWeather`) — the
Smithy analog of the verbatim `operationId`.

Local divergences (deliberate, for a dev tool): **any** restJson1 model is
accepted, while AWS restricts custom models to AWS services and ships
[built-in models](https://github.com/aws/api-models-aws); and `base_url` is
**required** because endpoint rule sets are not implemented locally.

| Key | Type | Default | Notes |
|---|---|---|---|
| `type` | `smithy` | `smithy` | |
| `name` | string | required | tools are `<name>___<OperationName>` |
| `model` | object | – | inline Smithy 2.0 JSON AST |
| `model_file` | string | – | path to a JSON AST file (JSON only), relative to the config dir. Exactly one of `model` / `model_file` |
| `base_url` | string | required | the service endpoint (no endpoint rule sets locally) |
| `timeout_sec` | float | `30.0` | per-request timeout |
| `auth` | object | `{type: none}` | outbound auth (below) |
| `metadata_configuration` | object | – | headers and query parameters to propagate ([below](#metadata_configuration-metadataconfiguration)) |

**Schema conversion**, as [measured on AWS](aws-observed-behavior.md#smithy-targets):
structures (member `smithy.api#documentation` / `#required` respected),
primitives, lists, maps, enums (`enumValue`s), timestamps (`string`/`date-time`,
sent as given), blobs (`string`, sent as given). Unions, documents and recursive
references become a bare `{}`. The members of an `httpPayload` structure are
arguments of their own, and `httpQueryParams` members are left out. Streaming
members are rejected per operation at build time — loudly, not skipped.

**Invocation (restJson1 bindings):** `httpLabel` members interpolate the URI
path, `httpQuery`/`httpQueryParams` become query params, `httpHeader` / `httpPrefixHeaders`
headers, `httpPayload` the raw body, and every unbound member goes into the
JSON request body under its `jsonName`. AWS's own requests break these rules in
places; `lcgw preflight` names the operations that may therefore work here and
fail there. Response keys are returned as received, and error responses become
`DependencyFailedException - {...}`.
Static for `lcgw sync` purposes (the model is config; restart to re-read).

### `auth` (`SmithyAuthConfig`)

Same keys and behavior as the [OpenAPI target's `auth`](#auth-openapiauthconfig--outbound).
`none` / `apikey` / `bearer` are for local test servers; `sigv4` is for real
AWS, with `service` naming the AWS service the model fronts. (In AWS, Smithy
targets take no `iamCredentialProvider`, so there is no `service` to set.)

```yaml
targets:
  - type: smithy
    name: weather
    model_file: weather.json          # Smithy 2.0 JSON AST
    base_url: http://127.0.0.1:9100   # local test server...
    # base_url: https://lambda.us-east-1.amazonaws.com   # ...or real AWS:
    # auth: { type: sigv4, region: us-east-1, service: lambda }
```

## `lambda` (`LambdaFunctionConfig`)

| Key | Type | Default | Applies to |
|---|---|---|---|
| `backend` | `native` \| `sam` \| `aws` | `native` | – |
| `handler` | string | – | **native** (required): `module.func` or `path/to/file.py:func` |
| `code_root` | string \| list[string] | config file dir | **native**: dir(s) prepended to `sys.path`. Relative paths resolve against the config dir |
| `python` | string | gateway's interpreter | **native**: Python executable for this target's worker (a path relative to the config dir, or a PATH command like `python3.12`). Path form is made absolute but **symlinks are not followed** (a venv's `bin/python` is a symlink — following it would lose the venv). Lets each target run under its own venv → its own deps + version |
| `sam_endpoint` | string | `http://127.0.0.1:3001` | **sam** |
| `sam_function` | string | – | **sam** (required): logical name in the SAM template |
| `aws_function` | string | – | **aws** (required): deployed function name or full ARN |
| `aws_profile` | string | default credential chain | **aws**: AWS profile for the boto3 session |
| `function_name` | string | `local-function` | native/sam (→ `context.function_name`) |
| `memory_mb` | int | `128` | native/sam (→ `context.memory_limit_in_mb`) |
| `timeout_sec` | float | `30.0` | all (native hard-kills the worker; aws: the boto3 read timeout) |
| `env` | map<str,str> | `{}` | native/sam (process env during invoke) |
| `env_file` | string | – | **native**: `.env`-style file merged into the invoke env; `env` overrides it. Relative to the config dir |
| `propagated_headers_encoding` | `JSON_NESTED` \| `JSON_STRING` | `JSON_NESTED` | all: form of the propagated fields in the client context (AgentCore `propagatedHeadersEncoding`; see [lambda-handlers.md](lambda-handlers.md#propagated-headers-and-query-parameters)) |
| `region` | string | `us-east-1` | native/sam: ARN / `AWS_REGION`; **aws**: the boto3 client region, by default the one in the function's ARN, else the profile chain's region |

Validation: `backend: native` requires `handler`; `backend: sam` requires
`sam_function`; `backend: aws` requires `aws_function`.

### `backend: aws` — invoke a REAL deployed function

The gateway runs locally, the handler is your **deployed** Lambda (hybrid
debugging; nothing emulated). Requires the `aws` extra
(`pip install 'localcore-gateway[aws]'` — a clear error tells you if it's
missing) and AWS credentials (`aws_profile` or the default chain). Same
AgentCore contract as the other backends — event = tool arguments,
`bedrockAgentCoreToolName` via the standard Lambda ClientContext — plus
`LogType: Tail`, so the invocation's last 4 KB of CloudWatch logs surface in
the usual logs channel (`lcgw invoke` stderr, `lcgw tail`). Retries are
**disabled** (`max_attempts: 0`): a tool invoke is side-effecting, and
botocore's silent retry-on-timeout could double-invoke it.

## `metadata_configuration` (`MetadataConfiguration`)

Per target, which parts of the client's HTTP request reach the target and
which response headers come back: AgentCore's `metadataConfiguration`
([devguide](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-headers.html)).
**Nothing is propagated unless listed here.** Available on every target type
except `mock`.

| Key | Type | Default | Notes |
|---|---|---|---|
| `allowed_request_headers` | list[string] | `[]` | client request headers sent on to the target |
| `allowed_response_headers` | list[string] | `[]` | target response headers returned to the client. No effect on Lambda targets, whose results have no headers |
| `allowed_query_parameters` | list[string] | `[]` | query parameters of the gateway URL (`/mcp?version=2`) sent on to the target |

```yaml
targets:
  - type: openapi
    name: orders
    spec_file: orders.yaml
    metadata_configuration:
      allowed_request_headers: [x-tenant-id, x-correlation-id]
      allowed_response_headers: [x-rate-limit-remaining]
      allowed_query_parameters: [version]
```

Lambda targets receive the values in the client context
([lambda-handlers.md](lambda-handlers.md#propagated-headers-and-query-parameters)),
all others as HTTP headers and query parameters.

**AWS's rules, checked when the config is loaded:**

- Names of letters, digits, `-` and `_`; up to 100 characters for headers, 40
  for query parameters. (AWS documents the character set for headers only; we
  apply it to query parameters too.)
- No header names that differ only in case. More than 10 entries per list, the
  documented maximum, is only a `lcgw preflight` warning: AWS accepted 11.
- No header from AWS's
  [restricted list](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-headers.html#gateway-headers-restrictions)
  (`Authorization`, `Cookie`, `Content-Type`, `X-Forwarded-For`, …), and no
  `X-Amzn-*` except `X-Amzn-Bedrock-AgentCore-Runtime-Custom-*`.
- No request header that carries the target's API key or that an operation in
  its OpenAPI spec or Smithy model declares. We also reject the API key's
  query parameter, and the headers SigV4 sets on targets that use it.

**At request time:**

- Header and query parameter names match case-insensitively and are passed on as
  the client spelled them. Of several with the same name, the first wins.
- For Lambda targets the client context, propagated values included, may be at
  most 3583 characters of JSON. More fails the call, as on AWS
  ([details](aws-observed-behavior.md#header-and-query-parameter-propagation)).
- Client headers with an underscore in the name are dropped, as on AWS.
- Header values, in both directions, may be at most 4 KB of printable ASCII.
  AWS does not document what happens to others. Our choice: the header is
  **left out**, the call goes ahead, and a WARNING names the header.
- A client value never replaces one the request already has: tool arguments,
  static `headers`, `auth`, or the query of the target URL.
- Cookies a target sets in response to a call with propagated values are
  discarded, so they are not sent with other callers' requests.
- With SigV4 auth, propagated values are part of the signature.
- MCP targets send the values with `tools/call`, `prompts/get` and
  `resources/read`. Discovery, `lcgw sync` and the `initialize` of the upstream
  session, which all callers share, carry none. `Mcp-Session-Id`,
  `Mcp-Protocol-Version` and `Last-Event-ID` belong to a single connection and
  are not propagated to or from MCP targets even if listed.
- `lcgw invoke` and direct calls have no HTTP request and propagate nothing.

**Response headers and streaming.** An SSE response normally starts before the
tool runs. If any target lists `allowed_response_headers`, the gateway holds
the start back until the first event, usually the result. If something else
comes first (a notification sent before the target's own response headers
arrived, or the keep-alive ping after 15 seconds), the stream starts without
them and a WARNING names the headers left out. Clients that do not accept SSE
get a buffered response, which always includes them. A header the gateway sets
itself is never replaced.

Propagated values can be secrets. The gateway keeps them out of its logs and
the invocation history, and hides the query string of the MCP endpoint in the
access log. A tool's own result or log output is recorded as usual, even if it
repeats them.

## `interceptor_configurations` (`interceptorConfigurations`)

Lambda functions that see, and can change or answer, every MCP request before
the gateway handles it (`REQUEST`) and every response before the client gets it
(`RESPONSE`): AgentCore's
[gateway interceptors](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-interceptors-types.html).
[lambda-handlers.md](lambda-handlers.md#interceptor-functions) describes the
functions, [`examples/interceptors_config.yaml`](../examples/interceptors_config.yaml)
is a runnable example.

```yaml
interceptor_configurations:
  - interception_points: [REQUEST]
    lambda: { handler: interceptors.authorize }
    input_configuration: { pass_request_headers: true }
  - interception_points: [RESPONSE]
    lambda: { handler: interceptors.redact, timeout_sec: 60 }
```

| Key | Type | Default | Notes |
|---|---|---|---|
| `interception_points` | list of `REQUEST`, `RESPONSE` | required | one function can serve both |
| `lambda` | object | required | the function, [configured like a target's](#lambda-lambdafunctionconfig), on any backend. `propagated_headers_encoding` has no effect |
| `input_configuration.pass_request_headers` | bool | `false` | pass the client's request headers, **credentials included**, to the function. Required if `input_configuration` is present, as on AWS |
| `streaming_mode` | `measured` \| `documented` | `measured` | RESPONSE interception of SSE streams, see below. Local-only |

At most one interceptor per interception point, so at most two entries. Unknown
keys are errors, and so are AWS's settings for HTTP and inference targets
(`responseInterceptionMode`, `responseStreamingConfiguration`,
`payloadFilter`): this gateway has no such targets.

- Interceptors run for every POST to the MCP endpoint whose body is a JSON
  object: `initialize`, notifications and requests the gateway then refuses
  included. They do not run for batches, GET and DELETE.
- They **fail closed**. If the function raises, times out or returns something
  unusable, the client gets HTTP 500 with an error whose detail depends on
  [`exception_level`](#exception_level--error-detail-for-clients-exceptionlevel).
- The only time limit is the function's own `timeout_sec` (default 30).
- With the `native` backend a function handles one request at a time, so a slow
  interceptor holds up all clients. AWS runs several at once.
- Every run appears in the log and in `lcgw tail` as `REQUEST interceptor` or
  `RESPONSE interceptor`. Header values are left out, and the `Authorization`
  values of the client and the interceptor are blanked in what the function
  prints. Other values it prints are recorded as usual.
- `lcgw invoke` calls a target directly, without interceptors.

### Headers for targets

A REQUEST interceptor can return request headers. Those in a target's
`allowed_request_headers` reach it, and win over the client's.

`Authorization` reaches every target without being listed. It **replaces the
target's own**: a bearer token, an API key sent in that header, a static header.
With SigV4 auth the request goes out unsigned with the interceptor's value, which
AWS services reject; a real gateway fails there too. An API key in another
header or in the query is still sent. A function that returns the client's
headers unchanged therefore sends the client's credentials to the target.

MCP targets get these headers with `tools/call`, `prompts/get` and
`resources/read` only, like all
[propagated values](#metadata_configuration-metadataconfiguration). The upstream
has to accept `initialize` and discovery without them.

### `streaming_mode` — RESPONSE interceptors and SSE

> **AWS's documentation and behavior differ.** The documentation says the
> function gets the body of each event and can replace it. A real gateway passed
> **no `body`** for the first event of a stream, usually the result, and ignored
> the one returned. An interceptor that redacts results does nothing for these,
> or fails with a `KeyError`.

This concerns tool results sent as an SSE stream: `stateless: false` (the
default) and a client that accepts `text/event-stream`, as MCP SDK clients do.
Everything else, failed tool calls and `tools/list` included, is answered as JSON
when there is a RESPONSE interceptor, and gives the function the body.

- `measured` (default):
  - For the **first event** of a stream, whatever it is, the function gets
    `isStreamingResponse: true`, `headers` and `statusCode`. It can change the
    status code and allowlisted headers, or block the response by raising. A
    returned body is ignored with a WARNING.
  - If that was not the result yet, but a progress or log message, an elicitation
    or a sampling request of an MCP server, the function runs again **for the
    result**, with its `body`. The body it returns replaces the result; without
    one the client gets `{}`.
  - Events in between pass through at once.
- `documented`: the function runs once per message with a JSON-RPC `id` (the
  result, and elicitation or sampling requests before it), gets its `body` and can
  replace it. Headers and status code come with the first one only. Use this to
  try a function against the documentation; do not expect it to work on a real
  gateway.

In both modes, status code and headers can only be changed until something has
been sent.

To redact tool results reliably, set `stateless: true` here and turn response
streaming off on AWS.

## A tool (`ToolSpec`)

| Key | Type | Default | Notes |
|---|---|---|---|
| `name` | string | required | un-prefixed tool name |
| `description` | string | `""` | shown in `tools/list` |
| `inputSchema` | object | `{"type":"object","properties":{}}` | JSON Schema for the tool's arguments (AgentCore `toolSchema.inlinePayload`) |
| `outputSchema` | object | – | optional output schema (AgentCore `ToolDefinition.outputSchema`), used by `contract_checks`. As on AWS, `tools/list` does not show it |

`inputSchema` / `outputSchema` may also be written as `input_schema` /
`output_schema`.

## Minimal example

```yaml
server: { port: 8080 }
targets:
  - type: lambda
    name: demo
    lambda:
      backend: native
      handler: handlers.handler   # examples/handlers.py:handler
    tools:
      - name: add
        description: Add two numbers.
        inputSchema:
          type: object
          properties: { a: { type: number }, b: { type: number } }
          required: [a, b]
```

Exposed as MCP tool `demo___add`.
