from __future__ import annotations

import json
import logging

import anyio
import pytest

from conftest import free_port
from localcore_gateway import app, console
from localcore_gateway.__main__ import main


def test_tools_shows_no_output_schema_for_a_lambda(tmp_path, capsys):
    (tmp_path / "h.py").write_text("def handler(e, c): return {}\n")
    (tmp_path / "config.yaml").write_text(
        "targets:\n"
        "  - type: lambda\n"
        "    name: t\n"
        "    lambda: { backend: native, handler: h.handler }\n"
        "    tools:\n"
        "      - name: withschema\n"
        "        outputSchema:"
        " { type: object, properties: { ok: { type: boolean } } }\n"
        "      - name: noschema\n"
    )
    rc = main(["tools", "-c", str(tmp_path / "config.yaml")])
    assert rc == 0
    tools = json.loads(capsys.readouterr().out)
    assert [t["name"] for t in tools] == ["t___withschema", "t___noschema"]
    assert not any("outputSchema" in t for t in tools)  # neither does tools/list


LAMBDA = """targets:
  - type: lambda
    name: t
    lambda: { backend: native, handler: h.handler }
    tools: [{ name: f }]
"""


def _config(tmp_path, text):
    (tmp_path / "h.py").write_text("def handler(e, c): return e\n")
    path = tmp_path / "config.yaml"
    path.write_text(text)
    return str(path)


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ("targets: [{ type: lambda", "not valid YAML"),
        (LAMBDA.replace("native", "nativ"), "targets.0.lambda.lambda.backend: Input should be 'native'"),
        ("targets: [{ type: openapi, name: api, spec_file: no.json }]", "target 'api' (openapi): cannot read"),
        (
            "targets: [{ type: openapi, name: api, spec: { openapi: 3.0.0, servers: [{ url: /v1 }], paths: {} } }]",
            "openapi target 'api': server URL '/v1' is not absolute; set base_url",
        ),
    ],
    ids=["yaml", "schema", "missing-spec", "relative-server"],
)
def test_config_errors_are_messages_not_tracebacks(tmp_path, capsys, config, expected):
    with pytest.raises(SystemExit) as exit_:
        main(["tools", "-c", _config(tmp_path, config)])
    assert exit_.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("error: ")
    assert expected in err


def test_missing_config_file(tmp_path, capsys):
    with pytest.raises(SystemExit):
        main(["serve", "-c", str(tmp_path / "no.yaml")])
    assert "no.yaml: No such file" in capsys.readouterr().err


def test_unreachable_mcp_server_is_named(tmp_path, capsys):
    url = f"http://127.0.0.1:{free_port()}/mcp"
    with pytest.raises(SystemExit):
        main(["tools", "-c", _config(tmp_path, f"targets: [{{ type: mcp, name: notes, url: '{url}' }}]")])
    assert "error: target 'notes' (mcp): Client failed to connect" in capsys.readouterr().err


def test_config_errors_do_not_show_secrets(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("TOKEN", "s3cret")
    with pytest.raises(SystemExit):
        main(["tools", "-c", _config(tmp_path, "server: { port: \"${TOKEN}\" }\n" + LAMBDA)])
    err = capsys.readouterr().err
    assert "server.port" in err
    assert "s3cret" not in err


def test_unexpected_errors_keep_their_traceback():
    with pytest.raises(KeyError), console.startup_errors():
        raise KeyError("bug")


def test_dev_says_how_to_recover(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("LCGW_CONFIG", _config(tmp_path, "targets: ["))
    with pytest.raises(SystemExit):
        app.asgi()
    assert "save the config or a handler to try again" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["t___f", "--data", "{a:1}"], "--data is not valid JSON"),
        (["t___f", "--data", "[1]"], "--data must be a JSON object"),
        (["t___g"], "unknown tool 'g' on target 't'; have ['f']"),
    ],
)
def test_invoke_usage_errors(tmp_path, capsys, args, expected):
    assert main(["invoke", "-c", _config(tmp_path, LAMBDA), *args]) == 2
    assert expected in capsys.readouterr().err


def test_log_filters():
    def record(name, level, exc=None):
        return logging.LogRecord(name, level, "", 0, "m", None, (type(exc), exc, None) if exc else None)

    sse = "mcp.server.streamable_http"
    assert not console._worth_showing(record(sse, logging.ERROR, anyio.ClosedResourceError()))
    assert console._worth_showing(record(sse, logging.ERROR, ValueError()))
    assert not console._not_client_chatter(record("httpx", logging.INFO))
    assert console._not_client_chatter(record("httpx", logging.WARNING))
