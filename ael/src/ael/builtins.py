"""Builtin functions available in expressions.

Every builtin is pure and deterministic: no I/O, no clock, no randomness. All
effects go through capabilities. Each builtin has a type rule used by the checker
and a Python implementation used by the runtime.
`failed(step)` and `error(step)` are special forms handled by the checker and
runtime because they inspect a step's state rather than a value.
"""
from __future__ import annotations

import posixpath
from dataclasses import dataclass
from typing import Any, Callable

from . import types as ty
from .types import ANY, BOOL, FLOAT, INT, NULL, PATH, STRING, ListT, MapT, Type

Rule = Callable[[list[Type]], "Type | str"]


@dataclass(frozen=True)
class Builtin:
    name: str
    signature: str
    min_args: int
    max_args: int
    rule: Rule
    impl: Callable[..., Any]
    doc: str


def _is(t: Type, *wanted: Type) -> bool:
    return ty.is_error(t) or t == ANY or any(ty.assignable(t, w) for w in wanted)


def _list_elem(t: Type) -> Type | None:
    if ty.is_error(t) or t == ANY:
        return ANY
    return t.elem if isinstance(t, ListT) else None


def _need(t: Type, wanted: str, ok: bool) -> str | None:
    return None if ok else f"expected {wanted}, got {t}"


def _len(a):
    t = a[0]
    return INT if _is(t) or isinstance(t, (ListT, MapT)) or t in ty.TEXT or isinstance(t, ty.Record) else f"len() needs a List, Map or String, got {t}"


def _text_fn(result: Type, n_text: int) -> Rule:
    def rule(a: list[Type]):
        for t in a[:n_text]:
            if not _is(t, STRING):
                return f"expected String, got {t}"
        return result
    return rule


def _join(a):
    elem = _list_elem(a[0])
    if elem is None or not (_is(elem, STRING) or elem in ty.NUMERIC or elem == BOOL):
        return f"join() needs a list of strings, got {a[0]}"
    if len(a) > 1 and not _is(a[1], STRING):
        return f"the separator must be a String, got {a[1]}"
    return STRING


def _convert(result: Type) -> Rule:
    return lambda a: result


def _numeric_list(a):
    elem = _list_elem(a[0])
    if elem is None or not (elem == ANY or ty.is_error(elem) or elem in ty.NUMERIC):
        return f"expected a list of numbers, got {a[0]}"
    return elem


def _ordered_list(a):
    elem = _list_elem(a[0])
    if elem is None:
        return f"expected a List, got {a[0]}"
    return elem


def _same_list(a):
    return a[0] if _list_elem(a[0]) is not None else f"expected a List, got {a[0]}"


def _first(a):
    elem = _list_elem(a[0])
    return ty.optional(elem) if elem is not None else f"expected a List, got {a[0]}"


def _flatten(a):
    elem = _list_elem(a[0])
    inner = _list_elem(elem) if elem is not None else None
    return ListT(inner) if inner is not None else f"flatten() needs a list of lists, got {a[0]}"


def _keys(a):
    t = a[0]
    if isinstance(t, MapT):
        return ListT(t.key)
    if isinstance(t, ty.Record):
        return ListT(STRING)
    return ListT(ANY) if _is(t) else f"keys() needs a Map, got {t}"


def _values(a):
    t = a[0]
    if isinstance(t, MapT):
        return ListT(t.value)
    if isinstance(t, ty.Record):
        return ListT(ty.unify([ft for _, ft in t.fields]))
    return ListT(ANY) if _is(t) else f"values() needs a Map, got {t}"


def _default(a):
    value, fallback = a
    if not (ty.is_error(value) or value == ANY or value.optional or value == NULL):
        return f"default() is for values that may be null; {value} is never null"
    inner = value.strip()
    if not ty.assignable(fallback, inner) and inner != NULL:
        return f"the fallback ({fallback}) does not match the value ({inner})"
    return fallback if inner == NULL else inner


def _present(a):
    return BOOL


def _round(a):
    if not _is(a[0], FLOAT):
        return f"round() needs a number, got {a[0]}"
    if len(a) > 1 and not _is(a[1], INT):
        return f"digits must be an Int, got {a[1]}"
    return FLOAT if len(a) > 1 else INT


def _abs(a):
    t = a[0]
    return t if (t in ty.NUMERIC or t == ANY or ty.is_error(t)) else f"abs() needs a number, got {t}"


def _range(a):
    return ListT(INT) if _is(a[0], INT) else f"range() needs an Int, got {a[0]}"


def _path_fn(result: Type) -> Rule:
    def rule(a):
        for t in a:
            if not _is(t, PATH):
                return f"expected a Path, got {t}"
        return result
    return rule


def _ext(p: str) -> str:
    base = posixpath.basename(p)
    return base.rsplit(".", 1)[1].lower() if "." in base.lstrip(".") else ""


def _round_impl(x, digits=None):
    return round(x) if digits is None else round(x, digits)


