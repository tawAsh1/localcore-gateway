from __future__ import annotations

import json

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
