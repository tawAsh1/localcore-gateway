from __future__ import annotations

import logging

import pytest
from fastmcp import Client

from localcore_gateway.config import GatewayConfig
from localcore_gateway.gateway import build_gateway
from localcore_gateway.history import InvocationLog


def _cfg(contract_checks: str) -> GatewayConfig:
    # A mock target is the vehicle: its canned response deliberately violates
    # its own declared output schema, and its input schema requires an int.
    return GatewayConfig.model_validate(
        {
            "server": {"contract_checks": contract_checks},
            "targets": [
                {
                    "type": "mock",
                    "name": "m",
                    "tools": [
                        {
                            "name": "bad",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"a": {"type": "integer"}},
                                "required": ["a"],
                            },
                            "outputSchema": {
                                "type": "object",
                                "properties": {"ok": {"type": "boolean"}},
                                "required": ["ok"],
                            },
                            "response": {"ok": "not-a-bool"},
                        },
                        {"name": "good", "response": "fine"},
                    ],
                }
            ],
        }
    )


async def _call(cfg, name, args, history=None):
    mcp, targets = build_gateway(cfg, history=history)
    try:
        async with Client(mcp) as c:
            return await c.call_tool(name, args, raise_on_error=False)
    finally:
        for t in targets:
            await t.aclose()


async def test_off_passes_violating_payload_untouched():
    res = await _call(_cfg("off"), "m___bad", {"a": 1})
    assert not res.is_error
    assert res.content[0].text == '{"ok":"not-a-bool"}'


async def test_warn_passes_payload_and_flags(caplog):
    history = InvocationLog(10)
    with caplog.at_level(logging.WARNING, logger="lcgw"):
        res = await _call(_cfg("warn"), "m___bad", {"a": 1}, history=history)
    assert not res.is_error
    assert res.content[0].text == '{"ok":"not-a-bool"}'  # still passes through
    assert any("contract violation" in r.getMessage() for r in caplog.records)
    records, _ = history.since(0)
    assert "'not-a-bool' is not of type 'boolean'" in records[0]["contract_violation"]
    # `lcgw tail` marks violating lines.
    from localcore_gateway.__main__ import _format_invocation

    assert "[contract:" in _format_invocation(records[0])


async def test_error_returns_contract_violation_envelope_for_output():
    history = InvocationLog(10)
    res = await _call(_cfg("error"), "m___bad", {"a": 1}, history=history)
    assert res.is_error
    text = "".join(getattr(b, "text", "") for b in res.content)
    assert "ContractViolation" in text
    assert "'not-a-bool' is not of type 'boolean'" in text
    records, _ = history.since(0)
    assert records[0]["is_error"]
    assert records[0]["contract_violation"] is not None


@pytest.mark.parametrize("checks", ["off", "warn", "error"])
async def test_arguments_are_validated_whatever_the_setting(checks):
    history = InvocationLog(10)
    res = await _call(_cfg(checks), "m___bad", {"a": "x"}, history=history)
    assert res.is_error
    assert res.content[0].text.startswith("ValidationException - ")
    assert history.since(0)[0][0]["contract_violation"] is None


async def test_valid_calls_unaffected_in_error_mode():
    res = await _call(_cfg("error"), "m___good", {})
    assert not res.is_error


def test_contract_checks_value_validated():
    with pytest.raises(ValueError, match="contract_checks"):
        GatewayConfig.model_validate({"server": {"contract_checks": "strict"}})
