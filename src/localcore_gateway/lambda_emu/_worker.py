"""Subprocess Lambda runtime (one per target = one warm execution env).

Launched by the native backend by absolute file path
(``<python> <this_file> --fd N``) -- NOT ``-m`` -- so the target's chosen
interpreter need not have localcore-gateway installed. This module is
stdlib-only and self-contained. The parent and this process talk
length-prefixed JSON over the inherited socket fd ``N``.

Isolation is the whole point: this process's ``sys.path`` is ONLY the target's
code roots (plus the chosen interpreter's stdlib/site), so two targets whose
handlers share a top-level module name (the monorepo case: every service has
``handler.py``) never collide -- they live in different interpreters, and each
target can use its own venv (its own deps + Python version).

Protocol
--------
parent -> worker  ``{"op":"init","handler":..,"code_roots":[..]}``
worker -> parent  ``{"ok":true,"output":str}`` | ``{"ok":false,"error":{..}}``
parent -> worker  ``{"op":"invoke","event":..,"client_context":{..},"ctx":{..}}``
worker -> parent  ``{"ok":bool,"payload":..,"function_error":str|None,
                     "output":str,"max_rss_mb":int}``
"""

from __future__ import annotations

import argparse
import contextlib
import decimal
import importlib
import importlib.util
import inspect
import io
import json
import socket
import struct
import sys
import traceback
from pathlib import Path
from typing import Any


def _recv(sock: socket.socket) -> dict[str, Any] | None:
    hdr = _recvn(sock, 4)
    if hdr is None:
        return None
    (length,) = struct.unpack(">I", hdr)
    body = _recvn(sock, length)
    if body is None:
        return None
    return json.loads(body)


