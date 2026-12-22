"""Semantic analysis: names, types, capabilities and static permission checks.

The checker walks a parsed Module with a capability Registry and reports
every problem as a Diagnostic (E02xx names and types, E03xx capabilities and
permissions, W02xx warnings). It never executes anything. Its result carries
the resolved facts later stages need: each step's capability contract, result
type, effect and the region it sits in.

Scoping rules:
- names are bound top to bottom; using a name before its definition is an error;
- step names are unique in a workflow, including inside regions;
- a step inside `if`/`else` is `T?` outside it, a step inside `for each` is
  `List<T>` outside it, a step declared `on_failure: continue` is `T?`;
- statements in one `parallel` block cannot refer to each other.
"""
from __future__ import annotations

import difflib
import itertools
from dataclasses import dataclass, field

from . import ast as A
from . import types as ty
from .builtins import BUILTINS, SPECIAL_FORMS
from .capabilities import CapabilitySpec, Param, Registry
from .diagnostics import Diagnostics, Span
from .parser import parse
from .types import ANY, BOOL, DURATION, ERROR, FLOAT, INT, NULL, STRING, ListT, MapT, Record, Type

RESERVED_NAMES = {"input", "config", "result"}
PRESETS = {
    "read_only": "only capabilities with effect 'read'; resources are limited by the runtime policy",
    "none": "no capability that needs a permission scope",
}
BUDGET_KEYS = {"tokens", "tool_calls", "model_calls"}
MEMORY_MODES = ("none", "read", "read_write")
MAX_RETRY_ATTEMPTS = 10
MAX_AGENT_ITERATIONS = 50


# ---------------------------------------------------------------- results


@dataclass
class Symbol:
    name: str
    type: Type
    kind: str  # input | config | step | let | verify | loopvar | result
    span: Span
    branches: tuple[tuple[int, int], ...] = ()
    step: A.StepStmt | None = None


@dataclass
class Requirement:
    """A permission a node needs: `scope` (None when only the effect matters) and its effect."""

    scope: str | None
    effect: str
    target: str | None = None


@dataclass
class StepInfo:
    workflow: str
    name: str
    target: str  # capability | workflow | agent
    ref: str  # "filesystem.scan@1.0.0", "workflow.name", "agent.name"
    spec: CapabilitySpec | None
    result_type: Type  # inside its own region, when it succeeded
    effect: str
    idempotent: bool
    requirements: list[Requirement]
    region: tuple[str, ...]
    schema_args: dict[str, str] = field(default_factory=dict)


@dataclass
class WorkflowInfo:
    name: str
    inputs: dict[str, Param]
    input_type: Record
    output_type: Record
    effect: str = "read"
    requirements: list[Requirement] = field(default_factory=list)


@dataclass
class AgentInfo:
    name: str
    decl: A.AgentDecl
    inputs: dict[str, Param]
    output: Type
    tools: list[CapabilitySpec] = field(default_factory=list)


@dataclass
class CheckResult:
    module: A.Module
    diagnostics: Diagnostics
    registry: Registry
    schemas: dict[str, Record] = field(default_factory=dict)
    workflows: dict[str, WorkflowInfo] = field(default_factory=dict)
    agents: dict[str, AgentInfo] = field(default_factory=dict)
    steps: dict[tuple[str, str], StepInfo] = field(default_factory=dict)
    expr_types: dict[int, Type] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.diagnostics.ok

    def type_of(self, expr: A.Expr) -> Type | None:
        return self.expr_types.get(id(expr))


# ---------------------------------------------------------------- helpers


class Scope:
    def __init__(self, parent: "Scope | None" = None):
        self.parent = parent
        self.symbols: dict[str, Symbol] = {}

    def lookup(self, name: str) -> Symbol | None:
        scope: Scope | None = self
        while scope is not None:
            if name in scope.symbols:
                return scope.symbols[name]
            scope = scope.parent
        return None

    def visible(self) -> list[str]:
        names: list[str] = []
        scope: Scope | None = self
        while scope is not None:
            names.extend(scope.symbols)
            scope = scope.parent
        return names


def did_you_mean(name: str, candidates) -> str | None:
    close = difflib.get_close_matches(name, list(candidates), n=1, cutoff=0.6)
    return f"did you mean '{close[0]}'?" if close else None


def _string_literal(e) -> str | None:
    if isinstance(e, A.Literal) and isinstance(e.value, str):
        return e.value
    if isinstance(e, A.Interp) and all(isinstance(p, str) for p in e.parts):
        return "".join(e.parts)
    return None


def _field_hint(name: str, rec: Record) -> str:
    hint = did_you_mean(name, rec.field_names) or f"fields: {', '.join(rec.field_names)}"
    if name in ("content", "text") and "path" in rec.field_names:
        hint += "; to get a file's text, call document.extract_text or filesystem.read with `path: x.path`"
    return hint


def _merge_effect(a: str, b: str) -> str:
    return a if ty.effect_rank(a) >= ty.effect_rank(b) else b


def _literal_type(value: object) -> Type:
    if value is None:
        return NULL
    if isinstance(value, bool):
        return BOOL
    if isinstance(value, int):
        return INT
    if isinstance(value, float):
        return FLOAT
    return STRING


# ---------------------------------------------------------------- checker


