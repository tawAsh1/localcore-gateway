"""Interceptors: an authorization check on requests, a redaction on responses.

Run it (see the comments in interceptors_config.yaml):

    DEMO_TOKEN=demo-token lcgw serve -c examples/interceptors_config.yaml
"""

import hmac
import json
import os
import re

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")


def _output(**mcp):
    return {"interceptorOutputVersion": "1.0", "mcp": mcp}


def authorize(event, _context):
    """REQUEST: answer calls without the right token with HTTP 401, pass all others on."""
    request = event["mcp"]["gatewayRequest"]
    headers = {name.lower(): value for name, value in request["headers"].items()}
    expected = f"Bearer {os.environ['DEMO_TOKEN']}"
    if hmac.compare_digest(headers.get("authorization", "").encode(), expected.encode()):
        return _output()

    body = request["body"]
    request_id = body.get("id") if isinstance(body, dict) else None
    error = {"code": -32001, "message": "Unauthorized"}
    return _output(
        transformedGatewayResponse={"statusCode": 401, "body": {"jsonrpc": "2.0", "id": request_id, "error": error}}
    )


def redact(event, _context):
    """RESPONSE: replace e-mail addresses. An output without a body would lose the response."""
    response = event["mcp"]["gatewayResponse"]
    if "body" not in response:
        # A streamed tool result: AWS does not hand it over (see docs/lambda-handlers.md).
        # Refuse it rather than let it through unredacted.
        raise RuntimeError("cannot redact a streamed response; call without Accept: text/event-stream")
    text = EMAIL.sub("[email]", json.dumps(response["body"]))
    return _output(transformedGatewayResponse={"body": json.loads(text)})
