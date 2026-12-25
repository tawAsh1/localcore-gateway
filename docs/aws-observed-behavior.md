# Observed AWS behavior

What a real AgentCore Gateway did when we called it, and where this emulator
deliberately does something else. **Measured, not documented by AWS**: one
account, region ap-northeast-1, 2026-12-25, with `exceptionLevel: DEBUG` unless
stated otherwise. AWS can change any of it without notice.

## Arguments

- `arguments` are validated against the tool's input schema before the target is
  called, for Lambda, OpenAPI and MCP-server targets. A failure is an ordinary
  tool result (HTTP 200, `isError: true`) without `_meta.debug`, shown at every
  exception level. Each error is one line:

  ```
  ValidationException - Parameter validation failed: Invalid request parameters:
  - Field '/s' has invalid type: integer found, string expected
  - Missing required field(s): 's'
  - Field '/c' enum validation failed: does not have a value in the enumeration ["a"]
  - Field '/n' minimum validation failed: must have a minimum value of 5
  - additionalProperties validation failed: property 'extra' is not defined in the schema and the schema does not allow additional properties
  ```

- Nested fields are written `/o/k`. Types seen: integer, string, boolean,
  object, null.
- `1.0` is a valid integer and reaches the target as `1.0`. `1.5`, booleans and
  null are not. Extra properties pass unless the schema forbids them.
- Missing `arguments` count as `{}`. `arguments: null`, a list, or a call
  without `params` is refused with HTTP 400 and JSON-RPC error `-32600`,
  `Invalid request - Malformed JSON-RPC request`.

**Here:** the same for all target types, including Smithy and mock targets, which
were not measured. Exceptions and guesses:

- `aws-gateway` targets leave validation to the deployed gateway.
- The wording for other keywords, for union types and for missing fields of
  nested objects is ours.
- If the schema itself cannot be used (invalid, unresolvable `$ref`, a regular
  expression Python does not understand), the call goes through and a WARNING is
  logged. Remote `$ref`s are never downloaded.
- `lcgw invoke` calls the target directly, without validation.

## Lambda results

- The return value is re-serialized as compact JSON, non-ASCII kept: the string
  `plain` becomes the text `"plain"` with its quotes, `None` becomes `null`,
  `1.0` stays `1.0`.
- An object whose `content` is a list is the MCP result itself, with `isError`,
  `structuredContent`, `_meta` and images; `content: []` too.
- Objects with a string `content`, with only `isError`, with `errorMessage` or
  with `statusCode` are ordinary data.
- Results are not validated against `outputSchema`. The schema does not appear
  in `tools/list`, and results have no `structuredContent` unless the function
  returned an MCP result with one (protocol versions 2025-03-26, 2025-06-18 and
  2025-11-25).
- A function error is the function's error JSON, as text and in `_meta.debug`. A
  timeout is
  `{"errorType":"Sandbox.Timedout","errorMessage":"RequestId: <id> Error: Task timed out after 15.00 seconds"}`.

**Here:** the same, for the canned responses of mock targets too. Differences:

- AWS sends invalid content blocks on to the client. The MCP SDK cannot, so the
  call fails with an `InvalidToolResult` error that names the problem.
- Error JSON is compacted like results. Whitespace on AWS may differ.

## OpenAPI results

- A JSON body becomes compact JSON text. Text and empty bodies become
  `{"content":"hello"}` and `{"content":""}`.
- An HTTP error is
  `Client error: API request failed with status: 404 - {"why": "nf"}`, with the
  body as received, and in `_meta.debug`. With the exception level off it is
  `An internal error occurred. Please retry later.`

**Here:** the same. `Server error: ...` for 5xx, and results without
`structuredContent`, are our reading; neither was measured. Smithy targets were
not measured at all: successful results have the same form, errors do not.

## MCP-server targets

- `outputSchema`, `structuredContent`, `title`, `annotations`, `_meta` and
  `icons` are kept (2025-06-18 and 2025-11-25).
- A JSON-RPC error from the upstream becomes an `isError` result with the text
  `McpException - MCP invocation failed: <upstream message>`, without
  `_meta.debug`, and is **not** hidden when the exception level is off. An
  upstream HTTP 401 or 403 reads
  `... failed: Authorization error when sending message`.
- `prompts/get` and `resources/read` get the same kind of `isError` result, with
  `MCP getPrompt failed` and `MCP readResource failed`.
- `-32042` (URL elicitation) stays a JSON-RPC error with its `data`.

**Here:** the same, with these differences:

- `prompts/get` and `resources/read` answer with a JSON-RPC error that has AWS's
  text and the upstream's code and `data` (`-32603` for HTTP 401 and 403).
  AWS's `isError` result is not a valid result of these methods: clients fail
  while parsing it instead of showing the message.
- For `aws-gateway` targets the upstream's message is passed on without the
  `McpException` prefix, since a deployed gateway has already written it.

## Unknown names

An unknown tool, prompt or resource is HTTP 200 with JSON-RPC error `-32602`,
`Unknown tool: X`, at every exception level. AWS says "tool" for all three.
**Here:** the same.

## Protocol versions

- `supportedVersions` accepts 2025-03-26, 2025-06-18, 2025-11-25 and 2026-07-28.
  A gateway created without it supports 2025-03-26 only.
- `initialize` returns the requested version if it is supported, otherwise the
  newest supported one. With all four enabled, a request for 2024-11-05 got
  2025-11-25, not 2026-07-28.
- Any other request without an `MCP-Protocol-Version` header counts as
  2025-03-26. An unsupported version is refused with HTTP 400 and the JSON-RPC
  error

  ```json
  {"code": -32600, "message": "Unsupported protocol version: X", "data": {"requested": "X", "supported": ["..."]}}
  ```

