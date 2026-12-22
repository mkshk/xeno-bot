"""Typed AST for AEL. Produced by the parser, consumed by the checker and lowering."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Union

from .diagnostics import NO_SPAN, Span

# ---------------------------------------------------------------- types


@dataclass
class TypeExpr:
    name: str
    args: list["TypeExpr"] = field(default_factory=list)
    optional: bool = False
    span: Span = NO_SPAN

    def __str__(self) -> str:
        inner = f"{self.name}<{', '.join(str(a) for a in self.args)}>" if self.args else self.name
        return inner + ("?" if self.optional else "")


# ---------------------------------------------------------------- expressions


@dataclass
class Literal:
    value: object  # str | int | float | bool | None
    span: Span = NO_SPAN


@dataclass
class DurationLit:
    ms: int
    text: str
    span: Span = NO_SPAN


@dataclass
class Name:
    id: str
    span: Span = NO_SPAN


@dataclass
class Attr:
    obj: "Expr"
    name: str
    span: Span = NO_SPAN


@dataclass
class Index:
    obj: "Expr"
    index: "Expr"
    span: Span = NO_SPAN


@dataclass
class Call:
    func: str
    args: list["Expr"]
    span: Span = NO_SPAN


@dataclass
class Unary:
    op: str  # "-" | "not"
    operand: "Expr"
    span: Span = NO_SPAN


@dataclass
class Binary:
    op: str
    left: "Expr"
    right: "Expr"
    span: Span = NO_SPAN


@dataclass
class ListExpr:
    items: list["Expr"]
    span: Span = NO_SPAN


@dataclass
class MapExpr:
    items: list[tuple[str, "Expr"]]
    span: Span = NO_SPAN


@dataclass
class Interp:
    """A string with `${expr}` parts: parts are str or Expr."""

    parts: list[Union[str, "Expr"]]
    span: Span = NO_SPAN


@dataclass
class CapRef:
    """A dotted capability (or agent / workflow) reference with an optional version pin."""

    path: list[str]
    version: str | None = None
    span: Span = NO_SPAN

    @property
    def name(self) -> str:
        return ".".join(self.path)

    def __str__(self) -> str:
        return self.name + (f"@{self.version}" if self.version else "")


Expr = Union[Literal, DurationLit, Name, Attr, Index, Call, Unary, Binary, ListExpr, MapExpr, Interp, CapRef]

# ---------------------------------------------------------------- declarations


@dataclass
class Property:
    """`key: value` inside a block."""

    key: str
    value: Expr
    span: Span = NO_SPAN


@dataclass
class FieldDecl:
    name: str
    type: TypeExpr
    default: Expr | None = None
    description: str | None = None
    span: Span = NO_SPAN


@dataclass
class SchemaDecl:
    name: str
    fields: list[FieldDecl]
    span: Span = NO_SPAN


@dataclass
class InputDecl:
    name: str
    type: TypeExpr
    default: Expr | None = None
    span: Span = NO_SPAN


@dataclass
class OutputDecl:
    name: str
    type: TypeExpr | None
    value: Expr
    span: Span = NO_SPAN


@dataclass
class RetryDecl:
    attempts: int = 1
    backoff: str = "fixed"  # fixed | exponential
    delay_ms: int = 1000
    max_delay_ms: int = 60_000
    on: list[str] = field(default_factory=lambda: ["error", "timeout", "verification"])
    span: Span = NO_SPAN


@dataclass
class ExpectClause:
    expr: Expr
    message: Expr | None = None  # Literal or Interp string
    span: Span = NO_SPAN


@dataclass
class CheckClause:
    """Invoke a (read-only) capability and require its result to satisfy `expect`."""

    capability: CapRef
    args: list[Property]
    expect: Expr | None = None
    span: Span = NO_SPAN


VerifyClause = Union[ExpectClause, CheckClause]


@dataclass
class PermissionDecl:
    preset: str | None = None
    entries: list[Property] = field(default_factory=list)
    span: Span = NO_SPAN


# ---------------------------------------------------------------- statements


@dataclass
class StepStmt:
    name: str
    capability: CapRef | None
    args: list[Property] = field(default_factory=list)
    retry: RetryDecl | None = None
    timeout_ms: int | None = None
    verify: list[VerifyClause] = field(default_factory=list)
    after: list[Name] = field(default_factory=list)
    on_failure: str = "fail"  # fail | continue
    description: str | None = None
    span: Span = NO_SPAN


@dataclass
class LetStmt:
    name: str
    type: TypeExpr | None
    value: Expr
    span: Span = NO_SPAN


@dataclass
class IfStmt:
    condition: Expr
    then: list["Stmt"]
    otherwise: list["Stmt"] = field(default_factory=list)
    span: Span = NO_SPAN


@dataclass
class ForEachStmt:
    var: str
    iterable: Expr
    body: list["Stmt"]
    limit: int | None = None
    parallel: int = 1
    span: Span = NO_SPAN


@dataclass
class ParallelStmt:
    body: list["Stmt"]
    span: Span = NO_SPAN


@dataclass
class VerifyStmt:
    """Standalone verification node: `verify name { ... }`."""

    name: str
    clauses: list[VerifyClause]
    span: Span = NO_SPAN


Stmt = Union[StepStmt, LetStmt, IfStmt, ForEachStmt, ParallelStmt, VerifyStmt]


@dataclass
class AgentDecl:
    name: str
    model: str | None = None
    objective: Expr | None = None
    context: Expr | None = None
    instructions: Expr | None = None
    tools: list[CapRef] = field(default_factory=list)
    permissions: PermissionDecl | None = None
    workflow: str | None = None  # deterministic agent: delegate to this workflow
    inputs: list[InputDecl] = field(default_factory=list)
    output: TypeExpr | None = None
    max_iterations: int = 3
    timeout_ms: int | None = None
    budget: dict[str, int] = field(default_factory=dict)
    memory: str = "none"  # none | read | read_write
    span: Span = NO_SPAN


@dataclass
class WorkflowDecl:
    name: str
    description: str | None = None
    inputs: list[InputDecl] = field(default_factory=list)
    outputs: list[OutputDecl] = field(default_factory=list)
    config: list[Property] = field(default_factory=list)
    permissions: PermissionDecl | None = None
    body: list[Stmt] = field(default_factory=list)
    agents: list[AgentDecl] = field(default_factory=list)
    span: Span = NO_SPAN


@dataclass
class Module:
    workflows: list[WorkflowDecl] = field(default_factory=list)
    schemas: list[SchemaDecl] = field(default_factory=list)
    agents: list[AgentDecl] = field(default_factory=list)
    span: Span = NO_SPAN


def walk_stmts(stmts: list[Stmt]):
    """Yield every statement, depth first (regions included)."""
    for s in stmts:
        yield s
        if isinstance(s, IfStmt):
            yield from walk_stmts(s.then)
            yield from walk_stmts(s.otherwise)
        elif isinstance(s, (ForEachStmt, ParallelStmt)):
            yield from walk_stmts(s.body)
