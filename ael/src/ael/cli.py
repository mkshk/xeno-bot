"""Command-line interface.

Implemented now:  ael check FILE                 names, types, capabilities, permissions
                  ael ast FILE                   the parsed AST as JSON
                  ael capabilities list|describe the capability contracts
                  ael builtins                   the pure expression functions
                  ael compile FILE [-o OUT]      check and lower to IR JSON (ael-ir/1)
                  ael ir FILE                    the IR on stdout
                  ael plan FILE|IR.json          the execution plan: stages, effects, permissions
                  ael visualize FILE|IR.json     a Mermaid flowchart
                  ael run FILE|IR.json           execute a workflow under the policy (ael.toml / --policy)
                  ael policy                     show the policy that `ael run` would use
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

from . import __version__
from .builtins import BUILTINS, SPECIAL_FORMS
from .capabilities import ManifestError, Registry
from .checker import Checker
from .diagnostics import Diagnostics, render
from .ir import lower, validate
from .parser import parse
from .plan import render_mermaid, render_plan

EXIT_OK, EXIT_INVALID, EXIT_USAGE = 0, 1, 2


def _read(path: str) -> str | None:
    try:
        return sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"ael: cannot read {path}: {exc.strerror}", file=sys.stderr)
        return None


def _report(diags: Diagnostics, source: str, filename: str, as_json: bool) -> None:
    items = diags.sorted()
    if as_json:
        print(json.dumps({"ok": diags.ok, "diagnostics": [d.to_dict() for d in items]}, indent=2))
    elif items:
        print(render(items, source, filename), file=sys.stderr)


def _to_jsonable(node: object) -> object:
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        out: dict[str, object] = {"node": type(node).__name__}
        for f in dataclasses.fields(node):
            value = getattr(node, f.name)
            if f.name == "span":
                out["span"] = [value.line, value.col, value.end_line, value.end_col]
            else:
                out[f.name] = _to_jsonable(value)
        return out
    if isinstance(node, (list, tuple)):
        return [_to_jsonable(v) for v in node]
    if isinstance(node, dict):
        return {k: _to_jsonable(v) for k, v in node.items()}
    return node


def _registry(args: argparse.Namespace) -> Registry | None:
    try:
        return Registry.default(getattr(args, "manifest", None) or [])
    except ManifestError as exc:
        print(f"ael: bad capability manifest: {exc}", file=sys.stderr)
        return None


def cmd_check(args: argparse.Namespace) -> int:
    source = _read(args.file)
    if source is None:
        return EXIT_USAGE
    module, diags = parse(source)
    what = "syntax OK"
    if diags.ok and not args.syntax_only:
        registry = _registry(args)
        if registry is None:
            return EXIT_USAGE
        Checker(module, registry, diags).check()
        what = "OK"
    _report(diags, source, args.file, args.json)
    if diags.ok and not args.json:
        names = ", ".join(w.name for w in module.workflows) or "no workflows"
        warn = f", {len(diags.warnings)} warning(s)" if diags.warnings else ""
        print(f"{args.file}: {what} ({names}){warn}")
    return EXIT_OK if diags.ok else EXIT_INVALID


def _compile(args: argparse.Namespace) -> dict | None:
    """Source or IR file -> validated IR document; diagnostics go to stderr."""
    source = _read(args.file)
    if source is None:
        return None
    if args.file.endswith(".json"):
        try:
            doc = json.loads(source)
        except json.JSONDecodeError as exc:
            print(f"ael: {args.file} is not valid JSON: {exc.msg} (line {exc.lineno})", file=sys.stderr)
            return None
        problems = validate(doc)
        if problems:
            print(f"ael: {args.file} is not a valid IR document:", file=sys.stderr)
            for p in problems:
                print(f"  {p}", file=sys.stderr)
            return None
        return doc
    module, diags = parse(source)
    if diags.ok:
        registry = _registry(args)
        if registry is None:
            return None
        result = Checker(module, registry, diags).check()
    if not diags.ok:
        _report(diags, source, args.file, as_json=False)
        return None
    if diags.warnings:
        _report(diags, source, args.file, as_json=False)
    return lower(result, source, args.file)


def cmd_compile(args: argparse.Namespace) -> int:
    doc = _compile(args)
    if doc is None:
        return EXIT_INVALID
    text = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
    if getattr(args, "output", None):
        Path(args.output).write_text(text, encoding="utf-8")
        names = ", ".join(doc["workflows"])
        print(f"{args.file}: compiled {names} -> {args.output}")
    else:
        sys.stdout.write(text)
    return EXIT_OK


def cmd_plan(args: argparse.Namespace) -> int:
    doc = _compile(args)
    if doc is None:
        return EXIT_INVALID
    try:
        text = render_mermaid(doc, args.workflow) if args.command == "visualize" else render_plan(doc, args.workflow)
    except KeyError as exc:
        print(f"ael: {exc.args[0]}", file=sys.stderr)
        return EXIT_USAGE
    if getattr(args, "output", None):
        Path(args.output).write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return EXIT_OK


def _pick_workflow(doc: dict, wanted: str | None) -> str | None:
    names = list(doc["workflows"])
    if wanted:
        if wanted in names:
            return wanted
        print(f"ael: no workflow named {wanted!r}; this file has: {', '.join(names)}", file=sys.stderr)
        return None
    if len(names) == 1:
        return names[0]
    print(f"ael: this file has several workflows ({', '.join(names)}); choose one with --workflow", file=sys.stderr)
    return None


def _gather_inputs(args: argparse.Namespace, wf: dict) -> dict | None:
    from .runtime.values import coerce_text

    inputs: dict = {}
    if args.inputs:
        try:
            loaded = json.loads(Path(args.inputs).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"ael: cannot read inputs from {args.inputs}: {exc}", file=sys.stderr)
            return None
        if not isinstance(loaded, dict):
            print(f"ael: {args.inputs} must hold a JSON object of inputs", file=sys.stderr)
            return None
        inputs.update(loaded)
    for item in args.input or []:
        key, sep, text = item.partition("=")
        if not sep:
            print(f"ael: --input expects name=value, got {item!r}", file=sys.stderr)
            return None
        spec = wf["inputs"].get(key)
        if spec is None:
            print(f"ael: workflow {wf['name']} has no input {key!r}; it takes: {', '.join(wf['inputs']) or 'none'}",
                  file=sys.stderr)
            return None
        try:
            inputs[key] = coerce_text(text, spec["type"])
        except ValueError as exc:
            print(f"ael: input {key}: {exc}", file=sys.stderr)
            return None
    return inputs


def _progress(event: dict) -> None:
    kind, node = event["event"], event.get("node", "")
    t = f"{event['t_ms']:>8.1f}ms"
    if kind == "node_started" and event.get("kind") == "step":
        print(f"{t}  start  {node}  ({event.get('call')})", file=sys.stderr)
    elif kind == "node_succeeded":
        leaf = node.rsplit("/", 1)[-1]
        if event.get("duration_ms") is not None and "#" not in leaf:
            print(f"{t}  ok     {node}  {event['duration_ms']} ms", file=sys.stderr)
    elif kind == "node_retry":
        err = event["error"]
        print(f"{t}  retry  {node}  attempt {event['attempt']} failed ({err['type']}: {err['message']}); "
              f"waiting {event['delay_ms']} ms", file=sys.stderr)
    elif kind == "node_failed":
        err = event["error"]
        tail = "  (continuing: on_failure: continue)" if event.get("continued") else ""
        print(f"{t}  FAIL   {node}  {err['type']}: {err['message']}{tail}", file=sys.stderr)
    elif kind == "node_skipped" and "/" not in node:
        print(f"{t}  skip   {node}", file=sys.stderr)


def _policy(args: argparse.Namespace):
    from .policy import Policy, PolicyError

    try:
        return Policy.load(args.policy) if args.policy else Policy.find(".")
    except PolicyError as exc:
        print(f"ael: {exc}", file=sys.stderr)
        return None


def _approver(args: argparse.Namespace):
    if args.yes:
        return lambda request: True
    if not sys.stdin.isatty():
        return None  # nobody to ask: deny

    async def ask(request: dict) -> bool:
        import asyncio

        print(f"\napproval needed: {request['node']} wants to run {request['capability']} ({request['effect']})",
              file=sys.stderr)
        for k, v in request["args"].items():
            print(f"    {k}: {v}", file=sys.stderr)
        answer = await asyncio.to_thread(input, "approve? [y/N] ")
        return answer.strip().lower() in ("y", "yes")

    return ask


def cmd_policy(args: argparse.Namespace) -> int:
    policy = _policy(args)
    if policy is None:
        return EXIT_USAGE
    print(policy.describe())
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    import asyncio

    from .runtime import BindingError, Bindings, MockProvider, RunOptions, Runtime

    doc = _compile(args)
    if doc is None:
        return EXIT_INVALID
    name = _pick_workflow(doc, args.workflow)
    if name is None:
        return EXIT_USAGE
    inputs = _gather_inputs(args, doc["workflows"][name])
    if inputs is None:
        return EXIT_USAGE
    bindings = Bindings()
    try:
        bindings.bind_contracts(doc["capabilities"])
        for mock_path in args.mock or []:
            MockProvider(json.loads(Path(mock_path).read_text(encoding="utf-8"))).bind_into(bindings)
    except (OSError, json.JSONDecodeError, BindingError) as exc:
        print(f"ael: {exc}", file=sys.stderr)
        return EXIT_USAGE
    policy = _policy(args)
    if policy is None:
        return EXIT_USAGE
    quiet = args.quiet or args.json
    options = RunOptions(max_workers=args.max_workers or policy.max_workers,
                         timeout_ms=args.timeout_ms or policy.timeout_ms, max_iterations=policy.max_iterations,
                         resources=policy.resources, policy=policy, approver=_approver(args),
                         on_event=None if quiet else _progress)
    result = asyncio.run(Runtime(doc, bindings, options).run(name, inputs))
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, default=str))
    elif result.ok:
        print(json.dumps(result.outputs, indent=2, ensure_ascii=False, default=str))
    if not result.ok and not args.json:
        err = result.error or {}
        where = f" at {err['step']}" if err.get("step") else ""
        print(f"ael: run {result.status}{where}: {err.get('type')}: {err.get('message')}", file=sys.stderr)
        if err.get("type") == "ImplementationMissing":
            print("  bind an implementation or pass --mock FILE (see examples/mocks/)", file=sys.stderr)
        elif err.get("type") == "ApprovalDenied":
            print("  answer the prompt in a terminal, or pass --yes to approve every effect the policy guards",
                  file=sys.stderr)
        elif err.get("type") == "PermissionDenied":
            print(f"  {policy.source and 'policy: ' + policy.source or 'no policy file: create ael.toml or pass --policy'}"
                  "; `ael policy` shows what is granted", file=sys.stderr)
    return {"succeeded": EXIT_OK, "cancelled": 130}.get(result.status, EXIT_INVALID)


def cmd_capabilities(args: argparse.Namespace) -> int:
    registry = _registry(args)
    if registry is None:
        return EXIT_USAGE
    if args.action == "list":
        specs = registry.all()
        if args.json:
            print(json.dumps([s.to_dict() for s in specs], indent=2))
            return EXIT_OK
        width = max((len(s.ref) for s in specs), default=10)
        for s in specs:
            scopes = ",".join(sorted({p.scope for p in s.permissions})) or "-"
            print(f"{s.ref:<{width}}  {s.effect:<12} {scopes:<34} {s.description}")
        print(f"\n{len(specs)} capabilities. Contracts only: implementations arrive with the runtime (see docs/ROADMAP.md).")
        return EXIT_OK
    if not args.name:
        print("ael: capabilities describe needs a NAME, e.g. filesystem.scan or filesystem.scan@1", file=sys.stderr)
        return EXIT_USAGE
    name, _, pin = args.name.partition("@")
    spec = registry.resolve(name, pin or None)
    if spec is None:
        import difflib

        close = difflib.get_close_matches(name, registry.names(), n=1)
        print(f"ael: unknown capability {args.name}" + (f" (did you mean {close[0]}?)" if close else ""), file=sys.stderr)
        return EXIT_INVALID
    d = spec.to_dict()
    if args.json:
        print(json.dumps(d, indent=2))
        return EXIT_OK
    print(f"{spec.ref}  ({spec.effect}{', idempotent' if spec.idempotent else ''})")
    if spec.description:
        print(f"  {spec.description}")
    print("  input:")
    for p in spec.inputs.values():
        default = "" if p.required else f" = {json.dumps(p.default)}" if p.default is not None else " (optional)"
        desc = f"    # {p.description}" if p.description else ""
        print(f"    {p.name}: {p.type_text}{default}{desc}")
    print(f"  output: {spec.output_text}")
    if spec.permissions:
        print("  permissions: " + ", ".join(p.scope + (f" (on {p.target})" if p.target else "") for p in spec.permissions))
    if spec.timeout_ms is not None:
        print(f"  timeout: {spec.timeout_ms} ms")
    if spec.resources:
        print(f"  resources: {', '.join(spec.resources)}")
    return EXIT_OK


def cmd_builtins(args: argparse.Namespace) -> int:
    for b in BUILTINS.values():
        print(f"{b.signature:<52} {b.doc}")
    for sig in SPECIAL_FORMS.values():
        print(sig)
    return EXIT_OK


def cmd_ast(args: argparse.Namespace) -> int:
    source = _read(args.file)
    if source is None:
        return EXIT_USAGE
    module, diags = parse(source)
    if not diags.ok:
        _report(diags, source, args.file, as_json=False)
        return EXIT_INVALID
    print(json.dumps(_to_jsonable(module), indent=2))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ael", description="AEL: Agent Execution Language")
    p.add_argument("--version", action="version", version=f"ael {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    check_p = sub.add_parser("check", help="check a .ael file: syntax, names, types, capabilities, permissions")
    check_p.add_argument("file", help="path to a .ael file, or - for stdin")
    check_p.add_argument("--json", action="store_true", help="print diagnostics as JSON")
    check_p.add_argument("--syntax-only", action="store_true", help="stop after parsing")
    check_p.add_argument("--manifest", action="append", metavar="PATH",
                         help="extra capability manifest file or directory (repeatable)")
    check_p.set_defaults(func=cmd_check)

    caps = sub.add_parser("capabilities", help="list or describe capability contracts")
    caps.add_argument("action", choices=["list", "describe"])
    caps.add_argument("name", nargs="?", help="capability for describe, e.g. filesystem.scan@1")
    caps.add_argument("--json", action="store_true")
    caps.add_argument("--manifest", action="append", metavar="PATH")
    caps.set_defaults(func=cmd_capabilities)

    builtins_p = sub.add_parser("builtins", help="list the functions usable in expressions")
    builtins_p.set_defaults(func=cmd_builtins)

    for name, func, help_text in (
        ("compile", cmd_compile, "check and lower a .ael file to IR JSON"),
        ("ir", cmd_compile, "print the IR JSON of a .ael file"),
        ("plan", cmd_plan, "show the execution plan of a .ael file or IR document"),
        ("visualize", cmd_plan, "print a Mermaid flowchart of a .ael file or IR document"),
    ):
        p_cmd = sub.add_parser(name, help=help_text)
        p_cmd.add_argument("file", help="a .ael file (or, for plan/visualize, an IR .json file); - for stdin")
        p_cmd.add_argument("--manifest", action="append", metavar="PATH")
        if name in ("compile", "visualize", "plan"):
            p_cmd.add_argument("-o", "--output", metavar="PATH", help="write to a file instead of stdout")
        if name in ("plan", "visualize"):
            p_cmd.add_argument("--workflow", help="which workflow, when the file has several")
        p_cmd.set_defaults(func=func)

    run_p = sub.add_parser("run", help="execute a workflow")
    run_p.add_argument("file", help="a .ael file or a compiled IR .json file")
    run_p.add_argument("--workflow", help="which workflow, when the file has several")
    run_p.add_argument("--input", "-i", action="append", metavar="NAME=VALUE", help="an input (repeatable)")
    run_p.add_argument("--inputs", metavar="FILE", help="a JSON object of inputs")
    run_p.add_argument("--mock", action="append", metavar="FILE", help="mock capability results (repeatable)")
    run_p.add_argument("--manifest", action="append", metavar="PATH")
    run_p.add_argument("--policy", metavar="FILE", help="the policy to run under (default: ./ael.toml, else deny)")
    run_p.add_argument("--yes", action="store_true", help="approve every effect the policy marks for approval")
    run_p.add_argument("--max-workers", type=int, default=None, help="concurrent capability calls (default: policy)")
    run_p.add_argument("--timeout-ms", type=int, default=None, help="time limit for the whole run")
    run_p.add_argument("--json", action="store_true", help="print the full run record as JSON")
    run_p.add_argument("--quiet", "-q", action="store_true", help="no progress output")
    run_p.set_defaults(func=cmd_run)

    policy_p = sub.add_parser("policy", help="show the policy `ael run` would use")
    policy_p.add_argument("--policy", metavar="FILE")
    policy_p.set_defaults(func=cmd_policy)

    ast = sub.add_parser("ast", help="print the parsed AST as JSON")
    ast.add_argument("file", help="path to a .ael file, or - for stdin")
    ast.set_defaults(func=cmd_ast)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
