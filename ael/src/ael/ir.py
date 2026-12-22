"""Lowering: checked AST -> versioned, self-contained JSON IR (`ael-ir/1`).

The IR is a tree of graphs. A graph is an ordered list of nodes; each node
lists the nodes of the *same* graph it depends on. Regions (`if`, `for each`,
`parallel`) are nodes that contain graphs. A dependency on anything inside a
region is a dependency on the region node; a region node depends on everything
its contents need from outside. The runtime can therefore schedule each graph
on its own.

Dependency kinds:
  data        the node reads the other node's result
  completion  the node inspects the other node's outcome (`failed()`, `error()`)
  order       the node must start after the other node finished:
              explicit `after:` or an effect hazard (see below)

Effect ordering. Outside `parallel` blocks, nodes that touch the same
resource family (the first part of a permission scope, e.g. `filesystem`) keep
their source order whenever one of them has a side effect: a write waits for
earlier reads and writes of that family, and later reads wait for the write.
Read-only nodes otherwise run as soon as their data is ready. Inside
`parallel { }` the author asserts independence and no hazard edges are added.

The IR pins everything the runtime needs: capability contracts by exact
version, argument defaults, timeouts, retries, types and permissions. It is
deterministic: compiling the same source twice gives byte-identical JSON.
"""
from __future__ import annotations

import hashlib
import itertools
from dataclasses import dataclass, field
from typing import Any

from . import __version__
from . import ast as A
from . import types as ty
from .checker import CheckResult, StepInfo

IR_VERSION = "ael-ir/1"
NODE_KINDS = {"step", "let", "verify", "if", "foreach", "parallel"}
DEP_KINDS = {"data", "completion", "order"}


class IRError(Exception):
    pass


# ---------------------------------------------------------------- types


def type_json(t: ty.Type, named: dict[str, ty.Record]) -> Any:
    """Structured type; named records go into the document's `types` table."""
    if isinstance(t, ty.Opt):
        return {"optional": type_json(t.inner, named)}
    if isinstance(t, ty.ListT):
        return {"list": type_json(t.elem, named)}
    if isinstance(t, ty.MapT):
        return {"map": [type_json(t.key, named), type_json(t.value, named)]}
    if isinstance(t, ty.Record):
        if t.name and "." not in t.name and t.name not in ("input", "config"):
            if t.name not in named:
                named[t.name] = t
                for _, ft in t.fields:
                    type_json(ft, named)
            return {"record": t.name}
        return {"fields": {k: type_json(ft, named) for k, ft in t.fields}}
    if ty.is_error(t):
        return "Any"
    return str(t)


# ---------------------------------------------------------------- lowering


@dataclass
class _Node:
    """A node under construction, with the bookkeeping needed to compute edges."""

    data: dict
    refs: set[str] = field(default_factory=set)  # free names read
    completion: set[str] = field(default_factory=set)  # names whose outcome is inspected
    after: set[str] = field(default_factory=set)  # explicit ordering
    defines: set[str] = field(default_factory=set)  # names bound by (or inside) this node
    families: set[str] = field(default_factory=set)
    effect: str = "read"

    @property
    def id(self) -> str:
        return self.data["id"]


