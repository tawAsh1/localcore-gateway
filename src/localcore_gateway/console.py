"""What the ``lcgw`` commands print besides their output: logs and startup errors."""

from __future__ import annotations

import contextlib
import logging
import sys
from collections.abc import Iterator

import anyio
import httpx
import yaml
from mcp import McpError
from pydantic import ValidationError

# What a wrong config, a missing file or an unreachable upstream raises.
# Anything else is a bug and keeps its traceback.
_EXPECTED = (OSError, ValueError, RuntimeError, ImportError, yaml.YAMLError, httpx.HTTPError, McpError)


def _worth_showing(record: logging.LogRecord) -> bool:
    # The MCP SDK logs a traceback whenever a client disconnects normally.
    return not (
        record.name == "mcp.server.streamable_http"
        and record.exc_info
        and isinstance(record.exc_info[1], anyio.ClosedResourceError)
    )


def _not_client_chatter(record: logging.LogRecord) -> bool:
    return record.levelno >= logging.WARNING or not record.name.startswith(("httpx", "mcp.client"))


def setup_logging(*, server: bool) -> None:
    """Log to stderr. One-shot commands leave out the HTTP requests they make themselves."""
    # Filters on the handler, not the loggers: those are shared with whoever embeds the gateway.
    handler = logging.StreamHandler()
    handler.addFilter(_worth_showing)
    if not server:
        handler.addFilter(_not_client_chatter)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s | %(message)s",
        handlers=[handler],
    )


def describe_error(exc: BaseException) -> str:
    """The error for someone who edits the config, without a traceback."""
    if isinstance(exc, ValidationError):
        # Not str(exc): it shows the input, which can be an expanded secret.
        lines = [f"{'.'.join(map(str, e['loc'])) or 'config'}: {e['msg']}" for e in exc.errors(include_input=False)]
        text = "\n  ".join(["invalid config", *lines])
    elif isinstance(exc, yaml.YAMLError):
        text = f"not valid YAML: {exc}"
    elif isinstance(exc, OSError) and exc.filename:
        text = f"cannot read {exc.filename}: {exc.strerror}"
    else:
        text = str(exc) or type(exc).__name__
    return ": ".join([*getattr(exc, "__notes__", []), text])


@contextlib.contextmanager
def startup_errors(hint: str = "") -> Iterator[None]:
    """Turn the expected errors of loading a config into a message and exit code 2."""
    try:
        yield
    except _EXPECTED as exc:
        print(f"error: {describe_error(exc)}{hint}", file=sys.stderr, flush=True)
        raise SystemExit(2) from exc
