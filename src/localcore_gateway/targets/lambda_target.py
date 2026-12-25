"""Lambda gateway target: AgentCore-faithful MCP <-> Lambda translation.

AgentCore Gateway invokes the Lambda with the **tool input arguments as the
event payload**, and passes a faithful ``context.client_context.custom`` map.
Per the AWS docs the custom map contains, notably,
``bedrockAgentCoreToolName`` = the **prefixed** ``<target>___<tool>`` name
(the handler is expected to strip the ``___`` prefix itself), plus message /
request / mcp-message / gateway / target identifiers, and the propagated
headers and query parameters when there are any. One Lambda target can
back many tools; the handler branches on the (stripped) tool name. The
Lambda's return value becomes the MCP tool result.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from mcp.types import CallToolResult
from pydantic import ValidationError

from localcore_gateway.config import GatewayConfig, LambdaTargetConfig
from localcore_gateway.lambda_emu import make_invoker
from localcore_gateway.propagation import Exchange
from localcore_gateway.targets.base import NAME_SEP, Target, ToolDef, ToolOutcome

# AWS documents 3583 bytes for the base64 form, but a 3000-byte header value
# got through and a 3500-byte one did not. That fits this limit on the JSON.
_MAX_CLIENT_CONTEXT = 3583


def lambda_outcome(payload: Any, logs: list[str] | None = None) -> ToolOutcome:
    """What a function's return value becomes: an MCP result if it looks like one, else data."""
    logs = logs or []
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), list):
        return ToolOutcome(payload=payload, logs=logs)
    try:
        result = CallToolResult.model_validate(payload)
    except ValidationError as exc:
        # AWS sends these on, and it is the client that fails to read them.
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:3])
        return ToolOutcome(
            payload={"errorType": "InvalidToolResult", "errorMessage": f"returned an invalid MCP result: {problems}"},
            is_error=True,
            logs=logs,
        )
    return ToolOutcome(payload=payload, is_error=result.isError, logs=logs, mcp_result=result)


class LambdaTarget(Target):
    def __init__(self, cfg: LambdaTargetConfig, gateway_cfg: GatewayConfig) -> None:
        self._cfg = cfg
        self._gateway_id = gateway_cfg.server.name
        self._invoker = make_invoker(
            cfg.lambda_,
            code_roots=gateway_cfg.resolved_code_roots(cfg.lambda_),
            env_file=gateway_cfg.resolved_env_file(cfg.lambda_),
            python=gateway_cfg.resolved_python(cfg.lambda_),
        )
        self._tools = {
            t.name: ToolDef(
                name=t.name,
                description=t.description,
                input_schema=t.input_schema,
                output_schema=t.output_schema,
            )
            for t in gateway_cfg.effective_tools(cfg)
        }

    @property
    def name(self) -> str:
        return self._cfg.name

    def list_tools(self) -> list[ToolDef]:
        return list(self._tools.values())

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> ToolOutcome:
        if tool_name not in self._tools:
            return ToolOutcome(
                payload={
                    "errorMessage": f"unknown tool {tool_name!r} on target {self._cfg.name!r}",
                    "errorType": "ToolNotFound",
                },
                is_error=True,
            )

        exchange = Exchange(self._cfg.metadata_configuration, self._cfg.name)
        # AgentCore contract (AWS docs): event == tool arguments; the custom
        # map carries the **prefixed** tool name (handler strips `___`) plus
        # the documented identifiers, so handlers written to the AWS
        # boilerplate work unchanged here.
        client_context = {
            "bedrockAgentCoreMessageVersion": "1.0",
            "bedrockAgentCoreAwsRequestId": str(uuid.uuid4()),
            "bedrockAgentCoreMcpMessageId": str(uuid.uuid4()),
            "bedrockAgentCoreGatewayId": self._gateway_id,
            "bedrockAgentCoreTargetId": self._cfg.name,
            "bedrockAgentCoreToolName": f"{self._cfg.name}{NAME_SEP}{tool_name}",
            **exchange.client_context(self._cfg.lambda_.propagated_headers_encoding),
        }
        size = len(json.dumps({"custom": client_context}, ensure_ascii=False, separators=(",", ":")).encode())
        if size > _MAX_CLIENT_CONTEXT:
            return ToolOutcome(
                payload=f"Invalid request to Lambda function: the client context with the propagated headers and "
                f"query parameters is {size} bytes, over the limit of {_MAX_CLIENT_CONTEXT}",
                is_error=True,
            )
        try:
            result = await self._invoker.invoke(arguments, client_context=client_context)
        except Exception as exc:  # noqa: BLE001  # init failure / sam endpoint down -> tool error
            return ToolOutcome(
                payload={"errorMessage": str(exc), "errorType": type(exc).__name__},
                is_error=True,
            )
        if result.errored:
            return ToolOutcome(payload=result.payload, is_error=True, logs=result.logs)
        return lambda_outcome(result.payload, result.logs)

    async def aclose(self) -> None:
        await self._invoker.aclose()
