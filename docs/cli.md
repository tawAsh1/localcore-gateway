# CLI reference

```
lcgw <command> -c <config.yaml> [options]
```

All commands take `-c/--config` (path to the gateway config YAML). Run via
`uv run lcgw ...` or, in an activated venv, `lcgw ...`.

## `lcgw serve`

Serve the MCP gateway over Streamable HTTP.

```bash
lcgw serve -c examples/config.yaml [--host H] [--port P]
```

- `--host` / `--port` override `server.host` / `server.port` from config.
- Endpoint: `http://{host}:{port}{path}` (path default `/mcp`).
- Serves in session/SSE mode by default (`Mcp-Session-Id` + streamed
  responses — the modern gateway behavior); `server.stateless: true`
  restores buffered JSON (see
  [configuration.md](configuration.md#stateless--serving-mode)).
- No hot reload (use `dev` for that). Targets are closed cleanly on shutdown.

## `lcgw dev`

Same as `serve`, with **hot reload**. Watches the config file's directory and
the `code_root` of every Lambda target and interceptor; edits to handlers or config reload automatically
(a cold start, in Lambda terms).

```bash
lcgw dev -c examples/config.yaml [--host H] [--port P]
```

After an edit that breaks the config, the error is printed and clients wait
until the next saved change that loads. The same happens if an MCP target's
server is down during a reload: start it, then save any watched file.

Uses uvicorn's reloader with the `localcore_gateway.app:asgi` factory (config path passed
via `$LCGW_CONFIG`).

## `lcgw tools`

Print the aggregated tool catalog as JSON and exit (no server). Useful for
verifying naming/schemas.

```bash
lcgw tools -c examples/config.yaml
```

Output: a JSON array of `{name, description, inputSchema}`, with names already
prefixed (`demo___add`, …; `aws-gateway` tools keep their remote names verbatim).

## `lcgw invoke`

Call one tool **directly**, bypassing MCP/HTTP. Fastest way to test a handler.

```bash
lcgw invoke -c examples/config.yaml demo___add --data '{"a":2,"b":40}'
lcgw invoke -c examples/config.yaml demo/add   --data '{"a":2,"b":40}'   # / also works
```

- The arguments go to the tool as they are; only calls through the gateway
  validate them.
- [Interceptors](configuration.md#interceptor_configurations-interceptorconfigurations)
  do not run: they belong to the HTTP endpoint.
- Selector: a tool name as printed by `lcgw tools` (`target___tool`), or `target/tool`.
- `--data`: JSON object of tool arguments (default `{}`).
- Prints captured Lambda logs to stderr and
  `{"isError": bool, "payload": ...}` to stdout.
- Exit code `1` if the tool errored, `0` on success, `2` on an unknown target or
  tool, or if `--data` is not a JSON object.

## `lcgw sync`

Re-sync targets on a **running** gateway (`serve`/`dev` must be up): MCP
targets re-discover their upstream catalog (tools, prompts, resources) and
the live registry is updated in place — added, removed, and changed entries
take effect without a restart. The local analog of AgentCore's
`SynchronizeGatewayTargets`, with one divergence: the real API is
asynchronous (202 + poll), ours is synchronous and returns the result
directly.

```bash
lcgw sync -c examples/config.yaml [--target NAME]
```

- Reads `server.host`/`server.port` from the config and POSTs `/-/sync`.
- `--target NAME`: sync only that target.
- Prints one summary per target: the added/removed/updated tool names (plus
  `prompts:`/`resources:` count lines when the target has any),
  `static (nothing to sync)` for Lambda/OpenAPI targets, or the error.
  Shared-resource ownership (`resource_priority`) is re-evaluated too.
- Exit code `1` if the server is unreachable or any target errored.

## `lcgw tail`

Stream invocations from a **running** gateway: one line per tool call or interceptor run (time,
OK/ERROR, tool, duration, compact args/result preview), polling
`GET /-/invocations` (~0.5 s) until Ctrl-C.

```bash
lcgw tail -c examples/config.yaml [-n N] [--json]
```

- `-n N`: show the last N invocations from the backlog first (default: tail
  from "now").
- Times are local; `--json` has them in UTC.
- `--json`: emit raw JSONL records instead of formatted lines.
- Backlog depth is the server's ring buffer (`server.history`, default 1000);
  argument/payload previews are truncated server-side at 4 KB each.
- With `server.contract_checks: warn`, violating invocations are marked with
  a `[contract: ...]` suffix (see [configuration.md](configuration.md)).
- Errors are shown in full even with `server.exception_level: NONE`.
- Exit code `0` on Ctrl-C, `1` if the server is unreachable.

Both commands talk to a small local admin surface (`POST /-/sync`,
`GET /-/invocations`) served next to the MCP endpoint. It is local-only and
unauthenticated by design (same stance as the MCP endpoint — see
SECURITY.md) and has no AWS analog.

## `lcgw schema`

Print the config file's JSON Schema (generated from the pydantic models,
matching the YAML surface: `lambda:`, `in:`, `inputSchema`, …).

```bash
lcgw schema                                # JSON to stdout
lcgw schema --output gateway.schema.json   # write to a file
```

Wire it to your editor via the yaml-language-server modeline for completion
and inline validation while editing configs:

```yaml
# yaml-language-server: $schema=./gateway.schema.json
server: { port: 8080 }
targets: []
```

Regenerate the file after upgrading (the schema tracks the config models).

## `lcgw preflight`

Check a config against **real AgentCore deploy constraints** — catches
"worked locally, rejected by `CreateGateway`/`CreateGatewayTarget`" before
you deploy. Config-only: no targets are constructed (no network, no
subprocesses), so tool sets that only exist at runtime (MCP/aws-gateway
upstream catalogs) are not preflighted — only what the config declares or
references as a local file (`tool_schema_file`, `spec_file`, `model_file`).

```bash
lcgw preflight -c gateway.yaml [--strict]
```

| Severity | Meaning |
|---|---|
| `ERROR` | hard validation — the deploy **will** be rejected, or the target ends up `FAILED` |
| `WARN` | over a service quota, or a construct that may deploy but not work as it does here |
| `NOTICE` | local-only constructs, where there is nothing to deploy, defaults that differ from AWS's, and constructs AWS documents as unsupported but accepted when measured |

| Applies to | `ERROR` | `WARN` |
|---|---|---|
| gateway | name not matching `([0-9a-zA-Z][-]?){1,48}`; `instructions` empty or over 2048 characters; two targets of the same name | >100 targets |
| every target | name not matching `([0-9a-zA-Z][-]?){1,100}` (underscores are NOT allowed, though they pass locally) | `timeout_sec` >900 s (the 15-minute invocation timeout, **not adjustable**); >10 names in a `metadata_configuration` list |
| `interceptor_configurations` | | `timeout_sec` >900 s, Lambda's maximum |
| `lambda` | no tools; two tools of the same name; a tool without `description` (it may be empty); tool schemas beyond AgentCore's [SchemaDefinition](#lambda-tool-schemas) | >1000 tools; tool names >256 chars; inline tool-schema payload >1 MB; a top-level schema type other than `object` |
| `mcp` (`url` mode) | URL not matching `https://.*` | |
| `openapi` | no `openapi` version (e.g. Swagger 2.0); an operation without `operationId`, or two with the same; a `oneOf` as the schema of a request body; request bodies other than JSON, XML and form data; an allowlisted request header that the spec defines; no absolute `https://` URL in the spec's `servers` (`base_url` is a local override and does not count) | a version other than 3.0/3.1; only private server addresses; `oneOf` elsewhere, links, webhooks, non-default parameter `style`/`explode`, response media types other than JSON, XML and form data; an array as request body, for which AWS advertises an unusable schema |
| `smithy` | model over 10 MB or unreadable, service namespace not `com.amazonaws.*` | operations whose requests [differ on AWS](aws-observed-behavior.md#smithy-targets) |

`NOTICE` marks `type: mock`, `type: aws-gateway`, and MCP targets in stdio
`command` mode. It also marks a missing `server.supported_versions` (a gateway
created without it accepts protocol version 2025-03-26 only) and a missing
[`server.stateless`](configuration.md#stateless--serving-mode) (a gateway has sessions and
streaming only if they are configured), `anyOf`, `allOf` and callbacks in OpenAPI
specs, and a RESPONSE interceptor on a gateway that streams, which usually gets
[no tool results to redact](configuration.md#streaming_mode--response-interceptors-and-sse). `mock` tools are still checked for descriptions and quotas,
but not against `SchemaDefinition`. Quotas other than the invocation timeout are adjustable
defaults and may differ per account.

### Lambda tool schemas

AgentCore's `SchemaDefinition` is a small subset of JSON Schema: `type`
(required; one of `string`, `number`, `object`, `array`, `boolean`,
`integer`), `description`, `properties`, `required` and `items`. The local gateway accepts any JSON Schema, so
`enum`, `default`, `additionalProperties`, `anyOf`, `$ref` or
`type: [string, "null"]` work here and fail to deploy. Findings name the
exact paths, grouped per tool:

```
ERROR  targets[demo].tools[convert]: unsupported JSON Schema keywords: enum; ... -- at inputSchema.properties.unit.enum
```

- Exit `1` if any ERROR; with `--strict`, also on any WARN; else `0`
  (`no findings` when clean).
- Constraint sources (checked as of 2026-12):
  [CreateGateway](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CreateGateway.html),
  [CreateGatewayTarget](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CreateGatewayTarget.html),
  [MCPGatewayConfiguration](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_MCPGatewayConfiguration.html),
  [SchemaDefinition](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_SchemaDefinition.html),
  [McpServerTargetConfiguration](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_McpServerTargetConfiguration.html),
  [OpenAPI targets](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-schema-openapi.html),
  [AgentCore quotas](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/bedrock-agentcore-limits.html).

## Exit codes

| Code | Meaning |
|---|---|
| `0` | success |
| `1` | `invoke`: the tool returned an error; `sync`/`tail`: server unreachable or a target errored; `preflight`: findings at ERROR (or WARN with `--strict`) |
| `2` | bad arguments / unknown target or tool; the config cannot be loaded or a target cannot be set up (e.g. its MCP server is not running) |
