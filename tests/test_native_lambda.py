from __future__ import annotations

import re
import textwrap

import pytest

from localcore_gateway.config import LambdaFunctionConfig
from localcore_gateway.lambda_emu.native import NativeLambdaInvoker

HANDLER = textwrap.dedent(
    """
    def handler(event, context):
        tool = context.client_context.custom.get("bedrockAgentCoreToolName")
        print(f"hello from {tool}")
        if tool == "boom":
            raise RuntimeError("nope")
        return {"tool": tool, "event": event,
                "fn": context.function_name,
                "mem": context.memory_limit_in_mb}
    """
)


def _cfg(tmp_path) -> LambdaFunctionConfig:
    (tmp_path / "h.py").write_text(HANDLER)
    return LambdaFunctionConfig(
        backend="native",
        handler="h.handler",
        code_root=str(tmp_path),
        function_name="t-fn",
        memory_mb=256,
    )


async def test_event_context_and_client_context(tmp_path):
    inv = NativeLambdaInvoker(_cfg(tmp_path), code_roots=[str(tmp_path)])
    res = await inv.invoke({"x": 1}, client_context={"bedrockAgentCoreToolName": "echo"})
    assert not res.errored
    assert res.payload == {
        "tool": "echo",
        "event": {"x": 1},
        "fn": "t-fn",
        "mem": "256",
    }


async def test_cloudwatch_log_framing(tmp_path):
    inv = NativeLambdaInvoker(_cfg(tmp_path), code_roots=[str(tmp_path)])
    res = await inv.invoke({}, client_context={"bedrockAgentCoreToolName": "x"})
    text = "\n".join(res.logs)
    # First invoke is a cold start (fresh subprocess), exactly like Lambda.
    assert res.logs[0].startswith("INIT_START")
    assert any(ln.startswith("START RequestId: ") for ln in res.logs)
    assert "hello from x" in text
    assert any(ln.startswith("END RequestId: ") for ln in res.logs)
    assert any(ln.startswith("REPORT RequestId: ") for ln in res.logs)


async def test_error_envelope(tmp_path):
    inv = NativeLambdaInvoker(_cfg(tmp_path), code_roots=[str(tmp_path)])
    res = await inv.invoke({}, client_context={"bedrockAgentCoreToolName": "boom"})
    assert res.errored
    assert res.function_error == "Unhandled"
    assert res.payload["errorType"] == "RuntimeError"
    assert res.payload["errorMessage"] == "nope"
    assert isinstance(res.payload["stackTrace"], list)


async def test_soft_timeout(tmp_path):
    (tmp_path / "slow.py").write_text("import time\ndef handler(e, c):\n    time.sleep(5)\n    return 1\n")
    cfg = LambdaFunctionConfig(
        backend="native",
        handler="slow.handler",
        code_root=str(tmp_path),
        timeout_sec=0.3,
    )
    inv = NativeLambdaInvoker(cfg, code_roots=[str(tmp_path)])
    res = await inv.invoke({}, client_context={})
    assert res.errored
    assert list(res.payload) == ["errorType", "errorMessage"]
    assert res.payload["errorType"] == "Sandbox.Timedout"
    assert re.fullmatch(
        r"RequestId: [0-9a-f-]{36} Error: Task timed out after 0\.30 seconds", res.payload["errorMessage"]
    )


async def _result(tmp_path, body):
    (tmp_path / "r.py").write_text(
        "import collections, datetime, decimal, sys\nN = collections.namedtuple('N', 'a b')\nCALLS = []\n"
        f"def handler(event, context):\n    CALLS.append(1)\n    {body}\n"
    )
    inv = NativeLambdaInvoker(LambdaFunctionConfig(handler="r.handler"), code_roots=[str(tmp_path)])
    try:
        return await inv.invoke({"n": 1}), await inv.invoke({"n": 2})
    finally:
        await inv.aclose()


# As awslambdaric, the runtime of AWS's Python functions, encodes them.
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("[decimal.Decimal('3'), decimal.Decimal('1.5')]", [3, 1.5]),
        ("{'b': b'ab'}", {"b": "ab"}),
        ("[N(1, N(2, 3))]", [{"a": 1, "b": {"a": 2, "b": 3}}]),
        ("(1, 2)", [1, 2]),
        ("{1: 2, None: 3}", {"1": 2, "null": 3}),
        ("b'{\"a\": 1}'", {"a": 1}),
        ("b'plain'", "plain"),
    ],
)
async def test_results_are_encoded_like_the_lambda_runtime(tmp_path, value, expected):
    res, _ = await _result(tmp_path, f"return {value}")
    assert not res.errored
    assert res.payload == expected


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("{1, 2}", "Object of type set is not JSON serializable"),
        ("{'t': datetime.datetime(2026, 1, 1)}", "Object of type datetime is not JSON serializable"),
        ("CALLS.append(CALLS) or CALLS", "Circular reference detected"),
    ],
)
async def test_results_lambda_cannot_encode(tmp_path, value, message):
    res, _ = await _result(tmp_path, f"return {value}")
    assert res.errored
    assert res.payload["errorType"] == "Runtime.MarshalError"
    assert res.payload["errorMessage"] == f"Unable to marshal response: {message}"
    assert res.payload["requestId"]


async def test_too_large_result(tmp_path):
    fits, too_large = await _result(tmp_path, "return 'x' * (6291554 if event['n'] == 1 else 6291555)")
    assert not fits.errored
    assert too_large.payload == {
        "errorMessage": "Response payload size exceeded maximum allowed payload size (6291556 bytes).",
        "errorType": "Function.ResponseSizeTooLarge",
    }


async def test_exit_ends_the_environment(tmp_path):
    first, second = await _result(tmp_path, "print('bye', len(CALLS)); sys.exit(1)")
    for res in (first, second):
        assert res.payload["errorType"] == "Runtime.ExitError"
        assert res.payload["errorMessage"].endswith(" Error: Runtime exited with error: exit status 1")
        assert "bye 1" in res.logs  # each in a fresh environment
        assert res.logs[0].startswith("INIT_START")


async def test_stack_trace_starts_in_the_handler(tmp_path):
    res, _ = await _result(tmp_path, "raise ValueError('x')")
    assert "r.py" in res.payload["stackTrace"][0]
    assert res.payload["requestId"]
