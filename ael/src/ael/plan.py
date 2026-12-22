"""Human-readable views of an IR document: an execution plan and a Mermaid diagram.

Both work on the IR alone (never the AST), so they show exactly what the runtime
would run.
"""
from __future__ import annotations

import json
from typing import Any

from .ir import iter_nodes

PRECEDENCE = {"or": 1, "and": 2, "not": 3, "==": 4, "!=": 4, "<": 4, ">": 4, "<=": 4, ">=": 4, "in": 4,
              "+": 5, "-": 5, "*": 6, "/": 6, "%": 6, "neg": 7}


def fmt(e: Any, parent: int = 0) -> str:
    """IR expression -> AEL-like source text."""
    if e is None:
        return "null"
    if "lit" in e:
        v = e["lit"]
        return json.dumps(v) if not isinstance(v, bool) and v is not None else ("null" if v is None else str(v).lower())
    if "ref" in e:
        return e["ref"]
    if "get" in e:
        return f"{fmt(e['get'], 8)}.{e['field']}"
    if "index" in e:
        return f"{fmt(e['index'], 8)}[{fmt(e['at'])}]"
    if "call" in e:
        return f"{e['call']}({', '.join(fmt(a) for a in e['args'])})"
    if "failed" in e:
        return f"failed({e['failed']})"
    if "error" in e:
        return f"error({e['error']})"
    if "schema" in e:
        return e["schema"]
    if "op" in e:
        op, args = e["op"], e["args"]
        prec = PRECEDENCE[op]
        if op == "not":
            text = f"not {fmt(args[0], prec)}"
        elif op == "neg":
            text = f"-{fmt(args[0], prec)}"
        else:
            text = f"{fmt(args[0], prec)} {op} {fmt(args[1], prec + 1)}"
        return f"({text})" if prec < parent else text
    if "list" in e:
        return "[" + ", ".join(fmt(i) for i in e["list"]) + "]"
    if "map" in e:
        return "{ " + ", ".join(f"{k}: {fmt(v)}" for k, v in e["map"].items()) + " }"
    if "concat" in e:
        out = []
        for p in e["concat"]:
            if "lit" in p and isinstance(p["lit"], str):
                out.append(p["lit"].replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n"))
            else:
                out.append("${" + fmt(p) + "}")
        return '"' + "".join(out) + '"'
    return "?"


def fmt_type(t: Any) -> str:
    if isinstance(t, str):
        return t
    if "optional" in t:
        return fmt_type(t["optional"]) + "?"
    if "list" in t:
        return f"List<{fmt_type(t['list'])}>"
    if "map" in t:
        return f"Map<{fmt_type(t['map'][0])}, {fmt_type(t['map'][1])}>"
    if "record" in t:
        return t["record"]
    return "{" + ", ".join(f"{k}: {fmt_type(v)}" for k, v in t["fields"].items()) + "}"


def _duration(ms: int | None) -> str:
    if ms is None:
        return ""
    for unit, size in (("h", 3_600_000), ("m", 60_000), ("s", 1000)):
        if ms % size == 0 and ms >= size:
            return f"{ms // size}{unit}"
    return f"{ms}ms"


def stages(graph: dict) -> list[list[dict]]:
    """Group a graph's nodes into stages: a node's stage is one more than its latest dependency's."""
    level: dict[str, int] = {}
    for node in graph["nodes"]:
        level[node["id"]] = 1 + max((level[d["node"]] for d in node["deps"]), default=0)
    out: list[list[dict]] = [[] for _ in range(max(level.values(), default=0))]
    for node in graph["nodes"]:
        out[level[node["id"]] - 1].append(node)
    return out


def select(doc: dict, workflow: str | None) -> dict:
    workflows = doc["workflows"]
    if workflow is None:
        return next(iter(workflows.values()))
    if workflow not in workflows:
        raise KeyError(f"no workflow named {workflow!r}; this file has: {', '.join(workflows)}")
    return workflows[workflow]


# ---------------------------------------------------------------- plan


def render_plan(doc: dict, workflow: str | None = None) -> str:
    wf = select(doc, workflow)
    lines = [f"workflow {wf['name']}   effect: {wf['effect']}"]
    if wf.get("description"):
        lines.append(f"  {wf['description']}")
    if wf["inputs"]:
        lines.append("inputs:")
        for name, spec in wf["inputs"].items():
            default = f" = {fmt(spec['default'])}" if spec["default"] is not None else ""
            lines.append(f"  {name}: {fmt_type(spec['type'])}{default}")
    perms = wf["permissions"]
    if perms is None:
        lines.append("permissions: none declared")
    elif "preset" in perms:
        lines.append(f"permissions: {perms['preset']}")
    else:
        lines.append("permissions:")
        for scope, items in perms["grants"].items():
            lines.append(f"  {scope}: [{', '.join(fmt(i) for i in items)}]")
    effects = [n for n in iter_nodes(wf["graph"]) if n["kind"] == "step" and n["effect"] != "read"]
    if effects:
        lines.append("side effects:")
        for n in effects:
            targets = ", ".join(f"{q['scope']} on {fmt(n['args'][q['target']])}" if q.get("target") in n["args"]
                                else q["scope"] for q in n["requirements"])
            lines.append(f"  {n['id']}: {n['effect']}{' (idempotent)' if n['idempotent'] else ''}  {targets}")
    lines.append("")
    _plan_graph(wf["graph"], lines, 0)
    if wf["outputs"]:
        lines.append("")
        lines.append("outputs:")
        for name, out in wf["outputs"].items():
            lines.append(f"  {name}: {fmt_type(out['type'])} = {fmt(out['expr'])}")
    return "\n".join(lines)


def _deps_text(node: dict) -> str:
    marks = {"data": "", "order": " (order)", "completion": " (outcome)"}
    if not node["deps"]:
        return ""
    return "  after " + ", ".join(d["node"] + marks[d["kind"]] for d in node["deps"])


def _plan_graph(graph: dict, lines: list[str], depth: int) -> None:
    pad = "  " * depth
    if not graph["nodes"]:
        lines.append(f"{pad}(nothing)")
        return
    for i, stage in enumerate(stages(graph), 1):
        concurrent = " (concurrent)" if len(stage) > 1 else ""
        lines.append(f"{pad}stage {i}{concurrent}")
        for node in stage:
            _plan_node(node, lines, depth + 1)


def _plan_node(node: dict, lines: list[str], depth: int) -> None:
    pad = "  " * depth
    kind = node["kind"]
    if kind == "step":
        call = node["call"]
        target = call["ref"] if call["type"] == "capability" else f"{call['type']}.{call['name']}"
        extras = [node["effect"]]
        if node["retry"]["attempts"] > 1:
            extras.append(f"retry {node['retry']['attempts']}x {node['retry']['backoff']}")
        if node["timeout_ms"] is not None:
            extras.append(f"timeout {_duration(node['timeout_ms'])}")
        if node["on_failure"] == "continue":
            extras.append("continues on failure")
        if node["verify"]:
            extras.append(f"{len(node['verify'])} check(s)")
        if node["resources"]:
            extras.append("uses " + ",".join(node["resources"]))
        lines.append(f"{pad}{node['id']} = {target}   [{', '.join(extras)}]{_deps_text(node)}")
    elif kind == "let":
        lines.append(f"{pad}{node['id']} = {fmt(node['expr'])}{_deps_text(node)}")
    elif kind == "verify":
        lines.append(f"{pad}verify {node['id']}   [{len(node['clauses'])} check(s)]{_deps_text(node)}")
    elif kind == "if":
        lines.append(f"{pad}if {fmt(node['condition'])}{_deps_text(node)}")
        _plan_graph(node["then"], lines, depth + 1)
        if node["else"]["nodes"]:
            lines.append(f"{pad}else")
            _plan_graph(node["else"], lines, depth + 1)
    elif kind == "foreach":
        mode = f"{node['parallel']} at a time" if node["parallel"] > 1 else "one at a time"
        limit = f", at most {node['limit']}" if node["limit"] else ""
        lines.append(f"{pad}for each {node['var']} in {fmt(node['iterable'])}   [{mode}{limit}]{_deps_text(node)}")
        _plan_graph(node["body"], lines, depth + 1)
    elif kind == "parallel":
        lines.append(f"{pad}parallel{_deps_text(node)}")
        _plan_graph(node["body"], lines, depth + 1)


# ---------------------------------------------------------------- mermaid


def _mid(node_id: str) -> str:
    """Mermaid-safe id. Region ids contain '#', user names never do."""
    return ("r_" + node_id.replace("#", "_")) if "#" in node_id else "n_" + node_id


def _label(text: str) -> str:
    return '"' + text.replace('"', "#quot;") + '"'


def render_mermaid(doc: dict, workflow: str | None = None) -> str:
    wf = select(doc, workflow)
    lines = ["flowchart TD", f"  %% workflow {wf['name']} ({doc['version']})"]
    edges: list[str] = []
    styles: dict[str, list[str]] = {"read": [], "write": [], "external": [], "irreversible": []}
    _mermaid_graph(wf["graph"], lines, edges, styles, "  ")
    lines.extend(edges)
    lines.append("  classDef read fill:#eef6ff,stroke:#5b8def")
    lines.append("  classDef write fill:#fff4e5,stroke:#e6a23c")
    lines.append("  classDef external fill:#f3e8ff,stroke:#9b59b6")
    lines.append("  classDef irreversible fill:#ffe9e9,stroke:#d9534f,stroke-width:2px")
    for effect, ids in styles.items():
        if ids:
            lines.append(f"  class {','.join(ids)} {effect}")
    return "\n".join(lines)


def _mermaid_graph(graph: dict, lines: list[str], edges: list[str], styles: dict, pad: str) -> None:
    arrows = {"data": "-->", "order": "-.->", "completion": "==>"}
    for node in graph["nodes"]:
        mid = _mid(node["id"])
        kind = node["kind"]
        if kind == "step":
            call = node["call"]
            target = call["name"] if call["type"] == "capability" else f"{call['type']}.{call['name']}"
            lines.append(f"{pad}{mid}[{_label(node['id'] + ': ' + target)}]")
            styles[node["effect"]].append(mid)
        elif kind == "let":
            lines.append(f"{pad}{mid}([{_label(node['id'] + ' = ' + fmt(node['expr']))}])")
        elif kind == "verify":
            lines.append(f"{pad}{mid}{{{{{_label('verify ' + node['id'])}}}}}")
        else:
            title = {"if": lambda n: "if " + fmt(n["condition"]),
                     "foreach": lambda n: f"for each {n['var']} in {fmt(n['iterable'])}",
                     "parallel": lambda n: "parallel"}[kind](node)
            lines.append(f"{pad}subgraph {mid}[{_label(title)}]")
            if kind == "if":
                lines.append(f"{pad}  direction TB")
                _mermaid_graph(node["then"], lines, edges, styles, pad + "  ")
                if node["else"]["nodes"]:
                    lines.append(f"{pad}  subgraph {mid}_else[{_label('else')}]")
                    _mermaid_graph(node["else"], lines, edges, styles, pad + "    ")
                    lines.append(f"{pad}  end")
            else:
                _mermaid_graph(node["body"], lines, edges, styles, pad + "  ")
            lines.append(f"{pad}end")
        for dep in node["deps"]:
            edges.append(f"  {_mid(dep['node'])} {arrows[dep['kind']]} {mid}")
