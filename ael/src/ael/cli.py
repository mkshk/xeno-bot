"""Command-line interface.

Implemented now:  ael check FILE     (syntax only)
                  ael ast FILE       (dump the parsed AST as JSON)
Later commands (compile, ir, plan, run, capabilities, ...) arrive with the
stages that implement them; see docs/ROADMAP.md.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from pathlib import Path

from . import __version__
from .diagnostics import Diagnostics, render
from .parser import parse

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


def cmd_check(args: argparse.Namespace) -> int:
    source = _read(args.file)
    if source is None:
        return EXIT_USAGE
    module, diags = parse(source)
    _report(diags, source, args.file, args.json)
    if diags.ok and not args.json:
        names = ", ".join(w.name for w in module.workflows) or "no workflows"
        print(f"{args.file}: syntax OK ({names})")
    return EXIT_OK if diags.ok else EXIT_INVALID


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

    check = sub.add_parser("check", help="check a .ael file for syntax errors")
    check.add_argument("file", help="path to a .ael file, or - for stdin")
    check.add_argument("--json", action="store_true", help="print diagnostics as JSON")
    check.set_defaults(func=cmd_check)

    ast = sub.add_parser("ast", help="print the parsed AST as JSON")
    ast.add_argument("file", help="path to a .ael file, or - for stdin")
    ast.set_defaults(func=cmd_ast)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
