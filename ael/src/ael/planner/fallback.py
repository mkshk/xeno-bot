"""The planner's fallback: a workflow as JSON, constrained by a JSON Schema, rendered to AEL source.

The Ollama in this stack ignores GBNF grammars but enforces a JSON Schema
passed as `format` (see ROADMAP.md, "Research"). When free-form source keeps
failing to compile, the planner asks for this outline instead. The JSON
structure is then guaranteed: braces, keywords and statement order come from
the renderer. Only names, types and expressions come from the model.

The outline covers a subset of AEL: inputs, schemas, permissions, steps and
lets, each optionally inside one `for each` and/or one `if`, and outputs. The
rendered source goes through the same checker as anything else, so it gains no
trust from having been rendered.
"""
from __future__ import annotations

import json
import re

NAME = {"type": "string", "pattern": "^[A-Za-z_][A-Za-z0-9_]*$"}
EXPR = {"type": "string", "description": "an AEL expression"}

SCHEMA = {
    "type": "object",
    "properties": {
        "name": NAME,
        "description": {"type": "string"},
        "schemas": {"type": "array", "items": {
            "type": "object",
            "properties": {"name": NAME, "fields": {"type": "array", "items": {
                "type": "object",
                "properties": {"name": NAME, "type": {"type": "string"}, "description": {"type": "string"}},
                "required": ["name", "type"], "additionalProperties": False}}},
            "required": ["name", "fields"], "additionalProperties": False}},
        "inputs": {"type": "array", "items": {
            "type": "object",
            "properties": {"name": NAME, "type": {"type": "string", "description": "e.g. Path, Int, List<String>, String?"},
                           "default": EXPR},
            "required": ["name", "type"], "additionalProperties": False}},
        "permissions": {"type": "array", "items": {
            "type": "object",
            "properties": {"scope": {"type": "string", "description": "e.g. filesystem.read"},
                           "resources": {"type": "array", "items": EXPR}},
            "required": ["scope", "resources"], "additionalProperties": False}},
        "statements": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["step", "let"]},
                "name": NAME,
                "capability": {"type": "string", "description": "for a step, e.g. filesystem.scan"},
                "args": {"type": "array", "items": {
                    "type": "object", "properties": {"name": NAME, "value": EXPR},
                    "required": ["name", "value"], "additionalProperties": False}},
                "value": {**EXPR, "description": "for a let"},
                "for_each": {"type": "object", "properties": {"var": NAME, "in": EXPR, "limit": {"type": "integer"}},
                             "required": ["var", "in", "limit"], "additionalProperties": False},
                "when": {**EXPR, "description": "run only if this Bool expression is true"},
                "on_failure": {"type": "string", "enum": ["fail", "continue"]},
                "retry": {"type": "integer"},
                "expect": {"type": "array", "items": {
                    "type": "object", "properties": {"expr": EXPR, "message": {"type": "string"}},
                    "required": ["expr"], "additionalProperties": False}},
            },
            "required": ["kind", "name"], "additionalProperties": False}},
        "outputs": {"type": "array", "items": {
            "type": "object", "properties": {"name": NAME, "value": EXPR},
            "required": ["name", "value"], "additionalProperties": False}},
    },
    "required": ["name", "inputs", "permissions", "statements", "outputs"],
    "additionalProperties": False,
}

SYSTEM_SUFFIX = '''
Instead of AEL source, reply with a JSON outline of the workflow, following the JSON Schema you are given.
Statements run top to bottom. A statement with `for_each` runs once per item (inside, `var` names the item;
after it, the step's name is a list of results). A statement with `when` runs only if the condition holds.
Values are AEL expressions written as JSON strings: "input.directory", "len(files) > 0", "file.path".
Plain text that is not an expression is used as a string literal, so "out/report.md" and
"Summarize:\\n${text.content}" both work.
'''

TYPE_TEXT = re.compile(r"^[A-Za-z_][A-Za-z0-9_<>, ?]*$")


def _q(text: str) -> str:
    return json.dumps(text, ensure_ascii=False).replace("$", "\\$")


