# Observed AWS behavior

What a real AgentCore Gateway did when we called it, and where this emulator
deliberately does something else. **Measured, not documented by AWS**: one
account, region ap-northeast-1, 2026-12-25 and 26, with `exceptionLevel: DEBUG` and
protocol version 2025-11-25 unless stated otherwise. AWS can change any of it without notice.
[Still unmeasured](#still-unmeasured) lists where the emulator follows our guess.

## Arguments

- `arguments` are validated against the tool's input schema before the target is
  called, for Lambda, OpenAPI, Smithy and MCP-server targets. A failure is an ordinary
  tool result (HTTP 200, `isError: true`) without `_meta.debug`, shown at every
  exception level. Each error is one line, in the schema's property order:

  ```
  ValidationException - Parameter validation failed: Invalid request parameters:
  - Field '/s' has invalid type: integer found, string expected
  - Field '/u' has invalid type: integer found, [string, null] expected
  - Field '/list/1' has invalid type: string found, integer expected
  - Missing required field(s): 's'
  - Missing required field(s): '/o/k'
  - additionalProperties validation failed: property 'extra' is not defined in the schema and the schema does not allow additional properties
  - Field '/c' enum validation failed: does not have a value in the enumeration [1, "a", null]
  ```

- The other keywords follow the form of `enum`:

  | Keyword | Text after `validation failed: ` |
  |---|---|
  | `const` | `must be the constant value 'c'` |
  | `minimum`, `maximum` | `must have a minimum value of 5` |
  | `exclusiveMinimum`, `exclusiveMaximum` | `must have an exclusive minimum value of 5` |
  | `multipleOf` | `must be multiple of 2` |
  | `minLength`, `maxLength` | `must be at least 2 characters long`, `must be at most 3 characters long` |
  | `pattern` | `does not match the regex pattern ^a+$` |
  | `minItems`, `maxItems` | `must have at least 1 items but found 0`, `must have at most 2 items but found 3` |
  | `uniqueItems` | `must have only unique items in the array` |
  | `minProperties`, `maxProperties` | `must have at least 1 properties`, `must have at most 2 properties` |
  | `not` | `must not be valid to the schema {"type":"string"}` |
  | `oneOf` | `must be valid to one and only one schema, but 0 are valid`, followed by the errors of each branch; or `..., but 2 are valid with indexes '0, 1'` |

- `anyOf` and `allOf` have no line of their own, only those of their branches.
- `$ref` into `$defs`, `patternProperties` and schemas in `additionalProperties`
  are applied. `format` is not checked (`email`, `date-time`).
- `1.0` is a valid integer and reaches the target as `1.0`. `1.5`, booleans and
  null are not. Extra properties pass unless the schema forbids them.
- Missing `arguments` count as `{}`. `arguments: null`, a list, or a call
  without `params` or `name` is refused with HTTP 400 and JSON-RPC error
  `-32600`, `Invalid request - Malformed JSON-RPC request`.

**Here:** the same for all target types. Exceptions:

- `aws-gateway` targets leave validation to the deployed gateway.
- Keywords not listed above (such as `contains` and `dependentRequired`) get the
  text of the Python validator.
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

- Called directly (`lambda.backend: aws`), a Python 3.13 function that returns a
  `set` gave `Runtime.MarshalError`, one that calls `sys.exit(1)`
  `Runtime.ExitError`, and one that returns 7 MB `Function.ResponseSizeTooLarge`,
  with a limit of 6291556 bytes. The `native` backend answers with the same texts.

**Here:** the same, for the canned responses of mock targets too. Differences:

- AWS sends invalid content blocks on to the client. The MCP SDK cannot, so the
  call fails with an `InvalidToolResult` error that names the problem.
- Error JSON is compacted like results. Whitespace on AWS may differ.

## OpenAPI targets

Tool list:

- The description is the operation's `description`, else its `summary`, else the
  operationId. Parameter descriptions are kept.
- Schemas are inlined (no `$ref`), and `allOf` is merged into one object.
  `additionalProperties: false`, `minLength` and `format` are kept; `default`,
  `readOnly` and `nullable` are dropped. So null is refused for a `nullable`
  property: `null found, string expected`.
- A path parameter and a body property of the same name are **one** argument with
  the body's schema. Its value goes to both places.
- An array request body is the argument `body`, but the schema advertised for it
  is unusable:
  `{"type":"object","properties":{"items":{"type":"array","items":{"type":"integer"},"properties":{"body":{}}}}}`.
  Without `body` the call fails with
  `ValidationException - Required Body Parameter not present in arguments.`

Requests:

- Arrays in a query are comma-joined whatever `explode` says: `ids=1%2C2`; an
  empty one is a bare `ids`. In headers: `x,y`. Booleans are `true` and `false`.
- A query parameter that is not given is sent with its `default`, if it has one.
- Dots in path parameter names work. Form bodies are urlencoded (`a=x+y&b=2`).
  An optional JSON body without any arguments is sent empty, with
  `content-type: application/json`.

Results:

- JSON is recognized by content, not content type, and becomes compact JSON text,
  `"s"` and `null` included. Anything else becomes `{"content":"hello"}`: text,
  HTML, invalid JSON, empty bodies, and images as garbled text.
- A JSON object whose `content` is a list is the MCP result itself, as for Lambda.
- 4xx: `Client error: API request failed with status: 404 - {"why": "nf"}`, with
  the body as received, and in `_meta.debug`. With the exception level off it is
  `An internal error occurred. Please retry later.`
- 3xx is not followed: `Client error: API request failed with status: 302`.
- 5xx: `OpenAPIClientException - Error executing HTTP request for <uuid>: Server error: API request failed with status: 503 - <body>`,
  without `_meta.debug`, and without ` - ` for an empty body. These calls took 4
  to 6.6 seconds instead of 0.1, so AWS probably retries. How often was not
  measured.

**Here:** the same, except:

- An array body is advertised as what it is, a required `body` argument, so
  leaving it out is an ordinary validation error.
- 5xx answers are not retried.

## Smithy targets

Measured with a small hand-written restJson1 model in the Lambda service's
namespace, its calls pointed at our own endpoint.

Tool list:

- No `outputSchema`. The description is the operation's documentation with its
  HTML, and absent if there is none.
- Enum values are in the schema; `smithy.api#default`, `length`, `pattern` and the
  encoding of blobs are not (a blob is a plain string, passed on unchecked).
- Timestamps are strings with `format: date-time`, sent as given, in bodies too.
  Epoch numbers are refused.
- Document, union and recursive members are `{}` and sent as given.
- The members of an `httpPayload` structure are the tool's arguments. The name of
  the payload member itself is ignored: `{}` was sent. (A call with the flattened
  arguments was not made.) `httpQueryParams` members are missing.
- Every tool also has the parameters of the endpoint rule set, `Region` and
  `Endpoint`, as optional arguments. `Endpoint` redirects the call.

Requests, which break the protocol in several places:

- `jsonName` is ignored: member names are sent, and response keys are returned as
  received.
- On GET, every argument is also a query parameter under its **member** name,
  labels and headers included. `httpQuery` names are not used:
  `Tags=a&Tags=b%20c` instead of `tags=...`. Literal query parameters are kept.
- `httpPrefixHeaders` are not sent as headers but as `Pre={k=v}` in the query.
- Lists in headers are joined as `p,q,r`, without quoting.
- In labels a space becomes `+` and `/` becomes `%2F`; greedy labels keep their
  slashes. A space in a greedy label fails with
  `Invalid URL provided, please update the target and try again`.
- Unknown arguments are dropped.

Results and errors:

- Text becomes `{"content":"hello"}`, as for OpenAPI targets.
- 3xx, 4xx and 5xx become, without `_meta.debug`,
  `DependencyFailedException - {"errorType":"UnknownError","errorMessage":"why","statusCode":400,"service":"lambda","operation":"Fail"}`.
  The message is the `message` of a JSON body. Another body is both `errorType`
  and `errorMessage`. An empty one gives `Unknown error`.

Creating the target: awsJson1_0 and a namespace that is not AWS's were refused
(`Failed to parse the provided Smithy model`). So was a rule set whose
`{Region}` URL had no `isSet` condition on `Region`. A model without a rule set
was accepted.

**Here:** schemas, results and errors are the same. Differences:

- **Requests follow restJson1**, so that calls work. `lcgw preflight` warns about
  operations that use `jsonName`, `httpQuery` names other than the member's,
  `httpPrefixHeaders` or `httpQueryParams`, since AWS sends other requests for
  them. The extra query parameters on GET and the encoding of labels and lists
  in headers differ too, without a warning.
- An `httpQueryParams` argument is understood although it is not advertised.
- `Region` and `Endpoint` are not implemented: a model could send signed requests
  anywhere.
- Any namespace works locally; `lcgw preflight` reports it.

## MCP-server targets

Results and errors:

- `outputSchema`, `structuredContent`, `title`, `annotations`, `_meta` and
  `icons` are kept (2025-06-18 and 2025-11-25). A tool without a description is
  listed without one.
- A JSON-RPC error from the upstream becomes an `isError` result with the text
  `McpException - MCP invocation failed: <upstream message>`, without
  `_meta.debug`, and is **not** hidden when the exception level is off. Other
  failures have the same beginning, followed by:

  | Upstream's answer | Text |
  |---|---|
  | HTTP 401, 403 (not hidden either) | `Authorization error when sending message` |
  | HTTP 400 | `Bad Request. Status code:400, response-event:AggregateResponseEvent[responseInfo=ResponseInfo{statusCode=400, version=HTTP_1_1}, data=<body>]` |
  | HTTP 404 | `Server Not Found. Status code:404, response-event:...` |
  | HTTP 429, 500 | `Failed to send message: AggregateResponseEvent[...]` |
  | `text/html` | `Unknown media type returned: text/html` |
  | an invalid content block | `Could not resolve subtype of ... McpSchema$Content ...` |

- To invalid JSON, or an event stream that ends without an answer, AWS sent
  nothing within 90 seconds.
- `prompts/get` and `resources/read` get the same kind of `isError` result, with
  `MCP getPrompt failed` and `MCP readResource failed`.
- `-32042` (URL elicitation) stays a JSON-RPC error with its `data`.

Catalog:

- Tool names containing `___`, `.`, `-` and `/` work. All pages of the upstream's
  `tools/list` are read.
- Resources and templates are listed with the URI (or template) as their `name`.
  `title` and `mimeType` are kept, and a missing `mimeType` stays missing, in
  `resources/read` too. A missing `description` becomes `""`. Prompts keep their
  `title`.
- A URI that two targets have is listed once. The target that was created first,
  and was also first by name, answered reads, for templates too.
- The upstream's `logging` and `completions` capabilities are not passed on.
  `logging/setLevel`, `completion/complete`, `tasks/list` and `roots/list` get
  HTTP 400 with `-32600`, `resources/subscribe` HTTP 200 with `-32601`.

Streaming, if the gateway has it enabled and the request accepts
`text/event-stream`:

- Progress and log notifications, form elicitations and sampling requests are
  sent on before the answer. Progress with an unknown token and
  `notifications/tools/list_changed` are not, nor an elicitation if the client
  did not declare that capability.
- A client that accepts JSON only gets just the answer. An upstream HTTP 500 is
  answered as JSON.
- An allowlisted response header of the upstream is only on the response if the
  answer is the first event.

**Here:** the same, with these differences:

- `prompts/get` and `resources/read` answer with a JSON-RPC error that has AWS's
  text and the upstream's code and `data` (`-32603` for HTTP errors).
  AWS's `isError` result is not a valid result of these methods: clients fail
  while parsing it instead of showing the message.
- For `aws-gateway` targets the upstream's message is passed on without the
  `McpException` prefix, since a deployed gateway has already written it.
- Unreadable answers and streams without an answer fail at once, with our text.
- `initialize` advertises no `logging`, but `logging/setLevel` works. The methods
  AWS refuses get the MCP SDK's error codes.
- For shared URIs, config order decides (after `resource_priority`).
- Catalog entries without a `_meta` of their own have FastMCP's, `{"fastmcp":{"tags":[]}}`.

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
the SDK knows is accepted, 2024-11-05 included.

## HTTP and JSON-RPC

- GET on the endpoint is HTTP 400 with an HTML page, with or without a session.
  DELETE is HTTP 400 without a session, and with one, on a streaming gateway,
  HTTP 405 `{"message":"HTTP DELETE method call is not supported"}`.
- `/mcp/` works like `/mcp`. Other paths are HTTP 400.
- `jsonrpc` missing or `1.0`: HTTP 200 with error `-32700`,
  `Parse error - Invalid JSON format`.
- HTTP 400 with `-32600`: batches, scalars, `initialize` without params or with
  only a version, unknown notifications, `tools/call` without a name.
- A numeric tool name is an `Unknown tool: 5`. Names are case-sensitive. IDs that
  are null, floats or objects are accepted, and so is a list as the `params` of
  `tools/list`.
- With sessions, a request without `Mcp-Session-Id` is HTTP 400 with `-32600`,
  `Missing required Mcp-Session-Id header`. A session accepts another supported
  version header, a second `initialize`, and requests before
  `notifications/initialized`. A client response with an unknown ID is HTTP 200
  with `-32602`, `Invalid parameters: Request with id 77 not found `.

**Here:** GET and DELETE work as the MCP specification describes, `/mcp/`
redirects to `/mcp`, and a malformed `tools/call` is answered as on AWS. The rest
is left to the MCP SDK, which refuses mostly the same requests, but with its own
codes and texts, and is stricter about IDs, names and `params`.

## Paging

`tools/list` returns 30 tools per page, ordered by full tool name, with an opaque
`nextCursor`. `prompts/list`, `resources/list` and `resources/templates/list` do
the same, ordered by name or URI (one first page of templates had 29 entries). An
invalid cursor is HTTP 200 with JSON-RPC error `-32602`:
`Invalid parameters: The nextToken value that you provided is invalid or has expired. Get a new nextToken value and retry your request with it.`

**Here:** the same, adjustable for all four with `server.tools_page_size`. Our
cursors do not expire.

## Header and query parameter propagation

- Header names match case-insensitively and reach a Lambda in the client's own
  spelling. Empty values are kept, the first of several headers wins, and names
  with underscores are dropped.
- Query parameter names match case-insensitively and are delivered as the client
  sent them. Values are URL-decoded, empty ones kept, and the first of several
  wins.
- For Lambda targets the values have to fit in the client context: the compact
  JSON `{"custom":{...}}`, non-ASCII unescaped, may have at most 3583
  **characters**. AWS documents 3583 bytes of its base64 form. Beyond that the
  call fails, also in `_meta.debug`, with
  `Invalid request to Lambda function <function ARN>. Invalid parameter or request content. Check your request parameters and retry.`
  A two-byte UTF-8 character in a header counts as two.

**Here:** the same. Notes:

- The error names the configured function, not an ARN, and the gateway's log says
  how large the context was.
- The client's spelling is only known under `lcgw serve`, `lcgw dev` and
  `localcore_gateway.testing`. Other ASGI servers lower-case header names, and
  then the spelling of the allowlist is used.

## Interceptors

- They run for `initialize`, notifications, `ping`, `tools/list`, `tools/call`,
  unknown methods and tools, unsupported protocol versions, session errors,
  client responses, and requests without `jsonrpc`, without params or with a list
  as arguments. They do not run for GET, DELETE, batches, scalars and bodies that
  are not valid JSON.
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
answered as `application/json`, with the body passed as usual.

If an MCP server sent a log message or an elicitation before the answer, the
function ran twice:

1. Without a `body`, as above. The status code and headers it returned applied to
   the response. When it raised, the client got HTTP 500 as JSON.
2. For the answer, with its `body`, and with `headers` (those of the first run
   included), `statusCode` and `isStreamingResponse: true`. **This time the
   returned body replaced the answer**, and without one the client got `{}`.

The log message and the elicitation reached the client unchanged, and the
function never got their bodies. So the first event of a stream, whatever it is,
seems to cause a run without a body, and an answer after it one with a body.

**Here:** the same. Our own choices, see also [Still unmeasured](#still-unmeasured):

- If the second run fails, the failure is sent as the answer to the request, and
  the stream ends.
- `mcp: {}` in the first run passes the event on.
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

## Creating targets

- Allowlisting `Cookie` or `X-Amzn-*` headers is rejected
  (`Header 'X' is restricted and cannot be configured`), and so are names that
  differ only in case (`Duplicate header name`).
- 11 headers were accepted, although the documentation says 10.

| | Refused | Accepted |
|---|---|---|
| every target | names not matching `([0-9a-zA-Z][-]?){1,100}`, such as with an underscore; a name that is taken | |
| MCP server | an endpoint that is not `https` | |
| Lambda | no tools; two tools of the same name; an unknown schema type | tool names with spaces, `!`, `.`, `/`, `___` or 130 characters; empty descriptions; `required` naming an unknown property; arrays without `items`; odd property names; a top-level `array` schema |
| OpenAPI | no or a repeated `operationId`; no server, or one that is not `https`; Swagger 2.0; a `oneOf` as the body's schema; request bodies other than JSON, XML and the two form types; an allowlisted header that the spec defines | `anyOf` in a property; recursive `$ref`; 3.1.0; server variables; two servers; security schemes; callbacks; operations without responses |
| interceptors | two for REQUEST | one for REQUEST and one for RESPONSE |

**Here:** what AWS refuses is a config error or an ERROR of `lcgw preflight`.
What it accepts has no finding, except a WARN for more than 10 headers and for a
top-level type other than `object`, and a NOTICE for `anyOf`, `allOf` and
callbacks, which AWS documents as unsupported.

## Still unmeasured

What the emulator does in these cases is our guess:

- **Exception level `NONE`:** 5xx errors of OpenAPI targets and Smithy errors are
  hidden; the `McpException` texts for anything but JSON-RPC errors, 401 and 403
  are shown; invalid interceptor output is hidden.
- **OpenAPI:** a recursive `$ref` becomes `{}`. Two parameters of the same name in
  different places are one argument. Any body that is not an object with
  properties is the argument `body`. Objects in a query follow `style` and
  `explode`. A `default` counts for query parameters only. How often AWS retries
  after a 5xx is unknown. `oneOf` outside a body's top level, links, webhooks and
  unusual parameter styles are preflight warnings from the documentation.
- **Smithy:** `errorType` ignores `x-amzn-errortype` and `__type`. `Message` counts
  as `message`. `service` is the signing name, or else the endpoint prefix.
- **MCP servers:** whether creation or name decides who serves a shared URI. What
  becomes of an elicitation if the client accepts JSON only; here it is refused.
- **Interceptors:** a failure in the run for an answer after other events; the
  behavior for MCP tool errors and methods other than `tools/call` in streams;
  `gatewayRequest` after a REQUEST interceptor changed the request; whether
  RESPONSE runs after REQUEST failed; an output without `mcp`.