class Lowerer:
    def __init__(self, result: CheckResult):
        if not result.ok:
            raise IRError("cannot lower a module with errors")
        self.r = result
        self.named: dict[str, ty.Record] = {}
        self.capabilities: dict[str, dict] = {}
        self.wf: A.WorkflowDecl | None = None
        self._ids = itertools.count(1)

    # ------------------------------------------------------------ module
    def module(self, source: str | None = None, filename: str | None = None) -> dict:
        workflows = {wf.name: self.workflow(wf) for wf in self.r.module.workflows}
        agents = {a.name: self.agent(a) for a in self.r.module.agents}
        doc: dict[str, Any] = {
            "version": IR_VERSION,
            "compiler": f"ael {__version__}",
            "source": {"file": filename, "sha256": hashlib.sha256(source.encode()).hexdigest() if source else None},
            "workflows": workflows,
            "agents": agents,
            "schemas": sorted(self.r.schemas),
        }
        doc["types"] = {name: {"fields": {k: type_json(t, self.named) for k, t in rec.fields}}
                        for name, rec in sorted(self._all_named().items())}
        for decl in self.r.module.schemas:  # defaults and descriptions of declared schemas (for models)
            entry = doc["types"].get(decl.name)
            if entry is None:
                continue
            defaults = {f.name: self.expr(f.default) for f in decl.fields if f.default is not None}
            descriptions = {f.name: f.description for f in decl.fields if f.description}
            if defaults:
                entry["defaults"] = defaults
            if descriptions:
                entry["descriptions"] = descriptions
        doc["capabilities"] = dict(sorted(self.capabilities.items()))
        return doc

    def _all_named(self) -> dict[str, ty.Record]:
        # type_json may discover nested records while we iterate; loop to a fixed point
        seen: dict[str, ty.Record] = {}
        while len(seen) != len(self.named):
            for name, rec in list(self.named.items()):
                if name not in seen:
                    seen[name] = rec
                    for _, t in rec.fields:
                        type_json(t, self.named)
        return seen

    # ------------------------------------------------------------ workflow
    def workflow(self, wf: A.WorkflowDecl) -> dict:
        self.wf = wf
        self._ids = itertools.count(1)
        info = self.r.workflows[wf.name]
        graph, _ = self.graph(wf.body, parallel=False)
        out: dict[str, Any] = {
            "name": wf.name,
            "description": wf.description,
            "inputs": {p.name: self.input(wf, p) for p in info.inputs.values()},
            "config": {p.key: self.expr(p.value) for p in wf.config},
            "permissions": self.permissions(wf.permissions),
            "effect": info.effect,
            "requirements": sorted({(q.scope, q.effect) for q in info.requirements if q.scope}),
            "graph": graph,
            "outputs": {
                o.name: {"type": type_json(dict(info.output_type.fields)[o.name], self.named), "expr": self.expr(o.value)}
                for o in wf.outputs
            },
            "agents": {a.name: self.agent(a) for a in wf.agents},
            "span": [wf.span.line, wf.span.col],
        }
        out["requirements"] = [{"scope": s, "effect": e} for s, e in out["requirements"]]
        self.wf = None
        return out

    def input(self, wf: A.WorkflowDecl, p) -> dict:
        decl = next(i for i in wf.inputs if i.name == p.name)
        default = self.expr(decl.default) if decl.default is not None else None
        return {"type": type_json(p.type, self.named), "required": p.required, "default": default}

    def permissions(self, decl: A.PermissionDecl | None) -> dict | None:
        if decl is None:
            return None
        if decl.preset is not None:
            return {"preset": decl.preset}
        return {"grants": {e.key: [self.expr(i) for i in e.value.items] for e in decl.entries
                           if isinstance(e.value, A.ListExpr)}}

    def agent(self, decl: A.AgentDecl) -> dict:
        key = decl.name if self.wf is None else f"{self.wf.name}.{decl.name}"
        info = self.r.agents[key]
        inputs = {p.name: {"type": type_json(p.type, self.named), "required": p.required} for p in info.inputs.values()}
        output = type_json(info.output, self.named)
        tools = [s.ref for s in info.tools]
        tool_types: dict[str, dict] = {}  # typed signatures, for argument schemas and checks at run time
        for spec in info.tools:
            self.capabilities[spec.ref] = spec.to_dict()
            tool_types[spec.ref] = {
                "input": {p.name: type_json(p.type, self.named) for p in spec.inputs.values()},
                "output": "Any" if spec.output_from_arg else type_json(spec.output, self.named),
            }
        return {
            "name": decl.name,
            "model": decl.model,
            "objective": self.expr(decl.objective) if decl.objective is not None else None,
            "context": self.expr(decl.context) if decl.context is not None else None,
            "instructions": self.expr(decl.instructions) if decl.instructions is not None else None,
            "tools": tools,
            "tool_types": tool_types,
            "workflow": decl.workflow,
            "inputs": inputs,
            "output": output,
            "max_iterations": decl.max_iterations,
            "timeout_ms": decl.timeout_ms,
            "budget": dict(sorted(decl.budget.items())),
            "memory": decl.memory,
            "permissions": self.permissions(decl.permissions),
        }

    # ------------------------------------------------------------ graphs
    def graph(self, stmts: list[A.Stmt], parallel: bool) -> tuple[dict, list[_Node]]:
        nodes = [self.node(s) for s in stmts]
        owner: dict[str, str] = {}
        for n in nodes:
            for name in n.defines:
                owner[name] = n.id
        index = {n.id: i for i, n in enumerate(nodes)}
        for n in nodes:
            deps: dict[str, str] = {}

            def add(name_or_id: str, kind: str, by_id: bool = False) -> None:
                target = name_or_id if by_id else owner.get(name_or_id)
                if target is None or target == n.id:
                    return
                if deps.get(target) == "data":
                    return
                if kind == "data" or target not in deps or (deps[target] == "order" and kind == "completion"):
                    deps[target] = kind

            for name in sorted(n.refs):
                add(name, "data")
            for name in sorted(n.completion):
                add(name, "completion")
            for name in sorted(n.after):
                add(name, "order")
            n.data["deps"] = deps  # finalised below
        if not parallel:
            self.hazards(nodes)
        for n in nodes:
            deps = n.data["deps"]
            n.data["deps"] = [{"node": d, "kind": deps[d]} for d in sorted(deps, key=lambda d: index[d])]
        return {"nodes": [n.data for n in nodes]}, nodes

    @staticmethod
    def hazards(nodes: list[_Node]) -> None:
        last_writer: dict[str, str] = {}
        readers: dict[str, list[str]] = {}
        for n in nodes:
            deps = n.data["deps"]
            for fam in sorted(n.families):
                w = last_writer.get(fam)
                if w is not None and w not in deps:
                    deps[w] = "order"
            if n.effect != "read":
                for fam in sorted(n.families):
                    for r in readers.get(fam, []):
                        if r not in deps:
                            deps[r] = "order"
                    last_writer[fam] = n.id
                    readers[fam] = []
            else:
                for fam in n.families:
                    readers.setdefault(fam, []).append(n.id)

    def region(self, kind: str, data: dict, children: list[_Node], extra_refs: set[str] = frozenset(),
               bound: set[str] = frozenset()) -> _Node:
        inside: set[str] = set()
        for c in children:
            inside |= c.defines
        n = _Node(data)
        n.defines = set(inside)
        n.refs = (set(extra_refs) | set().union(*(c.refs for c in children))) - inside - set(bound)
        n.completion = set().union(*(c.completion for c in children)) - inside
        n.after = set().union(*(c.after for c in children)) - inside
        n.families = set().union(*(c.families for c in children))
        for c in children:
            n.effect = c.effect if ty.effect_rank(c.effect) > ty.effect_rank(n.effect) else n.effect
        data["effect"] = n.effect
        return n

    def node(self, st: A.Stmt) -> _Node:
        if isinstance(st, A.StepStmt):
            return self.step(st)
        if isinstance(st, A.LetStmt):
            n = _Node({"id": st.name, "kind": "let", "expr": self.expr(st.value), "effect": "read",
                       "type": type_json(self.r.type_of(st.value) or ty.ANY, self.named),
                       "span": [st.span.line, st.span.col]})
            n.refs, n.completion = self.free(st.value)
            n.defines = {st.name}
            return n
        if isinstance(st, A.VerifyStmt):
            clauses, refs, completion, families = self.clauses(st.clauses, exclude=set())
            n = _Node({"id": st.name, "kind": "verify", "clauses": clauses, "effect": "read",
                       "span": [st.span.line, st.span.col]})
            n.refs, n.completion, n.families, n.defines = refs, completion, families, {st.name}
            return n
        if isinstance(st, A.IfStmt):
            rid = f"if#{next(self._ids)}"
            then, then_nodes = self.graph(st.then, parallel=False)
            other, other_nodes = self.graph(st.otherwise, parallel=False)
            data = {"id": rid, "kind": "if", "condition": self.expr(st.condition), "then": then, "else": other,
                    "span": [st.span.line, st.span.col]}
            refs, completion = self.free(st.condition)
            n = self.region("if", data, then_nodes + other_nodes, extra_refs=refs)
            n.completion |= completion
            return n
        if isinstance(st, A.ForEachStmt):
            rid = f"for#{next(self._ids)}"
            body, body_nodes = self.graph(st.body, parallel=False)
            data = {"id": rid, "kind": "foreach", "var": st.var, "iterable": self.expr(st.iterable),
                    "limit": st.limit, "parallel": st.parallel, "body": body, "span": [st.span.line, st.span.col]}
            refs, completion = self.free(st.iterable)
            n = self.region("foreach", data, body_nodes, extra_refs=refs, bound={st.var})
            n.completion |= completion
            return n
        if isinstance(st, A.ParallelStmt):
            rid = f"parallel#{next(self._ids)}"
            body, body_nodes = self.graph(st.body, parallel=True)
            data = {"id": rid, "kind": "parallel", "body": body, "span": [st.span.line, st.span.col]}
            return self.region("parallel", data, body_nodes)
        raise IRError(f"cannot lower {type(st).__name__}")

    def step(self, st: A.StepStmt) -> _Node:
        assert self.wf is not None
        info: StepInfo = self.r.steps[(self.wf.name, st.name)]
        spec = info.spec
        args: dict[str, Any] = {}
        refs: set[str] = set()
        completion: set[str] = set()
        for a in st.args:
            if a.key in info.schema_args:
                args[a.key] = {"schema": info.schema_args[a.key]}
                continue
            args[a.key] = self.expr(a.value)
            r, c = self.free(a.value)
            refs |= r
            completion |= c
        if spec is not None:
            self.capabilities[spec.ref] = spec.to_dict()
            for p in spec.inputs.values():
                if p.name not in args and not p.required:
                    args[p.name] = {"lit": p.default}
            call = {"type": "capability", "ref": spec.ref, "name": spec.name, "version": spec.version}
            timeout = st.timeout_ms if st.timeout_ms is not None else spec.timeout_ms
            resources = list(spec.resources)
        else:
            call = {"type": info.target, "name": info.ref.split(".", 1)[1]}
            timeout, resources = st.timeout_ms, []
        retry = st.retry or A.RetryDecl()
        clauses, vrefs, vcompletion, vfamilies = self.clauses(st.verify, exclude={st.name})
        data = {
            "id": st.name,
            "kind": "step",
            "call": call,
            "args": args,
            "effect": info.effect,
            "idempotent": info.idempotent,
            "requirements": [{"scope": q.scope, "effect": q.effect, **({"target": q.target} if q.target else {})}
                             for q in info.requirements if q.scope],
            "resources": resources,
            "timeout_ms": timeout,
            "retry": {"attempts": retry.attempts, "backoff": retry.backoff, "delay_ms": retry.delay_ms,
                      "max_delay_ms": retry.max_delay_ms, "on": list(retry.on)},
            "on_failure": st.on_failure,
            "verify": clauses,
            "result_type": type_json(info.result_type, self.named),
            "description": st.description,
            "span": [st.span.line, st.span.col],
        }
        n = _Node(data)
        n.refs = refs | vrefs
        n.completion = completion | vcompletion
        n.after = {d.id for d in st.after}
        n.defines = {st.name}
        n.families = {q.scope.split(".")[0] for q in info.requirements if q.scope} | vfamilies
        n.effect = info.effect
        return n

    def clauses(self, clauses: list[A.VerifyClause], exclude: set[str]):
        out: list[dict] = []
        refs: set[str] = set()
        completion: set[str] = set()
        families: set[str] = set()
        for c in clauses:
            if isinstance(c, A.ExpectClause):
                out.append({"expect": self.expr(c.expr), "message": self.expr(c.message) if c.message else None,
                            "span": [c.span.line, c.span.col]})
                r, k = self.free(c.expr)
                refs |= r
                completion |= k
                if c.message is not None:
                    r, k = self.free(c.message)
                    refs |= r
                    completion |= k
                continue
            spec = self.r.registry.resolve(c.capability.name, c.capability.version)
            assert spec is not None
            self.capabilities[spec.ref] = spec.to_dict()
            args = {a.key: self.expr(a.value) for a in c.args}
            for a in c.args:
                r, k = self.free(a.value)
                refs |= r
                completion |= k
            for p in spec.inputs.values():
                if p.name not in args and not p.required:
                    args[p.name] = {"lit": p.default}
            expect = None
            if c.expect is not None:
                expect = self.expr(c.expect)
                r, k = self.free(c.expect)
                refs |= r - {"result"}
                completion |= k
            families |= {p.scope.split(".")[0] for p in spec.permissions}
            out.append({"check": {"ref": spec.ref, "name": spec.name, "version": spec.version}, "args": args,
                        "expect": expect, "timeout_ms": spec.timeout_ms,
                        "requirements": [{"scope": p.scope, "effect": spec.effect,
                                          **({"target": p.target} if p.target else {})} for p in spec.permissions],
                        "span": [c.span.line, c.span.col]})
        return out, refs - exclude, completion - exclude, families

    # ------------------------------------------------------------ expressions
    def free(self, e: A.Expr | None) -> tuple[set[str], set[str]]:
        """(names read, names whose outcome is inspected) in an expression."""
        refs: set[str] = set()
        completion: set[str] = set()
        stack: list = [e] if e is not None else []
        while stack:
            x = stack.pop()
            if isinstance(x, A.Name):
                refs.add(x.id)
            elif isinstance(x, A.Attr):
                stack.append(x.obj)
            elif isinstance(x, A.Index):
                stack.extend((x.obj, x.index))
            elif isinstance(x, A.Call):
                if x.func in ("failed", "error") and len(x.args) == 1 and isinstance(x.args[0], A.Name):
                    completion.add(x.args[0].id)
                else:
                    stack.extend(x.args)
            elif isinstance(x, A.Unary):
                stack.append(x.operand)
            elif isinstance(x, A.Binary):
                stack.extend((x.left, x.right))
            elif isinstance(x, A.ListExpr):
                stack.extend(x.items)
            elif isinstance(x, A.MapExpr):
                stack.extend(v for _, v in x.items)
            elif isinstance(x, A.Interp):
                stack.extend(p for p in x.parts if not isinstance(p, str))
        return refs - {"input", "config"}, completion

    def expr(self, e: A.Expr) -> dict:
        if isinstance(e, A.Literal):
            return {"lit": e.value}
        if isinstance(e, A.DurationLit):
            return {"lit": e.ms}
        if isinstance(e, A.Name):
            return {"ref": e.id}
        if isinstance(e, A.Attr):
            base = self.r.type_of(e.obj)
            node = {"get": self.expr(e.obj), "field": e.name}
            if base is not None and isinstance(base.strip(), ty.ListT):
                node["project"] = True
            return node
        if isinstance(e, A.Index):
            return {"index": self.expr(e.obj), "at": self.expr(e.index)}
        if isinstance(e, A.Call):
            if e.func in ("failed", "error"):
                return {e.func: e.args[0].id}  # type: ignore[union-attr]
            return {"call": e.func, "args": [self.expr(a) for a in e.args]}
        if isinstance(e, A.Unary):
            return {"op": "neg" if e.op == "-" else "not", "args": [self.expr(e.operand)]}
        if isinstance(e, A.Binary):
            return {"op": e.op, "args": [self.expr(e.left), self.expr(e.right)]}
        if isinstance(e, A.ListExpr):
            return {"list": [self.expr(i) for i in e.items]}
        if isinstance(e, A.MapExpr):
            return {"map": {k: self.expr(v) for k, v in e.items}}
        if isinstance(e, A.Interp):
            return {"concat": [{"lit": p} if isinstance(p, str) else self.expr(p) for p in e.parts]}
        raise IRError(f"cannot lower expression {type(e).__name__}")


