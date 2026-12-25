"""SigV4 outbound auth, shared by every target type that supports it.

AgentCore signs with the gateway's service role; the local analog is the AWS
credential chain (or ``auth.profile``). Needs the ``aws`` extra.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode

import httpx

from localcore_gateway.aws_deps import require_boto3


class SigV4Auth(httpx.Auth):
    """SigV4-signs every request (IAM auth).

    ``service`` is the signing scope: ``bedrock-agentcore`` for aws-gateway
    passthrough, ``auth.service`` for all others. ``requires_request_body``:
    the signature covers the payload hash, so httpx must materialize
    ``request.content`` (and Content-Length) before the auth flow runs.

    Pass it to :func:`localcore_gateway.propagation.instrument` as the signer,
    not to the client as ``auth``: it must see the propagated values.
    ``signed_headers`` (their names) and all ``x-amz-*`` headers are part of
    the signature, so AWS receives them as sent.
    """

    requires_request_body = True

    def __init__(self, auth: Any, *, service: str, kind: str, signed_headers: Iterable[str] = ()) -> None:
        self._signed_headers = {n.lower() for n in signed_headers}
        boto3 = require_boto3()
        from botocore.auth import SigV4Auth as Signer

        session = boto3.Session(profile_name=auth.profile, region_name=auth.region)
        region = session.region_name
        if not region:
            raise ValueError(f"{kind} target: auth.region is required (no region found in the AWS profile chain)")
        creds = session.get_credentials()
        if creds is None:
            raise ValueError(f"{kind} target: no AWS credentials found (set auth.profile or the default chain)")
        self._signer = Signer(creds, service, region)

    def auth_flow(self, request: httpx.Request):
        from botocore.awsrequest import AWSRequest

        if request.url.query:
            # AWS verifies the strictly encoded form of the query, while botocore
            # signs it as it is; httpx's own has `+` for a space.
            query = urlencode(parse_qsl(request.url.query.decode(), keep_blank_values=True), quote_via=quote)
            request.url = request.url.copy_with(query=query.encode())
        headers = {"Content-Type": request.headers.get("content-type", "application/json")}
        headers |= {k: v for k, v in request.headers.items() if k in self._signed_headers or k.startswith("x-amz-")}
        aws_req = AWSRequest(method=request.method, url=str(request.url), data=request.content, headers=headers)
        self._signer.add_auth(aws_req)
        # Copy what signing added (Authorization, X-Amz-Date, and the session
        # token when present) onto the real request. `host` is signed from
        # the URL and sent by httpx itself, consistently.
        for k, v in aws_req.headers.items():
            request.headers[k] = v
        yield request


def build_signer(cfg: Any, kind: str, service: str | None = None) -> SigV4Auth | None:
    """The signer for a target config with ``auth.type: sigv4``, else None."""
    if cfg.auth.type != "sigv4":
        return None
    return SigV4Auth(
        cfg.auth,
        service=service or cfg.auth.service,
        kind=kind,
        signed_headers=cfg.metadata_configuration.allowed_request_headers,
    )
