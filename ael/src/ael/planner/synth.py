"""Dry runs: every capability returns a value synthesized from its contract's output type.

Used by `ael run --dry-run` and by the planner's eval set to show that a workflow
executes end to end (data flows, loops, branches, verifications) without
touching anything: no file is read, no model is called.
"""
from __future__ import annotations

from typing import Any

from ..runtime import Bindings

SAMPLES = {"String": "sample", "Path": "sample.txt", "Int": 0, "Float": 1.0, "Bool": True, "Duration": 1000,
           "Null": None, "Any": {}, "Schema": {}}  # Any: a map, so field access on it yields null


def sample(t: Any, types: dict, depth: int = 0) -> Any:
    """A small value of IR type `t`: one item per list, every field filled."""
    if depth > 8:
        return None
    if isinstance(t, str):
        return SAMPLES.get(t, "sample")
    if "optional" in t:
        return sample(t["optional"], types, depth + 1)
    if "list" in t:
        return [sample(t["list"], types, depth + 1)]
    if "map" in t:
        return {"key": sample(t["map"][1], types, depth + 1)}
    entry = types.get(t["record"], {}) if "record" in t else {"fields": t["fields"]}
    return {k: sample(ft, types, depth + 1) for k, ft in entry.get("fields", {}).items()}


def synth_bindings(doc: dict) -> Bindings:
    """Bindings for every capability in an IR document, returning sampled values of each step's result type."""
    types = doc.get("types", {})
    bindings = Bindings()
    for ref, contract in doc.get("capabilities", {}).items():
        out = contract.get("output")
        from_arg = out.get("from_arg") if isinstance(out, dict) else None

        def impl(args, ctx, _out=out, _from=from_arg):
            if _from:
                schema = args.get(_from) or {}
                entry = {"fields": schema.get("fields", {})}
                return sample({"fields": entry["fields"]}, {**types, **schema.get("types", {})})
            value = sample(_result_type(doc, ctx.node, ctx.capability, _out), types)
            lists = [v for v in args.values() if isinstance(v, list)]
            if isinstance(value, list) and value and lists:  # e.g. one hash per value hashed
                value = value[:1] * len(lists[0])
            return value

        bindings.bind(contract["name"], impl, version=contract["version"], source="synthesized")
    return bindings


def _result_type(doc: dict, path: str, ref: str, declared: Any) -> Any:
    """The IR result type of the step at `path` when it calls `ref`; otherwise (a `check` clause) the contract's
    declared output, when it is a primitive."""
    from ..ir import iter_nodes

    leaf = path.rsplit("/", 1)[-1].split("[")[0]
    for wf in doc["workflows"].values():
        for node in iter_nodes(wf["graph"]):
            if node["id"] == leaf and node["kind"] == "step" and node["call"].get("ref") == ref:
                return node.get("result_type") or "Any"
    return declared if isinstance(declared, str) and declared in SAMPLES else "Any"


def sample_inputs(wf: dict, types: dict) -> dict:
    """Values for the required inputs of a workflow that have no default."""
    return {name: sample(spec["type"], types) for name, spec in wf["inputs"].items()
            if spec["required"] and spec["default"] is None}
