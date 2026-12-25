"""AWS-gateway passthrough target: a REAL deployed AgentCore Gateway, proxied.

No AWS analog as a target type -- this exists purely for the hybrid debugging
workflow: run the one target you're developing locally (lambda / openapi /
mcp) while every other tool of your production toolset passes through to the
deployed gateway, all behind one local MCP endpoint. A deployed gateway is
itself an MCP server over streamable HTTP, so all the MCP-passthrough
machinery is reused as-is (eager discovery, persistent session with re-open,
resync); what differs is naming and auth:

* The remote tools already carry AgentCore's ``remoteTarget___tool`` names
  and are exposed **verbatim** -- ``prefix_tools = False``, no local
  ``<name>___`` prefix (re-prefixing would double it). ``name`` is for
  identification/logging only; a collision with another target's tool is a
  config error (build) or that target's error (resync).
* Outbound auth is ``bearer`` (OAuth/JWT-configured gateways) or ``sigv4``
  (IAM): each request is SigV4-signed for the ``bedrock-agentcore`` service
  via botocore. sigv4 needs the ``aws`` extra (boto3).
"""

from __future__ import annotations

from typing import Any

from fastmcp.client.transports import ClientTransport

from localcore_gateway.sigv4 import build_signer
from localcore_gateway.targets.mcp_target import MCPTarget, PropagatingHttpTransport
from localcore_gateway.targets.openapi_target import _ApiKeyAuth


class AWSGatewayTarget(MCPTarget):
    """MCPTarget pointed at a real gateway: verbatim names, AWS auth."""

    _kind = "aws-gateway"
    prefix_tools = False  # remote names are already `remoteTarget___tool`
    validates_arguments = False  # the deployed gateway does

    @staticmethod
    def _describe(operation: str, message: str) -> str:  # noqa: ARG004  # already the deployed gateway's wording
        return message

    def _transport(self, *, keep_alive: bool = True) -> ClientTransport:  # noqa: ARG002  # http has no keep_alive
        cfg: Any = self._cfg  # AWSGatewayTargetConfig (duck-compatible with the base)
        auth = _ApiKeyAuth("header", "Authorization", f"Bearer {cfg.auth.value}") if cfg.auth.type == "bearer" else None
        signer = build_signer(cfg, self._kind, service="bedrock-agentcore")
        return PropagatingHttpTransport(cfg.url, headers=dict(cfg.headers), auth=auth, signer=signer)
