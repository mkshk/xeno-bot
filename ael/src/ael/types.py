"""AEL's type system.

Types are small immutable values. Records are structural: a record is assignable
to another if it has every field the target requires, with assignable types.
`Any` opts out of checking and `ERROR` marks an expression that already produced
a diagnostic, so one mistake does not cascade into many.
"""
from __future__ import annotations

from dataclasses import dataclass, field

PRIMITIVES = ("String", "Int", "Float", "Bool", "Path", "Duration", "Any", "Null", "Schema")


class Type:
    __slots__ = ()

    @property
    def optional(self) -> bool:
        return False

    def strip(self) -> "Type":
        """The type without its optional marker."""
        return self


@dataclass(frozen=True)
class Prim(Type):
    name: str

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class ErrorType(Type):
    def __str__(self) -> str:
        return "<error>"


@dataclass(frozen=True)
class ListT(Type):
    elem: Type

    def __str__(self) -> str:
        return f"List<{self.elem}>"


@dataclass(frozen=True)
class MapT(Type):
    key: Type
    value: Type

    def __str__(self) -> str:
        return f"Map<{self.key}, {self.value}>"


@dataclass(frozen=True)
class Opt(Type):
    inner: Type

    @property
    def optional(self) -> bool:
        return True

    def strip(self) -> Type:
        return self.inner

    def __str__(self) -> str:
        return f"{self.inner}?"


@dataclass(frozen=True)
class Record(Type):
    """A named (schema / manifest type) or anonymous (map literal) record."""

    name: str | None
    fields: tuple[tuple[str, Type], ...] = field(default_factory=tuple)

    def field(self, name: str) -> Type | None:
        for k, t in self.fields:
            if k == name:
                return t
        return None

    @property
    def field_names(self) -> list[str]:
        return [k for k, _ in self.fields]

    def __str__(self) -> str:
        if self.name:
            return self.name
        return "{" + ", ".join(f"{k}: {t}" for k, t in self.fields) + "}"


STRING, INT, FLOAT, BOOL = Prim("String"), Prim("Int"), Prim("Float"), Prim("Bool")
PATH, DURATION, ANY, NULL, SCHEMA = Prim("Path"), Prim("Duration"), Prim("Any"), Prim("Null"), Prim("Schema")
ERROR = ErrorType()
NUMERIC = (INT, FLOAT)
TEXT = (STRING, PATH)

# The record `error(step)` returns for a step declared `on_failure: continue`.
ERROR_RECORD = Record("Error", (("type", STRING), ("message", STRING), ("step", STRING), ("attempt", INT)))


def optional(t: Type) -> Type:
    if t.optional or t in (ANY, NULL, ERROR):
        return t
    return Opt(t)


def is_error(t: Type) -> bool:
    return t is ERROR or isinstance(t, ErrorType)


def assignable(src: Type, dst: Type) -> bool:
    """Can a value of type `src` be used where `dst` is expected?"""
    if is_error(src) or is_error(dst) or src == ANY or dst == ANY:
        return True
    if isinstance(dst, Opt):
        if src == NULL:
            return True
        return assignable(src.strip(), dst.inner)
    if isinstance(src, Opt):
        return False  # may be null
    if src == dst:
        return True
    if isinstance(src, Prim) and isinstance(dst, Prim):
        return (src, dst) in {(INT, FLOAT), (STRING, PATH), (PATH, STRING)}
    if isinstance(src, ListT) and isinstance(dst, ListT):
        return assignable(src.elem, dst.elem)
    if isinstance(src, MapT) and isinstance(dst, MapT):
        return assignable(src.key, dst.key) and assignable(src.value, dst.value)
    if isinstance(src, Record) and isinstance(dst, Record):
        for name, ftype in dst.fields:
            have = src.field(name)
            if have is None:
                if not ftype.optional:
                    return False
            elif not assignable(have, ftype):
                return False
        return True
    if isinstance(src, Record) and isinstance(dst, MapT):  # {a: 1} where Map<String, Int> is expected
        return dst.key in (STRING, ANY) and all(assignable(t, dst.value) for _, t in src.fields)
    return False


def why_not(src: Type, dst: Type) -> str | None:
    """A short human explanation for a failed assignment, when there is a useful one."""
    if isinstance(src, Opt) and not isinstance(dst, Opt) and assignable(src.inner, dst):
        return "the value may be null (it comes from a branch, a failed step or an optional input)"
    if isinstance(src, Record) and isinstance(dst, Record):
        missing = [n for n, t in dst.fields if src.field(n) is None and not t.optional]
        if missing:
            return f"missing field{'s' if len(missing) > 1 else ''} {', '.join(missing)}"
    return None


def unify(types: list[Type]) -> Type:
    """The common type of list items: the widest one everything fits, else Any."""
    real = [t for t in types if not is_error(t)]
    if not real:
        return ANY
    nullable = any(t == NULL or t.optional for t in real)
    real = [t.strip() for t in real if t != NULL]
    if not real:
        return NULL
    for candidate in real:
        if all(assignable(t, candidate) for t in real):
            return optional(candidate) if nullable else candidate
    return ANY


def effect_rank(effect: str) -> int:
    return EFFECTS.index(effect)


EFFECTS = ("read", "write", "external", "irreversible")


GENERIC_ARITY = {"List": 1, "Map": 2}


def resolve(texpr, records: dict[str, Record], problems: list[tuple[str, object]] | None = None) -> Type:
    """Turn an `ast.TypeExpr` into a Type. Unknown names are appended to `problems`
    as (message, span) and resolve to ERROR."""
    problems = problems if problems is not None else []
    name, args = texpr.name, texpr.args
    if name in GENERIC_ARITY:
        want = GENERIC_ARITY[name]
        if len(args) != want:
            problems.append((f"{name} takes {want} type argument{'s' if want > 1 else ''}, got {len(args)}", texpr.span))
            t: Type = ERROR
        elif name == "List":
            t = ListT(resolve(args[0], records, problems))
        else:
            t = MapT(resolve(args[0], records, problems), resolve(args[1], records, problems))
    elif args:
        problems.append((f"{name} does not take type arguments", texpr.span))
        t = ERROR
    elif name in PRIMITIVES:
        t = Prim(name)
    elif name in records:
        t = records[name]
    else:
        problems.append((f"unknown type '{name}'", texpr.span))
        t = ERROR
    return optional(t) if texpr.optional else t
