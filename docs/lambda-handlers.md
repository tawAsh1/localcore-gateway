# Writing Lambda handlers

A handler here is **plain AWS Lambda code** — it runs unchanged on real Lambda.
The gateway reproduces the AgentCore Gateway → Lambda contract.

Reference handler: [`examples/handlers.py`](../examples/handlers.py).

## The contract

AgentCore Gateway invokes the Lambda with:

- **`event`** = the tool's input arguments (the MCP `arguments` object).
- **`context.client_context.custom`** — matches the AWS docs:
  - `bedrockAgentCoreToolName` — the **prefixed** `<target>___<tool>` name
    (e.g. `demo___add`). The handler strips the `___` prefix itself (the
    AWS-documented pattern).
  - `bedrockAgentCoreMessageVersion` (`"1.0"`),
    `bedrockAgentCoreAwsRequestId`, `bedrockAgentCoreMcpMessageId`,
    `bedrockAgentCoreGatewayId`, `bedrockAgentCoreTargetId`
  - `bedrockAgentCorePropagatedHeaders` and
    `bedrockAgentCorePropagatedQueryParameters` — see
    [below](#propagated-headers-and-query-parameters)

The handler's **return value** becomes the MCP tool result. A raised exception
becomes a Lambda error envelope and surfaces to the MCP client as a tool error.
The handler is only called with arguments that match the tool's `inputSchema`;
the gateway refuses others, as AWS does.

```python
SEP = "___"

def handler(event, context):
    full = context.client_context.custom["bedrockAgentCoreToolName"]
    tool = full.split(SEP, 1)[1] if SEP in full else full  # strip prefix
    if tool == "add":
        return {"sum": event["a"] + event["b"]}
    if tool == "weather":
        return {"city": event.get("city", "Tokyo"), "tempC": 21}
    raise ValueError(f"no branch for tool {tool!r}")
```

This is exactly the handler pattern AWS documents, so code written for the
real gateway runs unchanged here (and vice versa).

## Propagated headers and query parameters

Headers and query parameters of the client's request that the target
allowlists in
[`metadata_configuration`](configuration.md#metadata_configuration-metadataconfiguration)
arrive in the client context, with every backend. Each field is present only
if at least one allowlisted name was on the request, so read it with `.get()`:

```python
def handler(event, context):
    custom = context.client_context.custom
    headers = custom.get("bedrockAgentCorePropagatedHeaders", {})
    tenant = {name.lower(): value for name, value in headers.items()}.get("x-tenant-id")
    version = custom.get("bedrockAgentCorePropagatedQueryParameters", {}).get("version")
```

Strongly typed runtimes such as Java cannot read nested objects there. Set
`propagated_headers_encoding: JSON_STRING` in the `lambda` block and each field
is a string holding the JSON object (`json.loads()` it in Python).

Names are spelled as the client sent them, whatever the case in the allowlist, so
compare them case-insensitively. Of a repeated header or query parameter you get
the first. The whole client context may be at most 3583 bytes; longer values fail
the call before your function runs. See
[aws-observed-behavior.md](aws-observed-behavior.md#header-and-query-parameter-propagation).

Outside HTTP (`lcgw invoke`) there is no request, so the fields are absent.
The gateway keeps the values out of its own logs and history, but whatever the
handler prints or returns is recorded as usual.

## Interceptor functions

Functions listed under
[`interceptor_configurations`](configuration.md#interceptor_configurations-interceptorconfigurations)
get a different event, and no tool name in the client context:

```json
{
  "interceptorInputVersion": "1.0",
  "mcp": {
    "rawGatewayRequest": { "body": "{\"jsonrpc\": ...}" },
    "gatewayRequest": {
      "path": "/mcp",
      "httpMethod": "POST",
      "headers": { "Authorization": "Bearer ..." },
      "body": { "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {} }
    },
    "gatewayResponse": {
      "headers": { "Mcp-Session-Id": "..." },
      "body": { "jsonrpc": "2.0", "id": 1, "result": {} },
      "statusCode": 200,
      "isStreamingResponse": false
    }
  }
}
```

- `gatewayRequest` is what the client sent, for both interception points.
  `headers` is there only with `pass_request_headers: true`.
- `gatewayResponse` is `null` for REQUEST. Its `headers` are the session ID and
  the allowlisted response headers of targets.
- **For a streamed tool result there is usually no `body`** (see
  [`streaming_mode`](configuration.md#streaming_mode--response-interceptors-and-sse)).
- `context.identity` in `gatewayRequest`, which AWS adds for IAM inbound auth, is
  never there: this gateway has no inbound auth.

The function returns:

```python
{
    "interceptorOutputVersion": "1.0",
    "mcp": {
        "transformedGatewayRequest": {"headers": {...}, "body": {...}},             # REQUEST only
        "transformedGatewayResponse": {"statusCode": 403, "headers": {...}, "body": {...}},
    },
}
```

| | REQUEST | RESPONSE |
|---|---|---|
| `"mcp": {}` | the request goes on unchanged | **the response is lost**: the client gets `{}` (without a `body` in the event, a stream goes on unchanged) |
| `transformedGatewayRequest` | replaces the body and adds headers; either can be left out. The usual checks then apply to the new request | ignored |
| `transformedGatewayResponse` | is the answer, and the target is not called. A RESPONSE interceptor still runs on it. `statusCode` is required | replaces the response. Without `statusCode` the status stays; without `body` the client gets `{}` |

To pass a response on, return its body:

```python
def handler(event, context):
    response = event["mcp"]["gatewayResponse"]
    if response is None or "body" not in response:  # REQUEST, or a stream
        return {"interceptorOutputVersion": "1.0", "mcp": {}}
    return {
        "interceptorOutputVersion": "1.0",
        "mcp": {"transformedGatewayResponse": {"body": response["body"]}},
    }
```

Response headers reach the client only if a target lists them in
`allowed_response_headers`; a WARNING names the others.
[`examples/interceptor_handlers.py`](../examples/interceptor_handlers.py) has an
authorization check and a redaction.

## One Lambda, many tools

A single Lambda target backs every tool listed under its `tools:`. The handler
branches on `bedrockAgentCoreToolName` (exactly as with the real gateway). Each
tool still gets its own `inputSchema` in config, so MCP clients see distinct,
well-typed tools.

## Handler reference forms (native backend)

- `module.func` — AWS-style. Dotted module path + final attribute, e.g.
  `handlers.handler`, `pkg.sub.mod.lambda_handler`. Imported from `code_root`.
- `path/to/file.py:func` — explicit file path (searched across the
  `code_root`s) + the function name.

`code_root` defaults to the config file's directory and may be a **list** of
directories (all go on the *worker's* `sys.path`; the first has priority).
Relative paths resolve against the config file's directory.

`env_file` (native) points at a `.env`-style file (`KEY=VALUE` per line,
`#` comments, optional quotes, optional `export`) whose values are merged into
the invoke environment; the inline `env` map overrides it.

### Process model & isolation

The `native` backend runs **each target's Lambda in its own Python
subprocess** (one warm execution environment per target). Therefore:

- The gateway process's `sys.path` / `sys.modules` are never touched.
- Two targets whose handlers share the **same top-level module name** — the
  monorepo norm where every service has `handler.py` — do **not** collide;
  each worker only sees its own `code_root`s. No renaming needed.
- Set `python` per target to its own venv interpreter
  (`services/orders/.venv/bin/python`): the worker then runs with **that
  sub-project's dependencies and Python version**. The worker is launched by
  file path, so that interpreter does *not* need localcore-gateway installed.
- `timeout_sec` is a **hard** timeout: the worker is killed and respawned.
- It is process-isolated but **not a security sandbox** (no filesystem /
  network jail). Only run trusted handler code; use `sam` for container-grade
  isolation.

## `context` object

Faithful to AWS (`localcore_gateway.lambda_emu.context.LambdaContext`):

`function_name`, `function_version` (`$LATEST`), `invoked_function_arn`,
`memory_limit_in_mb` (string, like AWS), `aws_request_id`, `log_group_name`,
`log_stream_name`, `identity`, `client_context`, and
`get_remaining_time_in_millis()` (driven by `timeout_sec`).

Async handlers (`async def handler(event, context)`) are supported.

## Return values → MCP result

| Handler returns | MCP tool result |
|---|---|
| a `dict` whose `content` is a list | that dict as the MCP result: content blocks, `structuredContent`, `isError`, `_meta` |
| anything else | text = compact JSON. A `str` keeps its quotes: `"plain"` |
| (raises) | tool error (`isError`) carrying the Lambda error envelope |

Results have no structured content unless the handler returns an MCP result with
`structuredContent`. An MCP result with invalid content blocks is an error here;
AWS sends it on and the client fails to read it.

## Errors & logs

A raised exception produces the Lambda error envelope:

```json
{"errorMessage": "...", "errorType": "RuntimeError", "requestId": "...", "stackTrace": ["..."]}
```

Other failures differ in their `errorType`: `Sandbox.Timedout` (timeout),
`Runtime.ExitError` (`sys.exit()`; the next call is a cold start),
`Runtime.MarshalError` (a result that is not JSON) and
`Function.ResponseSizeTooLarge` (a result over about 6 MB).

`native` encodes results as Lambda's Python runtime does: `Decimal` becomes a
number, `bytes` a string, a named tuple an object; a `datetime`, `UUID` or `set`
is a `Runtime.MarshalError`, so convert it first.

The client gets it as is, or a generic message with
[`server.exception_level: NONE`](configuration.md#exception_level--error-detail-for-clients-exceptionlevel)
(what AWS sends unless `exceptionLevel` is `DEBUG`).

`print()` / stdout / stderr from the handler is captured and emitted in
CloudWatch-style framing on the gateway console:

```
START RequestId: <uuid> Version: $LATEST
<your handler output>
END RequestId: <uuid>
REPORT RequestId: <uuid> Duration: 1.23 ms Billed Duration: 2 ms Memory Size: 128 MB Max Memory Used: 41 MB
```

On a cold start an `INIT_START` line precedes `START`. A cold start happens on
the first call, and whenever **any `*.py` under the `code_root`s changes**
(not just the handler file) — the handler's module subtree is purged from
`sys.modules` and re-imported, so helper-module edits are picked up too.

## native vs sam

| | `native` | `sam` |
|---|---|---|
| Docker | no | yes |
| Isolation | subprocess per target (own `sys.path`/`sys.modules`) | container per function |
| Start / reload | instant; hot reload (respawn) on any `*.py` change under `code_root` | container lifecycle (restart to pick up changes) |
| `event` / `context` | faithful emulation | the real AWS Lambda Linux runtime |
| Timeout | **hard** (worker killed + respawned) | hard (container) |
| Per-invoke logs | on the gateway console | in the `sam local` console |
| Use for | the fast dev loop | fidelity check before deploying to AWS |

Switch by changing `lambda.backend`; the handler code does not change.

## Quick test without HTTP

```bash
lcgw invoke -c config.yaml demo___add --data '{"a":2,"b":40}'
```

This calls the target directly (bypassing MCP/HTTP) and prints the result plus
the captured Lambda logs.