def _recvn(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _send(sock: socket.socket, obj: dict[str, Any]) -> None:
    body = json.dumps(obj, default=str).encode()
    sock.sendall(struct.pack(">I", len(body)) + body)


def _safe_resolve(p: str) -> str:
    try:
        return str(Path(p).resolve())
    except OSError:
        return p


def _resolve_handler(spec: str) -> Any:
    if ":" in spec:
        file_part, attr = spec.split(":", 1)
        path = next(
            (p for p in (Path(r) / file_part for r in sys.path) if p.exists()),
            Path(file_part),
        ).resolve()
        modname = f"_lcgw_handler_{path.stem}"
        ms = importlib.util.spec_from_file_location(modname, path)
        if ms is None or ms.loader is None:
            raise ImportError(f"cannot load handler file: {path}")
        mod = importlib.util.module_from_spec(ms)
        sys.modules[modname] = mod
        ms.loader.exec_module(mod)
    else:
        modpath, attr = spec.rsplit(".", 1)
        mod = importlib.import_module(modpath)
    fn = getattr(mod, attr, None)
    if not callable(fn):
        raise AttributeError(f"handler {attr!r} not found / not callable in {spec}")  # noqa: TRY004
    return fn


def _max_rss_mb() -> int:
    try:
        import resource

        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(rss / (1024 if sys.platform != "darwin" else 1024 * 1024))
    except Exception:  # noqa: BLE001
        return 0


# Lambda's limit for a synchronous response, as its error message states it.
_MAX_RESPONSE_BYTES = 6291556


class _Context:
    """Minimal AWS Lambda context (the subprocess builds it from ctx fields)."""

    def __init__(self, c: dict[str, Any]) -> None:
        self.function_name = c["function_name"]
        self.function_version = "$LATEST"
        self.invoked_function_arn = c["arn"]
        self.memory_limit_in_mb = str(c["memory_mb"])
        self.aws_request_id = c["aws_request_id"]
        self.log_group_name = f"/aws/lambda/{c['function_name']}"
        self.log_stream_name = c["log_stream"]
        self._deadline_ms = c["deadline_ms"]
        cc = c.get("client_context") or {}
        self.client_context = type("ClientContext", (), {"custom": cc, "env": {}, "client": {}})()
        self.identity = type(
            "CognitoIdentity",
            (),
            {"cognito_identity_id": None, "cognito_identity_pool_id": None},
        )()

    def get_remaining_time_in_millis(self) -> int:
        import time

        return max(0, int(self._deadline_ms - time.time() * 1000.0))


class _ResponseTooLargeError(Exception):
    pass


class _Sink(io.BytesIO):
    """In-memory stdout/stderr that still has a real fd (for faulthandler, subprocess, ...)."""

    def fileno(self) -> int:
        return 2


class _Capture:
    """Process-wide stdout/stderr capture.

    Installed BEFORE the handler module is imported: anything that binds the
    stream at import time (``logging.basicConfig()``, ``StreamHandler()``)
    must hold the captured stream, not the raw one.
    """

    def __init__(self) -> None:
        self._sink = _Sink()
        self.stream = io.TextIOWrapper(self._sink, encoding="utf-8", errors="backslashreplace", write_through=True)

    def take(self) -> str:
        """Everything written since the last take()."""
        data = self._sink.getvalue()
        self._sink.seek(0)
        self._sink.truncate()
        return data.decode("utf-8", errors="replace")


def _json_default(obj: Any) -> Any:
    """What Lambda's Python runtime (awslambdaric) encodes beyond plain JSON types."""
    if isinstance(obj, decimal.Decimal):  # DynamoDB's numbers
        return int(obj) if obj.is_finite() and obj == obj.to_integral_value() else float(obj)
    if isinstance(obj, bytes):
        return obj.decode()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _namedtuples_to_dicts(obj: Any) -> Any:
    if isinstance(obj, tuple) and hasattr(obj, "_asdict"):
        obj = obj._asdict()
    if isinstance(obj, dict):
        return {k: _namedtuples_to_dicts(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_namedtuples_to_dicts(v) for v in obj]
    return obj


def _marshal(payload: Any) -> Any:
    """The handler's result as the caller of a real function gets it. Raises like the runtime."""
    if isinstance(payload, bytes):  # sent as it is
        body = payload.decode(errors="replace")
    else:
        json.dumps(payload, default=_json_default)  # first: it detects circular references
        body = json.dumps(_namedtuples_to_dicts(payload), default=_json_default, ensure_ascii=False)
    if len(body.encode(errors="surrogatepass")) > _MAX_RESPONSE_BYTES:
        raise _ResponseTooLargeError
    try:
        return json.loads(body)
    except ValueError:  # bytes that are not JSON
        return body


def _invoke(fn: Any, event: Any, ctx: _Context, capture: _Capture) -> dict[str, Any]:
    payload: Any
    function_error: str | None = None
    try:
        if inspect.iscoroutinefunction(fn):
            import asyncio

            payload = asyncio.run(fn(event, ctx))
        else:
            payload = fn(event, ctx)
    except SystemExit as exc:  # ends the runtime: the parent starts a new one for the next invoke
        code = exc.code if isinstance(exc.code, int) else int(exc.code is not None)
        capture.stream.write("".join(traceback.format_exception(exc)))
        return {"exit_status": code, "output": capture.take(), "max_rss_mb": _max_rss_mb()}
    except BaseException as exc:  # noqa: BLE001  # Lambda: any failure -> envelope
        function_error = "Unhandled"
        tb = exc.__traceback__
        payload = {
            "errorMessage": str(exc),
            "errorType": type(exc).__name__,
            "requestId": ctx.aws_request_id,
            "stackTrace": traceback.format_tb(tb.tb_next if tb else None),  # without this function
        }
        capture.stream.write("".join(traceback.format_exception(exc)))
    else:
        try:
            payload = _marshal(payload)
        except _ResponseTooLargeError:
            function_error = "Unhandled"
            payload = {
                "errorMessage": "Response payload size exceeded maximum allowed payload size "
                f"({_MAX_RESPONSE_BYTES} bytes).",
                "errorType": "Function.ResponseSizeTooLarge",
            }
        except Exception as exc:  # noqa: BLE001  # e.g. a datetime, a circular reference
            function_error = "Unhandled"
            payload = {
                "errorMessage": f"Unable to marshal response: {exc}",
                "errorType": "Runtime.MarshalError",
                "requestId": ctx.aws_request_id,
                "stackTrace": [],
            }
    return {
        "ok": function_error is None,
        "payload": payload,
        "function_error": function_error,
        "output": capture.take(),
        "max_rss_mb": _max_rss_mb(),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fd", type=int, required=True)
    fd = ap.parse_args().fd
    sock = socket.socket(fileno=fd)
    capture = _Capture()

    init = _recv(sock)
    if init is None or init.get("op") != "init":
        return
    try:
        # Drop our own dir (added by launching this file directly) so the
        # handler's namespace is only stdlib + interpreter site + code_roots.
        here = str(Path(__file__).resolve().parent)
        sys.path[:] = [p for p in sys.path if p and _safe_resolve(p) != here]
        for root in reversed(init["code_roots"]):
            if root not in sys.path:
                sys.path.insert(0, root)
        with contextlib.redirect_stdout(capture.stream), contextlib.redirect_stderr(capture.stream):
            fn = _resolve_handler(init["handler"])
        _send(sock, {"ok": True, "output": capture.take()})
    except BaseException as exc:  # noqa: BLE001  # report init failure, then exit
        _send(
            sock,
            {
                "ok": False,
                "error": {
                    "errorMessage": str(exc),
                    "errorType": type(exc).__name__,
                    "stackTrace": traceback.format_tb(exc.__traceback__),
                },
            },
        )
        return

    while True:
        req = _recv(sock)
        if req is None or req.get("op") != "invoke":
            return
        ctx = _Context(req["ctx"])
        with contextlib.redirect_stdout(capture.stream), contextlib.redirect_stderr(capture.stream):
            resp = _invoke(fn, req["event"], ctx, capture)
        with contextlib.suppress(BrokenPipeError, ConnectionError):
            _send(sock, resp)


if __name__ == "__main__":
    main()