class Checker:
    def __init__(self, module: A.Module, registry: Registry, diags: Diagnostics | None = None):
        self.module = module
        self.registry = registry
        self.diags = diags if diags is not None else Diagnostics()
        self.result = CheckResult(module, self.diags, registry)
        self.records: dict[str, Record] = dict(registry.records)
        self._gid = itertools.count()
        # per-workflow state
        self.wf: A.WorkflowDecl | None = None
        self.local_agents: dict[str, AgentInfo] = {}
        self.branches: list[tuple[int, int]] = []
        self.region: list[str] = []
        self.defined: dict[str, Span] = {}
        self.later: dict[str, Span] = {}
        self.used: set[str] = set()
        self.perms: A.PermissionDecl | None = None
        self.perm_scopes: set[str] = set()
        self.requirements: list[Requirement] = []
        self.effect = "read"

    def err(self, code: str, message: str, span: Span, hint: str | None = None) -> None:
        self.diags.error(code, message, span, hint)

    def warn(self, code: str, message: str, span: Span, hint: str | None = None) -> None:
        self.diags.warning(code, message, span, hint)

    # ============================================================ module
    def check(self) -> CheckResult:
        self.schemas()
        self.collect_decls()
        for name in self.workflow_order():
            self.workflow(self.workflows[name])
        for info in self.module_agents.values():
            self.agent_body(info, Scope())
        return self.result

    def schemas(self) -> None:
        for decl in self.module.schemas:
            if decl.name in self.records or decl.name in ty.PRIMITIVES or decl.name in ty.GENERIC_ARITY:
                self.err("E0202", f"type '{decl.name}' is already defined", decl.span,
                         hint="schema names must not repeat built-in or manifest types")
                continue
            fields: list[tuple[str, Type]] = []
            seen: set[str] = set()
            for f in decl.fields:
                if f.name in seen:
                    self.err("E0236", f"field '{f.name}' is declared twice in schema '{decl.name}'", f.span)
                seen.add(f.name)
                ftype = self.resolve_type(f.type, later=[s.name for s in self.module.schemas])
                if f.default is not None:
                    dtype = self.expr(f.default, Scope())
                    self.expect_assignable(dtype, ftype, f.default, f"the default of field '{f.name}'")
                    ftype = ftype.strip() if ftype.optional and dtype != NULL else ftype
                fields.append((f.name, ftype))
            rec = Record(decl.name, tuple(fields))
            self.records[decl.name] = rec
            self.result.schemas[decl.name] = rec

    def resolve_type(self, texpr: A.TypeExpr, later: list[str] | None = None) -> Type:
        problems: list = []
        t = ty.resolve(texpr, self.records, problems)
        for message, span in problems:
            name = message.split("'")[1] if "'" in message else ""
            hint = None
            if later and name in later:
                hint = f"schema '{name}' is defined further down; define it before it is used"
            else:
                hint = did_you_mean(name, list(self.records) + list(ty.PRIMITIVES) + list(ty.GENERIC_ARITY))
            self.err("E0201", message, span, hint)
        return t

    def collect_decls(self) -> None:
        self.workflows: dict[str, A.WorkflowDecl] = {}
        for wf in self.module.workflows:
            if wf.name in self.workflows:
                self.err("E0203", f"workflow '{wf.name}' is defined twice", wf.span)
                continue
            self.workflows[wf.name] = wf
        self.module_agents: dict[str, AgentInfo] = {}
        for decl in self.module.agents:
            if decl.name in self.module_agents:
                self.err("E0203", f"agent '{decl.name}' is defined twice", decl.span)
                continue
            self.module_agents[decl.name] = self.agent_signature(decl)
            self.result.agents[decl.name] = self.module_agents[decl.name]

    def workflow_order(self) -> list[str]:
        """Callees before callers; recursion is an error."""
        edges: dict[str, list[tuple[str, Span]]] = {}
        for name, wf in self.workflows.items():
            out: list[tuple[str, Span]] = []
            local = {a.name: a for a in wf.agents}
            for st in A.walk_stmts(wf.body):
                if not isinstance(st, A.StepStmt) or st.capability is None or len(st.capability.path) != 2:
                    continue
                kind, target = st.capability.path
                if kind == "workflow":
                    out.append((target, st.capability.span))
                elif kind == "agent":
                    agent = local.get(target) or (self.module_agents[target].decl if target in self.module_agents else None)
                    if agent is not None and agent.workflow:
                        out.append((agent.workflow, st.capability.span))
            edges[name] = out

        order: list[str] = []
        state: dict[str, int] = {}  # 1 visiting, 2 done

        def visit(n: str, stack: list[str]) -> None:
            state[n] = 1
            for callee, span in edges.get(n, []):
                if callee not in self.workflows:
                    continue  # reported at the use site
                if state.get(callee) == 1:
                    cycle = " -> ".join(stack[stack.index(callee):] + [callee]) if callee in stack else f"{n} -> {callee}"
                    self.err("E0211", f"workflows cannot call themselves, directly or indirectly ({cycle})", span,
                             hint="AEL has no recursion; use `for each` over a bounded list instead")
                elif state.get(callee) is None:
                    visit(callee, stack + [callee])
            state[n] = 2
            order.append(n)

        for n in self.workflows:
            if n not in state:
                visit(n, [n])
        return order

    # ============================================================ agents
    def agent_signature(self, decl: A.AgentDecl) -> AgentInfo:
        inputs: dict[str, Param] = {}
        for inp in decl.inputs:
            itype = self.resolve_type(inp.type)
            inputs[inp.name] = Param(inp.name, itype, str(inp.type), required=inp.default is None and not itype.optional)
        output = self.resolve_type(decl.output) if decl.output else STRING
        tools: list[CapabilitySpec] = []
        for ref in decl.tools:
            spec = self.lookup_capability(ref)
            if spec is not None:
                tools.append(spec)
        return AgentInfo(decl.name, decl, inputs, output, tools)

    def agent_requirements(self, info: AgentInfo) -> tuple[str, list[Requirement]]:
        effect, reqs = "read", []
        for spec in info.tools:
            effect = _merge_effect(effect, spec.effect)
            reqs.extend(Requirement(p.scope, spec.effect, p.target) for p in spec.permissions)
        delegate = self.result.workflows.get(info.decl.workflow or "")
        if delegate is not None:
            effect = _merge_effect(effect, delegate.effect)
            reqs.extend(delegate.requirements)
        return effect, reqs

    def agent_body(self, info: AgentInfo, outer: Scope) -> None:
        decl = info.decl
        if decl.objective is None and decl.workflow is None:
            self.err("E0231", f"agent '{decl.name}' needs an objective or a workflow", decl.span,
                     hint="model-backed agents set `objective: \"...\"`; deterministic agents set `workflow: name`")
        if decl.workflow and decl.workflow not in self.workflows:
            self.err("E0230", f"agent '{decl.name}' delegates to unknown workflow '{decl.workflow}'", decl.span,
                     hint=did_you_mean(decl.workflow, self.workflows))
        if decl.objective is not None and decl.model is None:
            self.err("E0239", f"agent '{decl.name}' has an objective but no model", decl.span,
                     hint="set `model: local.reasoning` (a model role) or a model name")
        if not 1 <= decl.max_iterations <= MAX_AGENT_ITERATIONS:
            self.err("E0232", f"max_iterations must be between 1 and {MAX_AGENT_ITERATIONS}", decl.span)
        if decl.memory not in MEMORY_MODES:
            self.err("E0241", f"agent memory must be one of {', '.join(MEMORY_MODES)}, not '{decl.memory}'", decl.span)
        for key in decl.budget:
            if key not in BUDGET_KEYS:
                self.err("E0233", f"unknown budget '{key}'", decl.span,
                         hint=did_you_mean(key, BUDGET_KEYS) or f"budgets are {', '.join(sorted(BUDGET_KEYS))}")
        scope = Scope(outer)
        scope.symbols["input"] = Symbol("input", Record("input", tuple((p.name, p.type) for p in info.inputs.values())),
                                        "input", decl.span)
        for name in ("objective", "context", "instructions"):
            value = getattr(decl, name)
            if value is not None:
                self.expr(value, scope)
        if decl.permissions is not None:
            granted, preset = self.permission_decl(decl.permissions, Scope())
            for spec in info.tools:
                for p in spec.permissions:
                    self.check_grant(granted, preset, Requirement(p.scope, spec.effect), decl.permissions.span,
                                     f"tool {spec.name} of agent '{decl.name}'", owner=f"agent '{decl.name}'")
                if not spec.permissions:
                    self.check_grant(granted, preset, Requirement(None, spec.effect), decl.permissions.span,
                                     f"tool {spec.name} of agent '{decl.name}'", owner=f"agent '{decl.name}'")

    # ============================================================ workflows
    def workflow(self, wf: A.WorkflowDecl) -> None:
        self.wf = wf
        self.branches, self.region, self.used = [], [], set()
        self.defined = {}
        self.requirements, self.effect = [], "read"
        self.later = {}
        for st in A.walk_stmts(wf.body):
            if isinstance(st, (A.StepStmt, A.LetStmt, A.VerifyStmt)):
                self.later.setdefault(st.name, st.span)

        top = Scope()
        inputs = self.inputs(wf)
        input_type = Record("input", tuple((p.name, p.type) for p in inputs.values()))
        top.symbols["input"] = Symbol("input", input_type, "input", wf.span)
        config_fields: list[tuple[str, Type]] = []
        for prop in wf.config:
            if prop.key in dict(config_fields):
                self.err("E0236", f"config key '{prop.key}' is given twice", prop.span)
            config_fields.append((prop.key, self.expr(prop.value, Scope())))
        top.symbols["config"] = Symbol("config", Record("config", tuple(config_fields)), "config", wf.span)

        self.perms = wf.permissions
        self.granted, self.preset = (set(), None)
        if wf.permissions is not None:
            self.granted, self.preset = self.permission_decl(wf.permissions, top)

        self.local_agents = {}
        for decl in wf.agents:
            if decl.name in self.local_agents:
                self.err("E0203", f"agent '{decl.name}' is defined twice", decl.span)
                continue
            info = self.agent_signature(decl)
            self.local_agents[decl.name] = info
            self.result.agents[f"{wf.name}.{decl.name}"] = info
            self.agent_body(info, Scope())

        body = Scope(top)
        self.stmts(wf.body, body)

        out_fields: list[tuple[str, Type]] = []
        for out in wf.outputs:
            if out.name in dict(out_fields):
                self.err("E0235", f"output '{out.name}' is declared twice", out.span)
            vtype = self.expr(out.value, body)
            if out.type is not None:
                declared = self.resolve_type(out.type)
                self.expect_assignable(vtype, declared, out.value, f"output '{out.name}'", code="E0234")
                vtype = declared
            out_fields.append((out.name, vtype))

        self.unused_results(wf)
        self.result.workflows[wf.name] = WorkflowInfo(
            wf.name, inputs, input_type, Record(f"{wf.name}.output", tuple(out_fields)), self.effect,
            list(self.requirements))
        self.wf = None

    def inputs(self, wf: A.WorkflowDecl) -> dict[str, Param]:
        params: dict[str, Param] = {}
        for inp in wf.inputs:
            if inp.name in params:
                self.err("E0236", f"input '{inp.name}' is declared twice", inp.span)
                continue
            itype = self.resolve_type(inp.type)
            if inp.default is not None:
                dtype = self.expr(inp.default, Scope())
                self.expect_assignable(dtype, itype, inp.default, f"the default of input '{inp.name}'")
            params[inp.name] = Param(inp.name, itype, str(inp.type),
                                     required=inp.default is None and not itype.optional)
        return params

    def unused_results(self, wf: A.WorkflowDecl) -> None:
        for (wname, name), info in self.result.steps.items():
            if wname != wf.name or name in self.used or info.effect != "read":
                continue
            span = self.defined.get(name, wf.span)
            self.warn("W0202", f"the result of read-only step '{name}' is never used", span,
                      hint="use it, return it in `output`, or remove the step")

    # ============================================================ permissions
    def permission_decl(self, decl: A.PermissionDecl, scope: Scope) -> tuple[set[str], str | None]:
        if decl.preset is not None:
            if decl.preset not in PRESETS:
                self.err("E0303", f"unknown permission preset '{decl.preset}'", decl.span,
                         hint=did_you_mean(decl.preset, PRESETS) or f"presets are {', '.join(PRESETS)}")
                return set(), "none"
            return set(), decl.preset
        known = self.registry.scopes()
        granted: set[str] = set()
        for entry in decl.entries:
            if entry.key in granted:
                self.err("E0310", f"permission '{entry.key}' is given twice", entry.span)
            granted.add(entry.key)
            if entry.key not in known:
                spec = self.registry.resolve(entry.key) if "." in entry.key else None
                if spec is not None:  # a capability named where a scope belongs: a common mix-up
                    needs = sorted({p.scope for p in spec.permissions})
                    hint = (f"'{entry.key}' is a capability, not a scope; " +
                            (f"it needs {', '.join(needs)}" if needs else "it needs no permission: leave it out") +
                            f". Scopes: {', '.join(sorted(known))}")
                else:
                    hint = did_you_mean(entry.key, known) or f"known scopes: {', '.join(sorted(known))}"
                self.err("E0302", f"unknown permission scope '{entry.key}'", entry.span, hint=hint)
            if not isinstance(entry.value, A.ListExpr):
                self.err("E0308", f"permission '{entry.key}' must be a list of paths or resources", entry.span,
                         hint=f'e.g. {entry.key}: ["./data"]')
                continue
            for item in entry.value.items:
                t = self.expr(item, scope)
                if not ty.assignable(t, STRING):
                    self.err("E0308", f"permission entries must be strings or paths, got {t}", item.span)
        return granted, None

    def check_grant(self, granted: set[str], preset: str | None, req: Requirement, span: Span, who: str,
                    owner: str, declared: bool = True) -> None:
        if not declared:
            if req.scope is not None:
                self.err("E0305", f"{who} needs permission '{req.scope}', but {owner} declares no permissions",
                         span, hint=f"add `permissions {{ {req.scope}: [...] }}` to {owner}")
            return
        if preset == "read_only":
            if req.effect != "read":
                self.err("E0306", f"{who} has effect '{req.effect}', which `permissions: read_only` forbids", span,
                         hint="declare the scopes it needs explicitly instead of the read_only preset")
            return
        if preset == "none":
            if req.scope is not None:
                self.err("E0306", f"{who} needs permission '{req.scope}', which `permissions: none` forbids", span)
            return
        if req.scope is not None and req.scope not in granted:
            self.err("E0304", f"{who} needs permission '{req.scope}', which {owner} does not grant", span,
                     hint=f"add `{req.scope}: [...]` to the permissions block")

    def require(self, req: Requirement, span: Span, who: str) -> None:
        self.requirements.append(req)
        self.effect = _merge_effect(self.effect, req.effect)
        assert self.wf is not None
        self.check_grant(self.granted, self.preset, req, span, who, f"workflow '{self.wf.name}'",
                         declared=self.perms is not None)

    # ============================================================ statements
    def stmts(self, stmts: list[A.Stmt], scope: Scope) -> None:
        for st in stmts:
            self.stmt(st, scope)

    def stmt(self, st: A.Stmt, scope: Scope) -> None:
        if isinstance(st, A.StepStmt):
            self.step(st, scope)
        elif isinstance(st, A.LetStmt):
            t = self.expr(st.value, scope)
            if st.type is not None:
                declared = self.resolve_type(st.type)
                self.expect_assignable(t, declared, st.value, f"let {st.name}")
                t = declared
            self.define(scope, Symbol(st.name, t, "let", st.span))
        elif isinstance(st, A.IfStmt):
            self.condition(st.condition, scope, "an if condition")
            for label, body in (("if", st.then), ("else", st.otherwise)):
                if body:
                    self.region_block(label, body, scope, ty.optional)
        elif isinstance(st, A.ForEachStmt):
            it = self.expr(st.iterable, scope)
            elem: Type
            if ty.is_error(it) or it == ANY:
                elem = ANY
            elif it.optional:
                self.err("E0209", f"cannot loop over a value that may be null ({it})", st.iterable.span,
                         hint="wrap it: default(x, [])")
                elem = ERROR
            elif isinstance(it, ListT):
                elem = it.elem
            else:
                self.err("E0219", f"for each needs a List, got {it}", st.iterable.span)
                elem = ERROR
            if st.limit is not None and st.limit < 1:
                self.err("E0238", "a loop limit must be at least 1", st.span)
            if st.parallel < 1:
                self.err("E0238", "loop parallelism must be at least 1", st.span)
            inner = Scope(scope)
            inner.symbols[st.var] = Symbol(st.var, elem, "loopvar", st.span, tuple(self.branches))
            if st.var in RESERVED_NAMES or scope.lookup(st.var) is not None or st.var in self.later:
                self.err("E0204", f"loop variable '{st.var}' hides another name", st.span, hint="rename the loop variable")
            self.region_block("for", st.body, scope, ListT, inner=inner)
        elif isinstance(st, A.ParallelStmt):
            gid = next(self._gid)
            inner = Scope(scope)
            self.region.append(f"parallel{gid}")
            for i, child in enumerate(st.body):
                self.branches.append((gid, i))
                self.stmt(child, inner)
                self.branches.pop()
            self.region.pop()
            self.export(inner, scope, lambda t: t)
        elif isinstance(st, A.VerifyStmt):
            self.verify_clauses(st.clauses, scope, st.name)
            self.define(scope, Symbol(st.name, BOOL, "verify", st.span, tuple(self.branches)))

    def region_block(self, label: str, body: list[A.Stmt], scope: Scope, wrap, inner: Scope | None = None) -> None:
        inner = inner or Scope(scope)
        self.region.append(f"{label}{next(self._gid)}")
        self.stmts(body, inner)
        self.region.pop()
        self.export(inner, scope, wrap)

    def export(self, inner: Scope, outer: Scope, wrap) -> None:
        for sym in inner.symbols.values():
            if sym.kind == "loopvar":
                continue
            outer.symbols[sym.name] = Symbol(sym.name, wrap(sym.type) if not ty.is_error(sym.type) else ERROR,
                                             sym.kind, sym.span, sym.branches, sym.step)

    def define(self, scope: Scope, sym: Symbol) -> None:
        if sym.name in RESERVED_NAMES:
            self.err("E0220", f"'{sym.name}' is a reserved name", sym.span, hint="choose another name")
            return
        if sym.name in self.defined:
            first = self.defined[sym.name]
            self.err("E0204", f"'{sym.name}' is already defined (line {first.line})", sym.span,
                     hint="names are unique within a workflow, also across if/else branches")
            return
        self.defined[sym.name] = sym.span
        scope.symbols[sym.name] = sym

    def condition(self, expr: A.Expr, scope: Scope, what: str) -> None:
        t = self.expr(expr, scope)
        if t.optional and ty.assignable(t.strip(), BOOL):
            self.err("E0209", f"{what} may be null", expr.span, hint="use present(x) or default(x, false)")
        elif not ty.assignable(t, BOOL):
            self.err("E0237", f"{what} must be Bool, got {t}", expr.span)

    # ============================================================ steps
    def step(self, st: A.StepStmt, scope: Scope) -> None:
        assert self.wf is not None
        target, ref, spec, params = "capability", "", None, {}
        known = False  # whether the parameter list is known, so unknown/missing arguments can be reported
        result: Type = ERROR
        effect, idempotent, reqs = "read", True, []
        cap = st.capability
        if cap is not None and cap.path[0] in ("workflow", "agent") and len(cap.path) == 2:
            target, name = cap.path
            ref = cap.name
            if cap.version:
                self.err("E0311", f"{target}s are not versioned; remove '@{cap.version}'", cap.span)
            if target == "workflow":
                info = self.result.workflows.get(name)
                if name not in self.workflows:
                    self.err("E0301", f"unknown workflow '{name}'", cap.span, hint=did_you_mean(name, self.workflows))
                elif name == self.wf.name:
                    self.err("E0211", "a workflow cannot call itself", cap.span,
                             hint="AEL has no recursion; use `for each` over a bounded list instead")
                elif info is not None:
                    params, result, effect, reqs = info.inputs, info.output_type, info.effect, list(info.requirements)
                    idempotent, known = effect == "read", True
                else:
                    result = ANY  # part of a recursion cycle, already reported
            else:
                agent = self.local_agents.get(name) or self.module_agents.get(name)
                if agent is None:
                    self.err("E0301", f"unknown agent '{name}'", cap.span,
                             hint=did_you_mean(name, list(self.local_agents) + list(self.module_agents)))
                else:
                    params, result = agent.inputs, agent.output
                    delegate = self.result.workflows.get(agent.decl.workflow or "")
                    if delegate is not None:  # a deterministic agent has its workflow's signature
                        params = agent.inputs or delegate.inputs
                        result = agent.output if agent.decl.output is not None else delegate.output_type
                    effect, reqs = self.agent_requirements(agent)
                    idempotent, known = effect == "read", True
        elif cap is not None:
            spec = self.lookup_capability(cap)
            if spec is not None:
                ref, params, result = spec.ref, spec.inputs, spec.output
                effect, idempotent = spec.effect, spec.idempotent
                reqs = [Requirement(p.scope, spec.effect, p.target) for p in spec.permissions]
                known = True
        label = f"step '{st.name}'"
        schema_args = self.arguments(st.args, params, scope, label, ref or (cap.name if cap else "?"),
                                     st.span, known=known, self_name=st.name)
        if spec is not None and spec.output_from_arg:
            schema = schema_args.get(spec.output_from_arg)
            result = self.records.get(schema, ERROR) if schema else ERROR

        if st.retry is not None:
            if not 1 <= st.retry.attempts <= MAX_RETRY_ATTEMPTS:
                self.err("E0215", f"retry attempts must be between 1 and {MAX_RETRY_ATTEMPTS}", st.retry.span)
            elif st.retry.attempts > 1 and effect != "read" and not idempotent:
                self.warn("W0201", f"retrying {label} may repeat its '{effect}' effect", st.retry.span,
                          hint="the capability is not idempotent; make sure a repeat is harmless")
        if st.timeout_ms is not None and st.timeout_ms <= 0:
            self.err("E0215", "a timeout must be longer than 0", st.span)
        for dep in st.after:
            sym = self.lookup(dep.id, dep.span, scope)
            if sym is not None and sym.kind not in ("step", "verify"):
                self.err("E0212", f"after: expects step names; '{dep.id}' is a {sym.kind}", dep.span)

        for req in reqs:
            self.require(req, cap.span if cap else st.span, f"{label} ({ref or '?'})")
        if not reqs and effect != "read":
            self.require(Requirement(None, effect), cap.span if cap else st.span, f"{label} ({ref or '?'})")

        verify_scope = Scope(scope)
        verify_scope.symbols[st.name] = Symbol(st.name, result, "step", st.span, tuple(self.branches), st)
        self.verify_clauses(st.verify, verify_scope, st.name)

        visible = ty.optional(result) if st.on_failure == "continue" and not ty.is_error(result) else result
        self.define(scope, Symbol(st.name, visible, "step", st.span, tuple(self.branches), st))
        self.result.steps[(self.wf.name, st.name)] = StepInfo(
            self.wf.name, st.name, target, ref, spec, result, effect, idempotent, reqs, tuple(self.region),
            schema_args)

    def lookup_capability(self, cap: A.CapRef) -> CapabilitySpec | None:
        spec = self.registry.resolve(cap.name, cap.version)
        if spec is not None:
            return spec
        versions = self.registry.versions(cap.name)
        if versions:
            self.err("E0309", f"no version of {cap.name} matches @{cap.version}", cap.span,
                     hint="available: " + ", ".join(v.version for v in versions))
        else:
            self.err("E0301", f"unknown capability '{cap.name}'", cap.span,
                     hint=did_you_mean(cap.name, self.registry.names()) or "run `ael capabilities list` to see them")
        return None

    def arguments(self, args: list[A.Property], params: dict[str, Param], scope: Scope, label: str, ref: str,
                  span: Span, known: bool, self_name: str | None = None) -> dict[str, str]:
        """Type-check `args` against `params`; returns schema-valued arguments by name."""
        schema_args: dict[str, str] = {}
        given = set()
        for arg in args:
            given.add(arg.key)
            if self_name is not None and self.mentions(arg.value, self_name):
                self.err("E0229", f"{label} cannot use its own result in its arguments", arg.value.span)
                continue
            param = params.get(arg.key)
            if param is None:
                if known:
                    hint = did_you_mean(arg.key, params) or (
                        f"{ref} takes: {', '.join(params)}" if params else f"{ref} takes no arguments")
                    self.err("E0212", f"{ref} has no argument '{arg.key}'", arg.span, hint=hint)
                self.expr(arg.value, scope)
                continue
            if param.type == ty.SCHEMA:
                if isinstance(arg.value, A.Name) and arg.value.id in self.result.schemas:
                    schema_args[arg.key] = arg.value.id
                    self.result.expr_types[id(arg.value)] = ty.SCHEMA
                else:
                    quoted = _string_literal(arg.value)
                    if quoted is not None and quoted in self.result.schemas:
                        hint = f"write the schema's name without quotes: `{arg.key}: {quoted}`"
                    elif quoted is not None:
                        hint = (f"declare `schema {quoted} {{ field: Type ... }}` at the top level and pass its name "
                                f"without quotes: `{arg.key}: {quoted}`")
                    else:
                        hint = (did_you_mean(getattr(arg.value, "id", ""), self.result.schemas)
                                or "declare one with `schema Name { field: Type }` and pass its name")
                    self.err("E0218", f"argument '{arg.key}' of {ref} must name a schema", arg.value.span,
                             hint=hint)
                continue
            t = self.expr(arg.value, scope)
            self.expect_assignable(t, param.type, arg.value, f"argument '{arg.key}' of {ref}")
        if known:
            for p in params.values():
                if p.required and p.name not in given:
                    self.err("E0213", f"{label} is missing required argument '{p.name}' ({p.type_text}) of {ref}",
                             span, hint=p.description or None)
        return schema_args

    @staticmethod
    def mentions(expr: A.Expr, name: str) -> bool:
        stack: list = [expr]
        while stack:
            e = stack.pop()
            if isinstance(e, A.Name) and e.id == name:
                return True
            if isinstance(e, (A.Attr, A.Index)):
                stack.append(e.obj)
                if isinstance(e, A.Index):
                    stack.append(e.index)
            elif isinstance(e, A.Call):
                stack.extend(e.args)
            elif isinstance(e, A.Unary):
                stack.append(e.operand)
            elif isinstance(e, A.Binary):
                stack.extend((e.left, e.right))
            elif isinstance(e, A.ListExpr):
                stack.extend(e.items)
            elif isinstance(e, A.MapExpr):
                stack.extend(v for _, v in e.items)
            elif isinstance(e, A.Interp):
                stack.extend(p for p in e.parts if not isinstance(p, str))
        return False

    def verify_clauses(self, clauses: list[A.VerifyClause], scope: Scope, owner: str) -> None:
        for clause in clauses:
            if isinstance(clause, A.ExpectClause):
                self.condition(clause.expr, scope, "an expect clause")
                if clause.message is not None:
                    self.expr(clause.message, scope)
                continue
            spec = None
            if clause.capability.path[0] in ("workflow", "agent"):
                self.err("E0217", "check must use a read-only capability, not a workflow or agent",
                         clause.capability.span)
            else:
                spec = self.lookup_capability(clause.capability)
            if spec is not None and spec.effect != "read":
                self.err("E0217", f"check must use a read-only capability; {spec.name} has effect '{spec.effect}'",
                         clause.capability.span)
            params = spec.inputs if spec is not None else {}
            self.arguments(clause.args, params, scope, f"check in '{owner}'", spec.ref if spec else "?",
                           clause.span, known=spec is not None)
            if spec is not None:
                for p in spec.permissions:
                    self.require(Requirement(p.scope, spec.effect, p.target), clause.capability.span,
                                 f"check {spec.name} in '{owner}'")
            if clause.expect is not None:
                inner = Scope(scope)
                inner.symbols["result"] = Symbol("result", spec.output if spec else ERROR, "result", clause.span)
                self.condition(clause.expect, inner, "a check's expect")

    # ============================================================ expressions
    def lookup(self, name: str, span: Span, scope: Scope) -> Symbol | None:
        sym = scope.lookup(name)
        if sym is None:
            if name in self.later:
                where = self.later[name]
                self.err("E0205", f"'{name}' is used before it is defined", span,
                         hint=f"it is defined at line {where.line}; AEL binds names top to bottom")
            else:
                inputs = scope.lookup("input")
                if inputs is not None and isinstance(inputs.type, Record) and inputs.type.field(name) is not None:
                    hint = f"inputs are read through `input`: write `input.{name}`"
                elif name == "output":
                    hint = "outputs are declared in `output { name = expr }` and cannot be read"
                else:
                    hint = did_you_mean(name, scope.visible())
                self.err("E0205", f"unknown name '{name}'", span, hint=hint)
            return None
        cur = dict(self.branches)
        for gid, idx in sym.branches:
            if gid in cur and cur[gid] != idx:
                self.err("E0206", f"'{name}' runs in parallel with this statement and cannot be used here", span,
                         hint="move the use after the parallel block")
                break
        self.used.add(name)
        return sym

    def expect_assignable(self, src: Type, dst: Type, expr: A.Expr, what: str, code: str = "E0214") -> None:
        if ty.assignable(src, dst):
            return
        reason = ty.why_not(src, dst)
        hint = reason
        if src.optional and not dst.optional:
            hint = (reason or "") + "; use default(x, fallback)"
        self.err(code, f"{what} expects {dst}, got {src}", expr.span, hint=hint)

    def expr(self, e: A.Expr, scope: Scope) -> Type:
        t = self._expr(e, scope)
        self.result.expr_types[id(e)] = t
        return t

    def _expr(self, e: A.Expr, scope: Scope) -> Type:
        if isinstance(e, A.Literal):
            return _literal_type(e.value)
        if isinstance(e, A.DurationLit):
            return DURATION
        if isinstance(e, A.Name):
            sym = self.lookup(e.id, e.span, scope)
            return sym.type if sym is not None else ERROR
        if isinstance(e, A.Attr):
            return self.attr(e, scope)
        if isinstance(e, A.Index):
            return self.index(e, scope)
        if isinstance(e, A.Call):
            return self.call(e, scope)
        if isinstance(e, A.Unary):
            return self.unary(e, scope)
        if isinstance(e, A.Binary):
            return self.binary(e, scope)
        if isinstance(e, A.ListExpr):
            return ListT(ty.unify([self.expr(i, scope) for i in e.items])) if e.items else ListT(ANY)
        if isinstance(e, A.MapExpr):
            fields: list[tuple[str, Type]] = []
            for key, value in e.items:
                if key in dict(fields):
                    self.err("E0228", f"key '{key}' appears twice in this map", value.span)
                fields.append((key, self.expr(value, scope)))
            return Record(None, tuple(fields))
        if isinstance(e, A.Interp):
            for part in e.parts:
                if not isinstance(part, str):
                    self.expr(part, scope)
            return STRING
        self.err("E0240", "a capability reference is not a value", e.span)
        return ERROR

    def attr(self, e: A.Attr, scope: Scope) -> Type:
        t = self.expr(e.obj, scope)
        if ty.is_error(t) or t == ANY:
            return t
        base, opt = t.strip(), t.optional

        def wrap(x: Type) -> Type:
            return ty.optional(x) if opt else x

        if isinstance(base, Record):
            ftype = base.field(e.name)
            if ftype is not None:
                return wrap(ftype)
            self.err("E0207", f"{base} has no field '{e.name}'", e.span,
                     hint=_field_hint(e.name, base))
            return ERROR
        if isinstance(base, ListT) and isinstance(base.elem.strip(), Record):
            rec = base.elem.strip()
            ftype = rec.field(e.name)  # type: ignore[union-attr]
            if ftype is not None:  # projection: files.path is the list of every file's path
                return wrap(ListT(ty.optional(ftype) if base.elem.optional else ftype))
            self.err("E0207", f"{rec} has no field '{e.name}'", e.span,
                     hint=_field_hint(e.name, rec))  # type: ignore[arg-type]
            return ERROR
        if isinstance(base, ListT) and base.elem == ANY:
            return wrap(ListT(ANY))
        if isinstance(base, MapT):
            return ty.optional(base.value)
        self.err("E0207", f"{base} has no field '{e.name}'", e.span,
                 hint=f"this is a {base} value itself, not a record: use it directly")
        return ERROR

    def index(self, e: A.Index, scope: Scope) -> Type:
        t = self.expr(e.obj, scope)
        it = self.expr(e.index, scope)
        if ty.is_error(t) or t == ANY:
            return t
        base, opt = t.strip(), t.optional
        out: Type
        if isinstance(base, ListT):
            if not ty.assignable(it, INT):
                self.err("E0214", f"a list index must be Int, got {it}", e.index.span)
            out = base.elem
        elif isinstance(base, MapT):
            if not ty.assignable(it, base.key):
                self.err("E0214", f"a key of {base} must be {base.key}, got {it}", e.index.span)
            out = ty.optional(base.value)
        elif base in ty.TEXT:
            if not ty.assignable(it, INT):
                self.err("E0214", f"a string index must be Int, got {it}", e.index.span)
            out = STRING
        elif isinstance(base, Record) and isinstance(e.index, A.Literal) and isinstance(e.index.value, str):
            ftype = base.field(e.index.value)
            if ftype is None:
                self.err("E0207", f"{base} has no field '{e.index.value}'", e.index.span,
                         hint=did_you_mean(e.index.value, base.field_names))
                return ERROR
            out = ftype
        else:
            self.err("E0223", f"cannot index a value of type {base}", e.span)
            return ERROR
        return ty.optional(out) if opt else out

    def call(self, e: A.Call, scope: Scope) -> Type:
        if e.func in SPECIAL_FORMS:
            if len(e.args) != 1 or not isinstance(e.args[0], A.Name):
                self.err("E0210", f"{e.func}() takes the name of one step", e.span)
                return ERROR
            arg = e.args[0]
            sym = self.lookup(arg.id, arg.span, scope)
            self.result.expr_types[id(arg)] = sym.type if sym else ERROR
            if sym is None:
                return ERROR
            if sym.kind != "step" or sym.step is None:
                self.err("E0210", f"{e.func}() takes a step name; '{arg.id}' is a {sym.kind}", arg.span)
            elif sym.step.on_failure != "continue":
                self.err("E0210", f"step '{arg.id}' stops the workflow when it fails, so {e.func}() is always "
                         f"{'false' if e.func == 'failed' else 'null'}", arg.span,
                         hint=f"add `on_failure: continue` to step '{arg.id}'")
            return BOOL if e.func == "failed" else ty.optional(ty.ERROR_RECORD)
        builtin = BUILTINS.get(e.func)
        arg_types = [self.expr(a, scope) for a in e.args]
        if builtin is None:
            hint = did_you_mean(e.func, list(BUILTINS) + list(SPECIAL_FORMS))
            if "." in e.func or e.func in ("read", "write", "scan"):
                hint = "capabilities are called with a step: step x { use ... }"
            self.err("E0224", f"unknown function '{e.func}'", e.span, hint=hint)
            return ERROR
        if not builtin.min_args <= len(e.args) <= builtin.max_args:
            self.err("E0225", f"{e.func}() takes {self._arity(builtin)}, got {len(e.args)}", e.span,
                     hint=builtin.signature)
            return ERROR
        if any(t.optional for t in arg_types) and e.func not in ("default", "present", "str"):
            bad = next(a for a, t in zip(e.args, arg_types) if t.optional)
            self.err("E0209", f"an argument of {e.func}() may be null", bad.span, hint="use default(x, fallback)")
            return ERROR
        out = builtin.rule(arg_types)
        if isinstance(out, str):
            self.err("E0226", f"{e.func}(): {out}", e.span, hint=builtin.signature)
            return ERROR
        return out

    @staticmethod
    def _arity(b) -> str:
        if b.min_args == b.max_args:
            return f"{b.min_args} argument{'s' if b.min_args != 1 else ''}"
        return f"{b.min_args} to {b.max_args} arguments"

    def unary(self, e: A.Unary, scope: Scope) -> Type:
        t = self.expr(e.operand, scope)
        if ty.is_error(t) or t == ANY:
            return BOOL if e.op == "not" else t
        if e.op == "not":
            if not ty.assignable(t, BOOL):
                self.err("E0227", f"'not' needs a Bool, got {t}", e.operand.span)
            return BOOL
        if t in ty.NUMERIC or t == DURATION:
            return t
        self.err("E0227", f"'-' needs a number, got {t}", e.operand.span)
        return ERROR

    def binary(self, e: A.Binary, scope: Scope) -> Type:
        lt, rt = self.expr(e.left, scope), self.expr(e.right, scope)
        op = e.op
        if op in ("and", "or"):
            for side, t in ((e.left, lt), (e.right, rt)):
                if t.optional:
                    self.err("E0209", f"an operand of '{op}' may be null", side.span, hint="use default(x, false)")
                elif not ty.assignable(t, BOOL):
                    self.err("E0227", f"'{op}' needs Bool operands, got {t}", side.span)
            return BOOL
        if op in ("==", "!="):
            a, b = lt.strip(), rt.strip()
            if not (ty.assignable(a, b) or ty.assignable(b, a) or NULL in (lt, rt)):
                self.warn("W0203", f"comparing {lt} with {rt} is always {'false' if op == '==' else 'true'}",
                          e.span)
            return BOOL
        if ty.is_error(lt) or ty.is_error(rt):
            return BOOL if op in ("<", ">", "<=", ">=", "in") else ERROR
        if op == "in":
            container = rt
            if container.optional:
                self.err("E0209", "the right side of 'in' may be null", e.right.span, hint="use default(x, [])")
            elif isinstance(container, ListT):
                if not (ty.assignable(lt, container.elem) or ty.assignable(container.elem, lt)):
                    self.warn("W0203", f"a {lt} is never in a {container}", e.span)
            elif isinstance(container, MapT):
                if not ty.assignable(lt, container.key):
                    self.warn("W0203", f"a {lt} is never a key of {container}", e.span)
            elif container in ty.TEXT or isinstance(container, Record):
                if not ty.assignable(lt, STRING):
                    self.err("E0222", f"'in' on {container} needs a String on the left, got {lt}", e.left.span)
            elif container != ANY:
                self.err("E0222", f"'in' needs a List, Map or String on the right, got {container}", e.right.span)
            return BOOL
        for side, t in ((e.left, lt), (e.right, rt)):
            if t.optional:
                self.err("E0209", f"an operand of '{op}' may be null", side.span, hint="use default(x, fallback)")
                return ERROR
        if lt == ANY or rt == ANY:
            return BOOL if op in ("<", ">", "<=", ">=") else ANY
        if op in ("<", ">", "<=", ">="):
            if (lt in ty.NUMERIC and rt in ty.NUMERIC) or (lt in ty.TEXT and rt in ty.TEXT) or lt == rt == DURATION:
                return BOOL
            self.err("E0222", f"cannot compare {lt} {op} {rt}", e.span)
            return BOOL
        if lt in ty.NUMERIC and rt in ty.NUMERIC:
            if op == "/":
                return FLOAT
            if op == "%" and (lt != INT or rt != INT):
                self.err("E0222", "'%' needs Int operands", e.span)
                return ERROR
            return INT if lt == rt == INT else FLOAT
        if op == "+" and lt in ty.TEXT and rt in ty.TEXT:
            return STRING
        if op == "+" and isinstance(lt, ListT) and isinstance(rt, ListT):
            return ListT(ty.unify([lt.elem, rt.elem]))
        if op in ("+", "-") and lt == rt == DURATION:
            return DURATION
        if op == "*" and {lt, rt} == {DURATION, INT}:
            return DURATION
        hint = "use string interpolation: \"${a}${b}\"" if op == "+" and STRING in (lt, rt) else None
        self.err("E0222", f"cannot apply '{op}' to {lt} and {rt}", e.span, hint=hint)
        return ERROR


def check(module: A.Module, registry: Registry | None = None) -> CheckResult:
    """Check a parsed module. Diagnostics are in `result.diagnostics`; nothing is raised."""
    return Checker(module, registry or Registry.default()).check()


def check_source(source: str, registry: Registry | None = None) -> CheckResult:
    """Parse and check. Checking is skipped when there are syntax errors."""
    module, diags = parse(source)
    if not diags.ok:
        return CheckResult(module, diags, registry or Registry())
    return Checker(module, registry or Registry.default(), diags).check()
