"""What the planner model is shown: a compact language reference and the capability catalog.

The catalog is generated from the registry, so the model only ever sees the
capabilities that exist, with their exact argument names and types. The
reference is kept short because small local models have small contexts.
"""
from __future__ import annotations

import json
import re

from .. import types as ty
from ..builtins import BUILTINS
from ..capabilities import Registry

REFERENCE = '''\
AEL is a small language for workflows. A file holds `schema` and `workflow` declarations.

workflow NAME {
  description: "what it does"
  input { directory: Path  limit: Int = 10  note: String? }     // name: Type [= default]; T? is optional
  permissions { filesystem.read: [input.directory]  filesystem.write: ["out"] }
  ...statements...
  output { report = saved.path  count = len(files) }
}

Statements:
- step NAME { use CAPABILITY  arg: expr  arg2: expr }   calls one capability; NAME is bound to its result.
  Optional in a step: `retry: 3`, `timeout: 30s`, `on_failure: continue`, `after: [other_step]`,
  `verify { expect BOOL_EXPR, "message" }`.
- let NAME = expr                      a pure value.
- if COND { ... } else { ... }         a step inside a branch is `T?` (optional) after the branch.
- for each X in LIST limit N { ... }   a step inside the loop is `List<T>` after the loop; always give a limit.
  Add `parallel 4` after the limit to run iterations concurrently.
- parallel { step a {..} step b {..} } independent steps; they cannot refer to each other.
- verify NAME { expect BOOL_EXPR, "message" }

Expressions: literals ("text", 42, 2.5, true, null, 30s), names, `a.b`, `a[0]`, `f(x)`, `[a, b]`, `{ k: v }`,
operators `+ - * / % == != < > <= >= and or not in`, and string interpolation "file ${f.name}".
Field access on a list projects: if `docs` is List<Document>, `docs.content` is List<String>.
Use `default(x, fallback)` to turn `T?` into `T`.

Rules:
- Names are bound top to bottom and must be unique. `input`, `config`, `result` are reserved names.
- Inputs are read as `input.NAME`, never as a bare NAME. Outputs cannot be read.
- `permissions` grants scopes, not capabilities. A capability marked `needs SCOPE` below must be granted that
  scope on the resources it uses (input values or string literals; a directory grant covers everything below
  it). Capabilities without `needs` require no permission and must not be listed.
- A path is not a file's content: read it first (document.extract_text or filesystem.read), then use `.content`.
- A step's result is used directly: `exists_step` is a Bool, `files` is a List<File>. There are no
  comprehensions; `files.path` is already the list of paths.
- A capability whose output is the schema (data.extract) takes `schema: SchemaName`; declare the schema:
  schema Invoice { vendor: String "who issued it"  total: Float  currency: String = "USD" }
- Only the capabilities and builtins listed below exist. Use their exact argument names.

Example:
workflow summarize_folder {
  input { directory: Path  report: Path = "out/summary.md" }
  permissions { filesystem.read: [input.directory]  filesystem.write: [input.report] }
  step files { use filesystem.scan  path: input.directory  verify { expect len(files) > 0, "no files" } }
  for each file in files limit 50 {
    step text { use document.extract_text  path: file.path }
    step summary { use llm.generate  prompt: "Summarize in two sentences:\\n${text.content}"  max_tokens: 200 }
  }
  step saved { use filesystem.write  path: input.report  content: join(summary.text, "\\n\\n") }
  output { report = saved.path  count = len(files) }
}
'''

SYSTEM = '''\
You write AEL workflows. Reply with exactly one complete AEL file in a ```ael code block and nothing else.
Keep it minimal: only the inputs, permissions and steps the task needs. Prefer inputs over hard-coded paths.

''' + REFERENCE


def _param(p) -> str:
    text = f"{p.name}: {p.type_text}"
    if not p.required and p.default is not None:
        text += f" = {json.dumps(p.default)}"
    return text


def catalog(registry: Registry, include: list[str] | None = None) -> str:
    """One line per capability, then the record types they use."""
    lines, records = [], set()
    for name in registry.names():
        if include is not None and name not in include:
            continue
        spec = registry.resolve(name)
        params = ", ".join(_param(p) for p in spec.inputs.values())
        out = f"<the schema passed as {spec.output_from_arg}>" if spec.output_from_arg else spec.output_text
        notes = [spec.effect]
        for perm in spec.permissions:
            notes.append(f"needs {perm.scope}" + (f" on {perm.target}" if perm.target else ""))
        lines.append(f"- {name}({params}) -> {out}  [{'; '.join(notes)}] {spec.description}")
        if not spec.output_from_arg:
            records.update(_records(spec.output))
        for p in spec.inputs.values():
            records.update(_records(p.type))
    for rec in sorted(records):
        fields = ", ".join(f"{k}: {t}" for k, t in registry.records[rec].fields)
        lines.append(f"  record {rec} {{ {fields} }}")
    return "\n".join(lines)


def _records(t: ty.Type) -> set[str]:
    if isinstance(t, ty.Record):
        found = {t.name} if t.name else set()
        for _, ft in t.fields:
            found |= _records(ft)
        return found
    if isinstance(t, ty.ListT):
        return _records(t.elem)
    if isinstance(t, ty.MapT):
        return _records(t.value)
    if isinstance(t, ty.Opt):
        return _records(t.inner)
    return set()


def builtins_line() -> str:
    return "Builtins: " + "; ".join(b.signature for b in BUILTINS.values())


def system_prompt(registry: Registry) -> str:
    scopes = ", ".join(sorted(registry.scopes()))
    return (f"{SYSTEM}\nPermission scopes (the only valid keys in `permissions`): {scopes}\n\n"
            f"Capabilities:\n{catalog(registry)}\n\n{builtins_line()}\n")


def task_prompt(task: str, policy_hint: str | None = None) -> str:
    text = f"Task: {task.strip()}"
    if policy_hint:
        text += f"\n\nThe operator's policy grants: {policy_hint}. Stay within it."
    return text


def repair_prompt(errors: list[dict], source: str = "") -> str:
    """The errors, each with the line it is on (models are bad at counting lines)."""
    src_lines = source.splitlines()
    lines = ["That file does not compile. Errors:"]
    for e in errors[:12]:
        hint = f"\n  hint: {e['hint']}" if e.get("hint") else ""
        at = ""
        if 1 <= (e.get("line") or 0) <= len(src_lines):
            at = f"\n  at: {src_lines[e['line'] - 1].strip()}"
        lines.append(f"- line {e['line']}: {e['code']} {e['message']}{at}{hint}")
    if len(errors) > 12:
        lines.append(f"- ... and {len(errors) - 12} more")
    lines.append("Reply with the whole corrected file in a ```ael code block.")
    return "\n".join(lines)


FENCE = re.compile(r"```[ \t]*(?:ael)?[ \t]*\n(.*?)```", re.S)


def extract_source(reply: str) -> str:
    """The AEL file in a reply: the first fenced block, else the reply itself, minus a trailing fence."""
    match = FENCE.search(reply)
    if match:
        return match.group(1).strip() + "\n"
    text = reply.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    return text.strip() + "\n"
