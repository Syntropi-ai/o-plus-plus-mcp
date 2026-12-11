"""Check tool arguments against the tool's input schema before a call.

Covers the JSON Schema keywords the O++ catalog uses. It errs toward
accepting: `format` is not checked and a pattern Python cannot compile is
skipped, because the server's own validation stays the authority.
"""
from __future__ import annotations

import math
import re
from functools import lru_cache
from typing import Any


class InputValidationError(ValueError):
    """Arguments do not match the tool's input schema; nothing was sent."""

    def __init__(self, tool: str, path: str, message: str) -> None:
        super().__init__(f"{tool}: {path}: {message}")
        self.tool = tool
        self.path = path
        self.message = message


def validate_input(tool: str, schema: dict[str, Any], arguments: dict[str, Any]) -> None:
    error = _check(schema, arguments, "arguments")
    if error:
        raise InputValidationError(tool, *error)


@lru_cache(maxsize=512)
def _regex(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern)
    except re.error:
        return None


def _is_type(value: Any, kind: str) -> bool:
    if kind == "null":
        return value is None
    if kind == "boolean":
        return isinstance(value, bool)
    if kind == "integer":
        return (isinstance(value, int) and not isinstance(value, bool)) or (
            isinstance(value, float) and value.is_integer())
    if kind == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    if kind == "string":
        return isinstance(value, str)
    if kind == "array":
        return isinstance(value, (list, tuple))
    if kind == "object":
        return isinstance(value, dict)
    return True


def _check(schema: Any, value: Any, path: str) -> tuple[str, str] | None:
    if not isinstance(schema, dict):
        return None
    kinds = schema.get("type")
    if kinds is not None:
        kinds = kinds if isinstance(kinds, list) else [kinds]
        if not any(_is_type(value, kind) for kind in kinds):
            return path, f"expected {' or '.join(kinds)}"
    if "const" in schema and value != schema["const"]:
        return path, f"must be {schema['const']!r}"
    if "enum" in schema and value not in schema["enum"]:
        return path, "must be one of " + ", ".join(repr(v) for v in schema["enum"])
    for part in schema.get("allOf", []):
        if error := _check(part, value, path):
            return error
    if "anyOf" in schema and all(_check(part, value, path) for part in schema["anyOf"]):
        return path, "matches none of the allowed shapes"
    if "oneOf" in schema:
        matches = sum(1 for part in schema["oneOf"] if not _check(part, value, path))
        if matches != 1:
            return path, "must match exactly one allowed shape" if matches else "matches none of the allowed shapes"
    if isinstance(value, str):
        return _check_string(schema, value, path)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _check_number(schema, value, path)
    if isinstance(value, (list, tuple)):
        return _check_array(schema, value, path)
    if isinstance(value, dict):
        return _check_object(schema, value, path)
    return None


def _check_string(schema: dict[str, Any], value: str, path: str) -> tuple[str, str] | None:
    if "minLength" in schema and len(value) < schema["minLength"]:
        return path, f"must be at least {schema['minLength']} characters"
    if "maxLength" in schema and len(value) > schema["maxLength"]:
        return path, f"must be at most {schema['maxLength']} characters"
    if "pattern" in schema:
        regex = _regex(schema["pattern"])
        if regex is not None and not regex.search(value):
            return path, f"must match {schema['pattern']}"
    return None


def _check_number(schema: dict[str, Any], value: float, path: str) -> tuple[str, str] | None:
    if "minimum" in schema and value < schema["minimum"]:
        return path, f"must be >= {schema['minimum']}"
    if "maximum" in schema and value > schema["maximum"]:
        return path, f"must be <= {schema['maximum']}"
    if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
        return path, f"must be > {schema['exclusiveMinimum']}"
    if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
        return path, f"must be < {schema['exclusiveMaximum']}"
    return None


def _check_array(schema: dict[str, Any], value: list[Any] | tuple[Any, ...], path: str) -> tuple[str, str] | None:
    if "minItems" in schema and len(value) < schema["minItems"]:
        return path, f"must have at least {schema['minItems']} items"
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        return path, f"must have at most {schema['maxItems']} items"
    for index, item in enumerate(value):
        if error := _check(schema.get("items"), item, f"{path}[{index}]"):
            return error
    return None


def _check_object(schema: dict[str, Any], value: dict[str, Any], path: str) -> tuple[str, str] | None:
    properties = schema.get("properties") or {}
    for name in schema.get("required", []):
        if name not in value:
            return f"{path}.{name}", "is required"
    extra = schema.get("additionalProperties", True)
    for name, item in value.items():
        if not isinstance(name, str):
            return path, "keys must be strings"
        child = f"{path}.{name}"
        if name in properties:
            if error := _check(properties[name], item, child):
                return error
        elif extra is False:
            return child, "is not an accepted argument"
        elif isinstance(extra, dict) and (error := _check(extra, item, child)):
            return error
        if "propertyNames" in schema and (error := _check(schema["propertyNames"], name, child)):
            return error
    return None
