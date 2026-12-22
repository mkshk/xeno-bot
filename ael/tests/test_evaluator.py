import pytest

from ael.runtime.errors import EvaluationError
from ael.runtime.evaluator import Evaluator
from ael.runtime.values import coerce_text, conforms

E = Evaluator({"File": {"fields": {"path": "Path", "size": "Int"}}})


def ev(expr, **scope):
    return E.eval(expr, scope)


def lit(v):
    return {"lit": v}


def test_projection_and_null_safety():
    files = [{"path": "/a"}, {"path": "/b"}]
    assert ev({"get": {"ref": "f"}, "field": "path", "project": True}, f=files) == ["/a", "/b"]
    assert ev({"get": {"ref": "x"}, "field": "path"}, x=None) is None
    assert ev({"index": {"ref": "x"}, "at": lit(0)}, x=None) is None


def test_operators():
    assert ev({"op": "==", "args": [lit(True), lit(1)]}) is False
    assert ev({"op": "==", "args": [lit(1), lit(1.0)]}) is True
    assert ev({"op": "/", "args": [lit(3), lit(2)]}) == 1.5
    assert ev({"op": "+", "args": [lit("a"), lit("b")]}) == "ab"
    assert ev({"op": "in", "args": [lit("b"), lit(["a", "b"])]}) is True
    assert ev({"op": "or", "args": [lit(True), {"ref": "missing"}]}) is True  # short-circuit
    with pytest.raises(EvaluationError):
        ev({"op": "/", "args": [lit(1), lit(0)]})
    with pytest.raises(EvaluationError):
        ev({"index": lit([1]), "at": lit(3)})


def test_concat_and_calls():
    assert ev({"concat": [lit("n="), lit(3), lit(" "), lit(None), lit(" "), lit(True)]}) == "n=3 null true"
    assert ev({"call": "join", "args": [lit(["a", "b"]), lit("-")]}) == "a-b"
    with pytest.raises(EvaluationError):
        ev({"call": "int", "args": [lit("x")]})


def test_outcomes():
    scope = {"!s": {"error": {"type": "Boom", "message": "m", "step": "s", "attempt": 1}}}
    assert ev({"failed": "s"}, **scope) is True
    assert ev({"error": "s"}, **scope)["type"] == "Boom"
    assert ev({"failed": "s"}, **{"!s": [{"error": None}, {"error": {"type": "X"}}]}) is True


def test_schema_values():
    assert ev({"schema": "File"}) == {"name": "File", "fields": {"path": "Path", "size": "Int"}, "types": {}}


def test_schema_values_carry_defaults_descriptions_and_referenced_records():
    types = {"Order": {"fields": {"id": "Int", "lines": {"list": {"record": "Line"}}, "cur": "String"},
                       "defaults": {"cur": {"lit": "EUR"}}, "descriptions": {"id": "order number"}},
             "Line": {"fields": {"sku": "String", "item": {"optional": {"record": "Item"}}}},
             "Item": {"fields": {"name": "String"}}}
    value = Evaluator(types).eval({"schema": "Order"}, {})
    assert value["defaults"] == {"cur": "EUR"} and value["descriptions"] == {"id": "order number"}
    assert sorted(value["types"]) == ["Item", "Line"]


def test_conforms():
    types = {"File": {"fields": {"path": "Path", "size": "Int", "note": {"optional": "String"}}}}
    assert conforms({"path": "/a", "size": 1}, {"record": "File"}, types) is None
    assert "missing field 'size'" in conforms({"path": "/a"}, {"record": "File"}, types)
    assert "should be Int" in conforms({"path": "/a", "size": True}, {"record": "File"}, types)
    assert conforms([1, 2.5], {"list": "Float"}, {}) is None
    assert conforms(None, {"optional": "Int"}, {}) is None
    assert conforms(None, "Int", {}) is not None


def test_coerce_text():
    assert coerce_text("5", "Int") == 5 and coerce_text("2.5", "Float") == 2.5
    assert coerce_text("yes", "Bool") is True and coerce_text("/x", "Path") == "/x"
    assert coerce_text("[1, 2]", {"list": "Int"}) == [1, 2]
    assert coerce_text("null", {"optional": "Int"}) is None
    with pytest.raises(ValueError):
        coerce_text("maybe", "Bool")
