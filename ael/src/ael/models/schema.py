"""IR types -> JSON Schema (for constrained decoding), and fitting model output back to the type."""
from __future__ import annotations

from typing import Any

from ..runtime.values import conforms

SCALARS = {"String": {"type": "string"}, "Path": {"type": "string"}, "Int": {"type": "integer"},
           "Float": {"type": "number"}, "Bool": {"type": "boolean"}, "Duration": {"type": "integer"},
           "Null": {"type": "null"}, "Schema": {"type": "object"}, "Any": {}}
MAX_DEPTH = 8


def json_schema(t: Any, types: dict, depth: int = 0) -> dict:
    if depth > MAX_DEPTH:
        return {}
    if isinstance(t, str):
        return dict(SCALARS.get(t, {}))
    if "optional" in t:
        return {"anyOf": [json_schema(t["optional"], types, depth + 1), {"type": "null"}]}
    if "list" in t:
        return {"type": "array", "items": json_schema(t["list"], types, depth + 1)}
    if "map" in t:
        return {"type": "object", "additionalProperties": json_schema(t["map"][1], types, depth + 1)}
    entry = types.get(t["record"], {}) if "record" in t else {"fields": t["fields"]}
    return record_schema(entry, types, depth)


def record_schema(entry: dict, types: dict, depth: int = 0) -> dict:
    """A record as a JSON Schema object. Fields with a default, or optional ones, are not required."""
    fields = entry.get("fields", {})
    defaults = entry.get("defaults", {})
    descriptions = entry.get("descriptions", {})
    props = {}
    for name, ftype in fields.items():
        prop = json_schema(ftype, types, depth + 1)
        if descriptions.get(name):
            prop["description"] = descriptions[name]
        props[name] = prop
    required = [n for n, ft in fields.items()
                if n not in defaults and not (isinstance(ft, dict) and "optional" in ft)]
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def fit(value: Any, t: Any, types: dict, depth: int = 0) -> Any:
    """Bring decoded JSON closer to an IR type: fill record defaults, drop unknown fields, 3.0 -> 3 for Int.

    Never invents a required value; whatever still does not conform is reported by `conforms`."""
    if depth > MAX_DEPTH or value is None:
        return value
    if isinstance(t, str):
        if t in ("Int", "Duration") and isinstance(value, float) and value.is_integer():
            return int(value)
        return value
    if "optional" in t:
        return fit(value, t["optional"], types, depth + 1)
    if "list" in t:
        return [fit(v, t["list"], types, depth + 1) for v in value] if isinstance(value, list) else value
    if "map" in t:
        return {k: fit(v, t["map"][1], types, depth + 1) for k, v in value.items()} if isinstance(value, dict) \
            else value
    entry = types.get(t["record"], {}) if "record" in t else {"fields": t["fields"]}
    if not isinstance(value, dict):
        return value
    out = {}
    for name, ftype in entry.get("fields", {}).items():
        if name in value and value[name] is not None:
            out[name] = fit(value[name], ftype, types, depth + 1)
        elif name in entry.get("defaults", {}):
            out[name] = entry["defaults"][name]
        elif name in value or (isinstance(ftype, dict) and "optional" in ftype):
            out[name] = None
    return out


def check(value: Any, t: Any, types: dict) -> str | None:
    return conforms(value, t, types, "result")