**Here:** the same if `server.supported_versions` is set, except that 2026-07-28
is a config error, because the MCP SDK does not support it. Unset, every version
the SDK knows is accepted, 2024-11-05 included. We apply the check to GET and
DELETE requests too, which was not measured.

## Tool list paging

`tools/list` returns 30 tools per page, ordered by full tool name, with an opaque
`nextCursor`. An invalid cursor is HTTP 200 with JSON-RPC error `-32602`:
`Invalid parameters: The nextToken value that you provided is invalid or has expired. Get a new nextToken value and retry your request with it.`

**Here:** the same, adjustable with `server.tools_page_size`. Our cursors do not
expire. Prompt and resource lists were not measured and are not paged.

## Header and query parameter propagation

- Header names match case-insensitively and reach a Lambda in the client's own
  spelling. Empty values are kept, the first of several headers wins, and names
  with underscores are dropped.
- Query parameter names match case-insensitively and are delivered as the client
  sent them. Values are URL-decoded, empty ones kept, and the first of several
  wins.
- For Lambda targets the values have to fit in the client context. A 3000-byte
  header value worked; one of 3500 bytes failed with an error starting
  `Invalid request to Lambda function`.

**Here:** the same. Notes:

- AWS documents a limit of 3583 bytes for the base64-encoded client context, but
  3000 bytes would already exceed that once encoded. We apply 3583 bytes to the
  JSON before encoding, which agrees with both measurements. The exact limit and
  the rest of the error text are guesses.
- The client's spelling is only known under `lcgw serve`, `lcgw dev` and
  `localcore_gateway.testing`. Other ASGI servers lower-case header names, and
  then the spelling of the allowlist is used.

## Interceptors

- They run for `initialize`, notifications, `ping`, `tools/list`, `tools/call`,
  unknown methods and tools, unsupported protocol versions and session errors.
  They do not run for a body that is not valid JSON.
- `gatewayResponse` is present and `null` for REQUEST. The documentation says it
  is absent.
- `gatewayResponse.headers` was `{}` for plain responses. It has `Mcp-Session-Id`
  with sessions, and the target's allowlisted response headers.
- A rewritten request is validated like any other. A changed method or tool name
  takes effect.
- Request headers returned by the interceptor reach the target if it allowlists
  them. `Authorization` always does, and SigV4 signing did not replace it: the
  upstream answered 403, signature mismatch.
- A REQUEST interceptor's `transformedGatewayResponse` is returned with its
  `statusCode`, after the RESPONSE interceptor ran on it. Without `statusCode`:
  HTTP 500,
  `InterceptorException - Received invalid response from interceptor: transformedGatewayResponse statusCode is null`.
- RESPONSE: body and `statusCode` are replaced. Without `statusCode` the original
  one stays. With `mcp: {}` or without a body the client gets the original status
  and the body `{}`. A notification gets 202 and `{}`. Only allowlisted response
  headers reach the client.
- If the function raises, times out or is unavailable, the answer is HTTP 500
  with an `isError` result: the function's error JSON, also in `_meta.debug`, or
  the generic message with the exception level off. For notifications the `id`
  is 0. If RESPONSE fails for `tools/list`, it is a JSON-RPC error `-32603`.
- Returning null, a string, or a missing or wrong `interceptorOutputVersion`:
  HTTP 500, `InterceptorException - Received invalid response from interceptor`.
- A run of 40 seconds succeeded.

**Streaming, against the documentation.** For a `tools/call` answered as
`text/event-stream`, `gatewayResponse` had `headers`, `statusCode` and
`isStreamingResponse: true`, but **no `body`**. A returned body was ignored and
the client got the original event; a returned `statusCode` was applied. AWS
documents that the event's body is passed and can be replaced. On the same
gateway a failing Lambda, an unknown tool, `initialize` and `tools/list` were
answered as `application/json`, with the body passed as usual. Only streams with
a single event were measured.

**Here:** the same. Not measured, so our reading:

- Streams with several events: one run per message with a JSON-RPC `id`, as
  documented; headers and status code with the first one only; no `body` in any
  of them. If a run fails once the stream has started, the failure is sent as the
  answer to the request, and the stream ends.
- On streams, a returned header is applied like the status code, and `mcp: {}`
  passes the event on.
- Methods other than `tools/call`, and `isError` results of MCP servers, are
  answered as JSON when there is a RESPONSE interceptor, unless something was
  streamed before the answer. Without one, SSE is used for them as before.
- A keep-alive ping before the first event is dropped, because sending it would
  settle the status code.
- `gatewayRequest` in the RESPONSE input is the client's request, not the one a
  REQUEST interceptor made of it. AWS documents it as "the original request".
- After a REQUEST interceptor failed, the RESPONSE interceptor does not run.
- An output without `mcp`, or with a `statusCode` outside 200-599, is invalid.
  An invalid output is hidden like other failures when the exception level is off.
- RESPONSE returning a `statusCode` but no body: that status, with `{}`.
- Returned request headers go to targets only. They do not change how the gateway
  itself reads the request, such as its session or protocol version.
- An interceptor's `Authorization` reaches Lambda targets in the client context
  with the other propagated headers.
- For SigV4 targets the request goes out unsigned. AWS may have added its other
  signature headers.
- A returned response header is accepted if any target allowlists it.
- GET and DELETE requests do not run interceptors.

## Creating targets

- Allowlisting `Cookie` or `X-Amzn-*` headers is rejected
  (`Header 'X' is restricted and cannot be configured`), and so are names that
  differ only in case (`Duplicate header name`).
- 11 headers were accepted, although the documentation says 10.
- A top-level `array` input schema was accepted. An unknown schema type was
  rejected.

**Here:** the rejected ones are config or `lcgw preflight` errors, the accepted
ones preflight warnings.
