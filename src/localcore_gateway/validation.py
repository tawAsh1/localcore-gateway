"""Validates tool arguments the way AgentCore does before it calls a target.

The wording of ``_message`` for types, required and additional properties,
enums and minimums was observed on AWS (docs/aws-observed-behavior.md). Other
keywords follow the same style, but their wording is ours.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from jsonschema.exceptions import SchemaError, UnknownType, ValidationError
from jsonschema.validators import Draft202012Validator, validator_for
from jsonschema_specifications import REGISTRY
from referencing.exceptions import Unresolvable

log = logging.getLogger("lcgw")

_PREFIX = "ValidationException - Parameter validation failed: Invalid request parameters:"


def argument_error(tool: str, arguments: dict[str, Any], schema: dict[str, Any]) -> str | None:
    """AWS's error text for arguments that do not match the input schema, or None."""
    try:
        cls = validator_for(schema, default=Draft202012Validator)
        cls.check_schema(schema)
        # An explicit registry: by default jsonschema downloads remote `$ref`s.
        errors = list(cls(schema, registry=REGISTRY).iter_errors(arguments))
    except (SchemaError, UnknownType, Unresolvable, re.error, RecursionError) as exc:
        # The schema is at fault, not the caller.
        log.warning("%s: arguments not validated, its input schema is unusable: %s", tool, str(exc).partition("\n")[0])
        return None
    lines = [f"- {line}" for error in errors for line in _messages(error)]
    return "\n".join([_PREFIX, *lines]) if lines else None


def _messages(error: ValidationError) -> list[str]:
    path = "".join(f"/{p}" for p in error.absolute_path)
    where = f"Field '{path}' " if path else ""
    keyword, expected, value = error.validator, error.validator_value, error.instance

    if keyword == "type":
        names = expected if isinstance(expected, str) else f"[{', '.join(map(str, expected))}]"
        return [f"Field '{path or '/'}' has invalid type: {_type_name(value)} found, {names} expected"]
    if keyword == "required" and isinstance(expected, list):
        # jsonschema reports each missing property separately but names it only in its message.
        name = next(n for n in expected if error.message.startswith(f"{n!r} "))
        return [f"Missing required field(s): '{path + '/' if path else ''}{name}'"]
    if keyword == "additionalProperties" and expected is False:
        declared, patterns = error.schema.get("properties", {}), error.schema.get("patternProperties", {})
        return [
            f"{where}additionalProperties validation failed: property '{name}' is not defined in the schema "
            "and the schema does not allow additional properties"
            for name in value
            if name not in declared and not any(re.search(p, name) for p in patterns)
        ]
    if keyword == "enum":
        detail = f"does not have a value in the enumeration {json.dumps(expected, ensure_ascii=False)}"
    elif keyword in ("minimum", "maximum"):
        detail = f"must have a {keyword} value of {json.dumps(expected)}"
    else:
        detail = error.message
    return [f"{where}{keyword} validation failed: {detail}"]


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    for types, name in ((bool, "boolean"), (int, "integer"), (float, "number"), (str, "string"), (list, "array")):
        if isinstance(value, types):
            return name
    return "object"
