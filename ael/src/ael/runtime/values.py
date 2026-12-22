"""Run-time values: conformance to IR types, and coercion of command-line inputs.

Values are plain JSON-like Python data: str, int, float, bool, None, list and
dict (records and maps are dicts).
"""
from __future__ import annotations

import json
from typing import Any


def conforms(value: Any, t: Any, types: dict, path: str = "value") -> str | None:
    """None if `value` has IR type `t`, else a description of the first mismatch."""
    if isinstance(t, str):
        ok = {
            "Any": lambda v: True,
            "String": lambda v: isinstance(v, str),
            "Path": lambda v: isinstance(v, str),
            "Int": lambda v: isinstance(v, int) and not isinstance(v, bool),
            "Float": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
            "Bool": lambda v: isinstance(v, bool),
            "Duration": lambda v: isinstance(v, int) and not isinstance(v, bool),
            "Null": lambda v: v is None,
            "Schema": lambda v: isinstance(v, dict),
        }.get(t)
        if ok is None:
            return f"{path}: unknown type {t}"
        return None if ok(value) else f"{path} should be {t}, got {_describe(value)}"
    if "optional" in t:
        return None if value is None else conforms(value, t["optional"], types, path)
    if value is None:
        return f"{path} should not be null"
    if "list" in t:
        if not isinstance(value, list):
            return f"{path} should be a list, got {_describe(value)}"
        for i, item in enumerate(value):
            problem = conforms(item, t["list"], types, f"{path}[{i}]")
            if problem:
                return problem
        return None
    if "map" in t:
        if not isinstance(value, dict):
            return f"{path} should be a map, got {_describe(value)}"
        for k, v in value.items():
            problem = conforms(v, t["map"][1], types, f"{path}[{k!r}]")
            if problem:
                return problem
        return None
    fields = types[t["record"]]["fields"] if "record" in t else t["fields"]
    if not isinstance(value, dict):
        return f"{path} should be a record, got {_describe(value)}"
    for name, ftype in fields.items():
        if name not in value:
            if isinstance(ftype, dict) and "optional" in ftype:
                continue
            return f"{path} is missing field '{name}'"
        problem = conforms(value[name], ftype, types, f"{path}.{name}")
        if problem:
            return problem
    return None


def _describe(value: Any) -> str:
    if value is None:
        return "null"
    name = {str: "String", bool: "Bool", int: "Int", float: "Float", list: "List", dict: "Map"}.get(type(value))
    text = json.dumps(value, default=str)
    return f"{name or type(value).__name__} {text if len(text) <= 40 else text[:37] + '...'}"


def coerce_text(text: str, t: Any) -> Any:
    """Convert a command-line string to the declared input type (raises ValueError)."""
    inner = t["optional"] if isinstance(t, dict) and "optional" in t else t
    if isinstance(t, dict) and "optional" in t and text == "null":
        return None
    if inner in ("String", "Path", "Any") and not (inner == "Any" and text[:1] in "[{"):
        return text
    if inner == "Int" or inner == "Duration":
        return int(text)
    if inner == "Float":
        return float(text)
    if inner == "Bool":
        if text.lower() in ("true", "yes", "1"):
            return True
        if text.lower() in ("false", "no", "0"):
            return False
        raise ValueError(f"expected true or false, got {text!r}")
    return json.loads(text)  # lists, maps, records
