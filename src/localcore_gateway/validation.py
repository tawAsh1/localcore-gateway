"""Validates tool arguments the way AgentCore does before it calls a target.

The wording was observed on AWS (docs/aws-observed-behavior.md), except for
the keywords ``_messages`` has no text of its own for.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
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
        validator = cls(schema, registry=REGISTRY)
        lines = [f"- {line}" for error in validator.iter_errors(arguments) for line in _messages(error, validator)]
    except (SchemaError, UnknownType, Unresolvable, re.error, RecursionError) as exc:
        # The schema is at fault, not the caller.
        log.warning("%s: arguments not validated, its input schema is unusable: %s", tool, str(exc).partition("\n")[0])
        return None
    return "\n".join([_PREFIX, *lines]) if lines else None


# Keyword -> the end of its line, given the keyword's value and the invalid instance.
_DETAILS: dict[str, Callable[[Any, Any], str]] = {
    "enum": lambda expected, _: f"does not have a value in the enumeration {json.dumps(expected, ensure_ascii=False)}",
    "const": lambda expected, _: (
        f"must be the constant value '{expected if isinstance(expected, str) else _json(expected)}'"
    ),
    "minimum": lambda expected, _: f"must have a minimum value of {expected}",
    "maximum": lambda expected, _: f"must have a maximum value of {expected}",
    "exclusiveMinimum": lambda expected, _: f"must have an exclusive minimum value of {expected}",
    "exclusiveMaximum": lambda expected, _: f"must have an exclusive maximum value of {expected}",
    "multipleOf": lambda expected, _: f"must be multiple of {expected}",
    "minLength": lambda expected, _: f"must be at least {expected} characters long",
    "maxLength": lambda expected, _: f"must be at most {expected} characters long",
    "pattern": lambda expected, _: f"does not match the regex pattern {expected}",
    "minItems": lambda expected, value: f"must have at least {expected} items but found {len(value)}",
    "maxItems": lambda expected, value: f"must have at most {expected} items but found {len(value)}",
    "uniqueItems": lambda *_: "must have only unique items in the array",
    "minProperties": lambda expected, _: f"must have at least {expected} properties",
    "maxProperties": lambda expected, _: f"must have at most {expected} properties",
    "not": lambda expected, _: f"must not be valid to the schema {_json(expected)}",
}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _messages(error: ValidationError, validator: Any) -> list[str]:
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
    branches = [line for e in error.context or () for line in _messages(e, validator)]
    if keyword == "anyOf" and branches:
        return branches
    if keyword == "oneOf":
        valid = [str(i) for i, sub in enumerate(expected) if validator.evolve(schema=sub).is_valid(value)]
        detail = f"must be valid to one and only one schema, but {len(valid)} are valid"
        if valid:
            detail += f" with indexes '{', '.join(valid)}'"
    else:
        detail = _DETAILS[keyword](expected, value) if keyword in _DETAILS else error.message
    return [f"{where}{keyword} validation failed: {detail}", *branches]


def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    for types, name in ((bool, "boolean"), (int, "integer"), (float, "number"), (str, "string"), (list, "array")):
        if isinstance(value, types):
            return name
    return "object"
