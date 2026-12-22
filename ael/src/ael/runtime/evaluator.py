"""Evaluate IR expressions. Pure: expressions cannot perform effects."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..builtins import BUILTINS, _to_str
from .errors import EvaluationError

OUTCOME = "!"  # scope key prefix for step outcomes, used by failed() and error()


def _num(v: Any, op: str) -> Any:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise EvaluationError(f"'{op}' needs numbers, got {_to_str(v)}")
    return v


class Evaluator:
    def __init__(self, types: dict | None = None):
        self.types = types or {}

    def eval(self, e: dict, scope: Mapping[str, Any]) -> Any:
        if "lit" in e:
            return e["lit"]
        if "ref" in e:
            try:
                return scope[e["ref"]]
            except KeyError:
                raise EvaluationError(f"'{e['ref']}' has no value here") from None
        if "get" in e:
            base = self.eval(e["get"], scope)
            name = e["field"]
            if base is None:
                return None
            if e.get("project"):
                return [item.get(name) if isinstance(item, dict) else None for item in base]
            if isinstance(base, dict):
                return base.get(name)
            raise EvaluationError(f"cannot read field '{name}' of {_to_str(base)}")
        if "index" in e:
            return self.index(self.eval(e["index"], scope), self.eval(e["at"], scope))
        if "call" in e:
            args = [self.eval(a, scope) for a in e["args"]]
            builtin = BUILTINS.get(e["call"])
            if builtin is None:
                raise EvaluationError(f"unknown function {e['call']}")
            try:
                return builtin.impl(*args)
            except EvaluationError:
                raise
            except Exception as exc:  # builtins are pure; their failures are evaluation errors
                raise EvaluationError(f"{e['call']}() failed: {exc}") from None
        if "failed" in e or "error" in e:
            name = e.get("failed") or e.get("error")
            outcome = scope.get(OUTCOME + name)
            errors = _errors(outcome)
            if "failed" in e:
                return bool(errors)
            return errors[0] if errors else None
        if "op" in e:
            return self.op(e["op"], e["args"], scope)
        if "list" in e:
            return [self.eval(i, scope) for i in e["list"]]
        if "map" in e:
            return {k: self.eval(v, scope) for k, v in e["map"].items()}
        if "concat" in e:
            return "".join(_to_str(self.eval(p, scope)) for p in e["concat"])
        if "schema" in e:
            return self.schema_value(e["schema"])
        raise EvaluationError(f"unknown expression {sorted(e)}")

    def schema_value(self, name: str) -> dict:
        """A schema passed as an argument: its fields, defaults, descriptions and the records it refers to."""
        def entry(n: str) -> dict:
            raw = self.types.get(n, {})
            out = {"fields": raw.get("fields", {})}
            if raw.get("defaults"):
                out["defaults"] = {k: self.eval(v, {}) for k, v in raw["defaults"].items()}
            if raw.get("descriptions"):
                out["descriptions"] = raw["descriptions"]
            return out

        refs: dict[str, dict] = {}
        pending = [name]
        while pending:
            current = pending.pop()
            for t in entry(current)["fields"].values():
                for ref in _records_in(t):
                    if ref not in refs and ref != name:
                        refs[ref] = entry(ref)
                        pending.append(ref)
        return {"name": name, **entry(name), "types": dict(sorted(refs.items()))}

    @staticmethod
    def index(base: Any, at: Any) -> Any:
        if base is None:
            return None
        if isinstance(base, (list, str)):
            if isinstance(at, bool) or not isinstance(at, int):
                raise EvaluationError(f"index must be a whole number, got {_to_str(at)}")
            if not -len(base) <= at < len(base):
                raise EvaluationError(f"index {at} is out of range (length {len(base)})")
            return base[at]
        if isinstance(base, dict):
            return base.get(at)
        raise EvaluationError(f"cannot index {_to_str(base)}")

    def op(self, op: str, args: list, scope: Mapping[str, Any]) -> Any:
        if op == "and":
            return bool(self.eval(args[0], scope)) and bool(self.eval(args[1], scope))
        if op == "or":
            return bool(self.eval(args[0], scope)) or bool(self.eval(args[1], scope))
        if op == "not":
            return not self.eval(args[0], scope)
        if op == "neg":
            return -_num(self.eval(args[0], scope), "-")
        a, b = self.eval(args[0], scope), self.eval(args[1], scope)
        if op == "==":
            return _eq(a, b)
        if op == "!=":
            return not _eq(a, b)
        if op == "in":
            if b is None:
                return False
            return a in b
        if op in ("<", ">", "<=", ">="):
            try:
                return {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]
            except TypeError:
                raise EvaluationError(f"cannot compare {_to_str(a)} {op} {_to_str(b)}") from None
        if op == "+":
            if isinstance(a, str) and isinstance(b, str):
                return a + b
            if isinstance(a, list) and isinstance(b, list):
                return a + b
            return _num(a, op) + _num(b, op)
        if op == "-":
            return _num(a, op) - _num(b, op)
        if op == "*":
            return _num(a, op) * _num(b, op)
        if op in ("/", "%"):
            if _num(b, op) == 0:
                raise EvaluationError(f"division by zero in '{op}'")
            return _num(a, op) / b if op == "/" else _num(a, op) % b
        raise EvaluationError(f"unknown operator {op}")


def _eq(a: Any, b: Any) -> bool:
    """Equality where booleans only equal booleans (Python treats True == 1)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_eq(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_eq(a[k], b[k]) for k in a)
    return a == b


def _errors(outcome: Any) -> list[dict]:
    """Errors from an outcome record, or from the list of outcomes a loop collected."""
    if outcome is None:
        return []
    if isinstance(outcome, list):
        out: list[dict] = []
        for o in outcome:
            out.extend(_errors(o))
        return out
    return [outcome["error"]] if outcome.get("error") else []


def _records_in(t: Any) -> list[str]:
    """Names of the records an IR type refers to."""
    if isinstance(t, str):
        return []
    if "record" in t:
        return [t["record"]]
    if "optional" in t:
        return _records_in(t["optional"])
    if "list" in t:
        return _records_in(t["list"])
    if "map" in t:
        return _records_in(t["map"][1])
    return [r for ft in t.get("fields", {}).values() for r in _records_in(ft)]