BUILTINS: dict[str, Builtin] = {b.name: b for b in [
    Builtin("len", "len(List|Map|String) -> Int", 1, 1, _len, len, "Number of items or characters."),
    Builtin("join", "join(List<String>, sep: String = \"\") -> String", 1, 2, _join,
            lambda xs, sep="": sep.join(str(x) for x in xs), "Join items with a separator."),
    Builtin("split", "split(String, sep: String) -> List<String>", 2, 2,
            lambda a: _text_fn(ListT(STRING), 2)(a), lambda s, sep: s.split(sep), "Split text on a separator."),
    Builtin("lower", "lower(String) -> String", 1, 1, _text_fn(STRING, 1), str.lower, "Lower-case text."),
    Builtin("upper", "upper(String) -> String", 1, 1, _text_fn(STRING, 1), str.upper, "Upper-case text."),
    Builtin("trim", "trim(String) -> String", 1, 1, _text_fn(STRING, 1), str.strip, "Strip surrounding whitespace."),
    Builtin("replace", "replace(String, old: String, new: String) -> String", 3, 3, _text_fn(STRING, 3),
            lambda s, old, new: s.replace(old, new), "Replace every occurrence."),
    Builtin("starts_with", "starts_with(String, String) -> Bool", 2, 2, _text_fn(BOOL, 2),
            lambda s, p: s.startswith(p), "Prefix test."),
    Builtin("ends_with", "ends_with(String, String) -> Bool", 2, 2, _text_fn(BOOL, 2),
            lambda s, p: s.endswith(p), "Suffix test."),
    Builtin("str", "str(Any) -> String", 1, 1, _convert(STRING), lambda x: _to_str(x), "Text form of a value."),
    Builtin("int", "int(Any) -> Int", 1, 1, _convert(INT), int, "Convert to a whole number."),
    Builtin("float", "float(Any) -> Float", 1, 1, _convert(FLOAT), float, "Convert to a number."),
    Builtin("round", "round(Float, digits: Int?) -> Int|Float", 1, 2, _round, _round_impl, "Round a number."),
    Builtin("abs", "abs(Int|Float) -> Int|Float", 1, 1, _abs, abs, "Absolute value."),
    Builtin("min", "min(List<T>) -> T", 1, 1, _ordered_list, min, "Smallest item."),
    Builtin("max", "max(List<T>) -> T", 1, 1, _ordered_list, max, "Largest item."),
    Builtin("sum", "sum(List<Int|Float>) -> Int|Float", 1, 1, _numeric_list, sum, "Total of numbers."),
    Builtin("sort", "sort(List<T>) -> List<T>", 1, 1, _same_list, sorted, "Items in ascending order."),
    Builtin("unique", "unique(List<T>) -> List<T>", 1, 1, _same_list,
            lambda xs: list(dict.fromkeys(xs)), "Items without duplicates, first occurrence kept."),
    Builtin("flatten", "flatten(List<List<T>>) -> List<T>", 1, 1, _flatten,
            lambda xs: [y for x in xs for y in x], "Concatenate nested lists."),
    Builtin("first", "first(List<T>) -> T?", 1, 1, _first, lambda xs: xs[0] if xs else None, "First item or null."),
    Builtin("last", "last(List<T>) -> T?", 1, 1, _first, lambda xs: xs[-1] if xs else None, "Last item or null."),
    Builtin("keys", "keys(Map<K, V>) -> List<K>", 1, 1, _keys, lambda m: list(m.keys()), "Keys of a map."),
    Builtin("values", "values(Map<K, V>) -> List<V>", 1, 1, _values, lambda m: list(m.values()), "Values of a map."),
    Builtin("range", "range(Int) -> List<Int>", 1, 1, _range, lambda n: list(range(n)), "0 .. n-1."),
    Builtin("default", "default(T?, T) -> T", 2, 2, _default,
            lambda v, fallback: fallback if v is None else v, "The value, or the fallback when it is null."),
    Builtin("present", "present(T?) -> Bool", 1, 1, _present, lambda v: v is not None, "Whether a value is not null."),
    Builtin("basename", "basename(Path) -> String", 1, 1, _path_fn(STRING), posixpath.basename, "Last path component."),
    Builtin("dirname", "dirname(Path) -> Path", 1, 1, _path_fn(PATH), posixpath.dirname, "Parent directory."),
    Builtin("extension", "extension(Path) -> String", 1, 1, _path_fn(STRING), _ext,
            "File extension, lower-case, without the dot."),
    Builtin("join_path", "join_path(Path, Path...) -> Path", 2, 8, _path_fn(PATH), posixpath.join,
            "Join path components."),
]}

# Special forms: the argument must be the name of a step.
SPECIAL_FORMS = {
    "failed": "failed(step) -> Bool: whether a step declared `on_failure: continue` failed",
    "error": "error(step) -> Error?: the error of a step declared `on_failure: continue`, or null",
}


def _to_str(x: Any) -> str:
    if x is None:
        return "null"
    if x is True:
        return "true"
    if x is False:
        return "false"
    return str(x)