def lower(result: CheckResult, source: str | None = None, filename: str | None = None) -> dict:
    return Lowerer(result).module(source, filename)


# ---------------------------------------------------------------- validation


def validate(doc: Any) -> list[str]:
    """Structural validation of an IR document (for the runtime, and for IR written by other tools)."""
    problems: list[str] = []
    if not isinstance(doc, dict):
        return ["the IR must be a JSON object"]
    if doc.get("version") != IR_VERSION:
        return [f"unsupported IR version {doc.get('version')!r}; this runtime reads {IR_VERSION}"]
    workflows = doc.get("workflows")
    if not isinstance(workflows, dict) or not workflows:
        return ["the IR has no workflows"]
    caps = doc.get("capabilities") or {}

    def check_graph(graph: Any, where: str, seen_ids: set[str]) -> None:
        if not isinstance(graph, dict) or not isinstance(graph.get("nodes"), list):
            problems.append(f"{where}: a graph needs a node list")
            return
        position: dict[str, int] = {}
        for i, node in enumerate(graph["nodes"]):
            nid = node.get("id") if isinstance(node, dict) else None
            if not isinstance(nid, str):
                problems.append(f"{where}: node {i} has no id")
                continue
            if nid in seen_ids:
                problems.append(f"{where}: duplicate node id {nid!r}")
            seen_ids.add(nid)
            kind = node.get("kind")
            if kind not in NODE_KINDS:
                problems.append(f"{where}/{nid}: unknown node kind {kind!r}")
            for dep in node.get("deps", []):
                target = dep.get("node")
                if dep.get("kind") not in DEP_KINDS:
                    problems.append(f"{where}/{nid}: unknown dependency kind {dep.get('kind')!r}")
                if target not in position:
                    problems.append(f"{where}/{nid}: depends on {target!r}, which is not an earlier node of the same graph")
            position[nid] = i
            if kind == "step" and node.get("call", {}).get("type") == "capability":
                if node["call"].get("ref") not in caps:
                    problems.append(f"{where}/{nid}: capability {node['call'].get('ref')!r} is not pinned in the IR")
            if kind == "if":
                check_graph(node.get("then"), f"{where}/{nid}.then", seen_ids)
                check_graph(node.get("else"), f"{where}/{nid}.else", seen_ids)
            elif kind in ("foreach", "parallel"):
                check_graph(node.get("body"), f"{where}/{nid}", seen_ids)

    for name, wf in workflows.items():
        if not isinstance(wf, dict):
            problems.append(f"workflow {name}: not an object")
            continue
        check_graph(wf.get("graph"), name, set())
    return problems


def iter_nodes(graph: dict):
    """Every node of a graph, depth first, regions included."""
    for node in graph["nodes"]:
        yield node
        if node["kind"] == "if":
            yield from iter_nodes(node["then"])
            yield from iter_nodes(node["else"])
        elif node["kind"] in ("foreach", "parallel"):
            yield from iter_nodes(node["body"])