def _expr(value, known: frozenset = frozenset()) -> str:
    """An AEL expression for a value. Models often give plain text where an expression is expected
    (`out/report.md`, `*`, a multi-line prompt): anything that is not exactly one expression over names the
    outline defines is quoted as a string. `${...}` inside it still interpolates."""
    from ..parser import parses_as_expression

    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return json.dumps(value)
    text = str(value).strip()
    if text and parses_as_expression(text) and _roots_known(text, known):
        return text
    return json.dumps(text, ensure_ascii=False)


def _roots_known(text: str, known: frozenset) -> bool:
    """Every name the expression starts from (not after a dot, not a function call) is defined."""
    from ..lexer import T, tokenize

    toks = tokenize(text)
    for i, tok in enumerate(toks):
        if tok.kind is not T.IDENT:
            continue
        after_dot = i > 0 and toks[i - 1].text == "."
        is_call = i + 1 < len(toks) and toks[i + 1].text == "("
        is_key = i + 1 < len(toks) and toks[i + 1].kind is T.COLON  # a map key: { k: v }
        if not (after_dot or is_call or is_key) and tok.text not in known:
            return False
    return True


def _type(text: str) -> str:
    text = str(text).strip()
    return text if TYPE_TEXT.match(text) else "Any"


def render(outline: dict) -> str:
    """AEL source for an outline. Never fails: what the model got wrong is left for the checker to report."""
    known = frozenset({"input", "config"}
                       | {st.get("name", "") for st in outline.get("statements") or []}
                       | {(st.get("for_each") or {}).get("var", "") for st in outline.get("statements") or []}
                       | {sc.get("name", "") for sc in outline.get("schemas") or []})
    out: list[str] = []
    for schema in outline.get("schemas") or []:
        fields = []
        for f in schema.get("fields") or []:
            desc = f" {_q(f['description'])}" if f.get("description") else ""
            fields.append(f"  {f['name']}: {_type(f.get('type', 'Any'))}{desc}")
        out += [f"schema {schema['name']} {{", *fields, "}", ""]
    out.append(f"workflow {outline.get('name') or 'drafted'} {{")
    if outline.get("description"):
        out.append(f"  description: {_q(outline['description'])}")
    inputs = outline.get("inputs") or []
    if inputs:
        out.append("  input {")
        for i in inputs:
            default = f" = {_expr(i['default'], known)}" if i.get("default") not in (None, "") else ""
            out.append(f"    {i['name']}: {_type(i.get('type', 'Any'))}{default}")
        out.append("  }")
    perms = outline.get("permissions") or []
    if perms:
        grants = "  ".join(f"{p['scope']}: [{', '.join(_expr(r, known) for r in p.get('resources') or [])}]"
                           for p in perms)
        out.append(f"  permissions {{ {grants} }}")
    for st in outline.get("statements") or []:
        out.extend(_statement(st, known))
    outputs = outline.get("outputs") or []
    if outputs:
        out.append("  output {")
        out.extend(f"    {o['name']} = {_expr(o['value'], known)}" for o in outputs)
        out.append("  }")
    out.append("}")
    return "\n".join(out) + "\n"


def _statement(st: dict, known: frozenset) -> list[str]:
    if st.get("kind") == "let":
        body = [f"let {st['name']} = {_expr(st.get('value') or 'null', known)}"]
    else:
        lines = [f"step {st['name']} {{", f"  use {st.get('capability') or 'missing.capability'}"]
        lines += [f"  {a['name']}: {_expr(a['value'], known)}" for a in st.get("args") or []]
        if st.get("retry"):
            lines.append(f"  retry: {int(st['retry'])}")
        if st.get("on_failure") == "continue":
            lines.append("  on_failure: continue")
        expects = st.get("expect") or []
        if expects:
            lines.append("  verify {")
            for e in expects:
                msg = f", {_q(e['message'])}" if e.get("message") else ""
                lines.append(f"    expect {_expr(e['expr'], known)}{msg}")
            lines.append("  }")
        lines.append("}")
        body = lines
    if st.get("for_each"):
        fe = st["for_each"]
        body = [f"for each {fe['var']} in {_expr(fe['in'], known)} limit {int(fe.get('limit') or 100)} {{",
                *[f"  {b}" for b in body], "}"]
    if st.get("when"):
        body = [f"if {_expr(st['when'], known)} {{", *[f"  {b}" for b in body], "}"]
    return [f"  {b}" for b in body]
