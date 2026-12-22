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
                  ael mcp sync|list [SERVER]     MCP servers' tools as capability contracts
                  ael watch DIR FILE --file-input NAME   run a workflow for each new or changed file
                  ael models [--check]           the model roles in the policy (and whether servers have them)
                  ael draft "TASK" [-o FILE]     a local model writes the workflow; checked and repaired
                  ael eval                       the planner eval set: how often drafts compile, fit and run
                  ael runs                       stored runs, newest first
                  ael inspect RUN                one stored run: nodes, approvals, events
                  ael approve RUN [NODE]         approve (or --deny) a pending approval
                  ael resume RUN                 continue a failed, cancelled or waiting run
                  ael replay RUN                 re-run from checkpoints only, calling nothing

Runs are stored in $AEL_STORE or --store (default sqlite:///.ael/runs.sqlite3).
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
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

EXIT_OK, EXIT_INVALID, EXIT_USAGE, EXIT_WAITING = 0, 1, 2, 3
DEFAULT_STORE = "sqlite:///.ael/runs.sqlite3"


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


def _mcp_manifests(args: argparse.Namespace) -> list[str]:
    """Synced manifests (`ael mcp sync`) of the MCP servers the policy configures; others are ignored."""
    from .mcp import manifest_dir
    from .policy import Policy, PolicyError

    try:
        policy = Policy.load(args.policy) if getattr(args, "policy", None) else Policy.find(".")
    except PolicyError:
        return []  # commands that need the policy report the problem themselves
    folder = manifest_dir(policy.base or ".")
    return [str(folder / f"{name}.json") for name in policy.mcp.servers if (folder / f"{name}.json").is_file()]


def _registry(args: argparse.Namespace) -> Registry | None:
    try:
        return Registry.default((getattr(args, "manifest", None) or []) + _mcp_manifests(args))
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
    if kind == "run_started" and (event.get("mode") != "run" or event.get("execution", 1) > 1):
        print(f"{t}  {event['mode']}  run {event['run_id']} (execution {event['execution']})", file=sys.stderr)
    elif kind == "node_started" and event.get("kind") == "step":
        print(f"{t}  start  {node}  ({event.get('call')})", file=sys.stderr)
    elif kind == "node_succeeded" and event.get("restored"):
        if "#" not in node.rsplit("/", 1)[-1]:
            print(f"{t}  saved  {node}  (from checkpoint)", file=sys.stderr)
    elif kind == "approval_pending":
        print(f"{t}  wait   {node}  (approval pending)", file=sys.stderr)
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
        agent_tool = re.fullmatch(r"tool\d+", node.rsplit("/", 1)[-1]) is not None and "/" in node
        tail = "  (reported to the agent)" if agent_tool else (
            "  (continuing: on_failure: continue)" if event.get("continued") else "")
        print(f"{t}  FAIL   {node}  {err['type']}: {err['message']}{tail}", file=sys.stderr)
    elif kind == "agent_turn":
        what = f"call {event['tool']}" if event.get("tool") else event["action"]
        if event.get("problem"):
            what = f"reply rejected: {event['problem']}"
        print(f"{t}  agent  {node}  turn {event['turn']}: {what}  ({event['tokens']} tokens so far)", file=sys.stderr)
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


def _store(args: argparse.Namespace, create: bool = True):
    from .store import StoreError, open_store

    url = getattr(args, "store", None) or os.environ.get("AEL_STORE") or DEFAULT_STORE
    path = url[len("sqlite:///"):] if url.startswith("sqlite:///") else url
    if not create and "://" not in path and not Path(path).exists():
        print(f"ael: no run store at {path} (set --store or AEL_STORE)", file=sys.stderr)
        return None
    try:
        return open_store(url)
    except (StoreError, OSError) as exc:
        print(f"ael: cannot open the run store: {exc}", file=sys.stderr)
        return None
    except Exception as exc:  # a driver error, e.g. a refused Postgres connection
        print(f"ael: cannot open the run store: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def _bindings(doc: dict, mocks: list[str] | None):
    from .runtime import BindingError, Bindings, MockProvider

    bindings = Bindings()
    try:
        bindings.bind_contracts(doc["capabilities"])
        for mock_path in mocks or []:
            MockProvider(json.loads(Path(mock_path).read_text(encoding="utf-8"))).bind_into(bindings)
    except (OSError, json.JSONDecodeError, BindingError) as exc:
        print(f"ael: {exc}", file=sys.stderr)
        return None
    return bindings


def _report_result(result, policy, as_json: bool, stored: bool) -> int:
    if as_json:
        print(json.dumps(result.to_dict(), indent=2, default=str))
    elif result.ok:
        print(json.dumps(result.outputs, indent=2, ensure_ascii=False, default=str))
    if result.status == "waiting":
        if not as_json:
            print(f"ael: run {result.run_id} is waiting for approval of {', '.join(result.pending_approvals)}",
                  file=sys.stderr)
            print(f"  review: ael inspect {result.run_id}\n  decide: ael approve {result.run_id} NODE  (or --deny)"
                  f"\n  then:   ael resume {result.run_id}", file=sys.stderr)
        return EXIT_WAITING
    if not result.ok and not as_json:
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
        if stored and result.mode != "replay":
            print(f"  run {result.run_id} is stored: fix the cause, then `ael resume {result.run_id}`",
                  file=sys.stderr)
    return {"succeeded": EXIT_OK, "cancelled": 130}.get(result.status, EXIT_INVALID)


def cmd_models(args: argparse.Namespace) -> int:
    policy = _policy(args)
    if policy is None:
        return EXIT_USAGE
    if policy.models is None:
        print(f"no model roles: {policy.source or 'no policy file'} has no [models] section (see docs/MODELS.md)",
              file=sys.stderr)
        return EXIT_INVALID
    from .models.client import list_models
    from .runtime.errors import CapabilityError

    ok = True
    servers: dict[tuple, list[str] | str] = {}
    for role in policy.models.roles.values():
        line = role.describe()
        if args.check:  # asks for the model list; no model is loaded
            key = (role.provider, role.url)
            if key not in servers:
                try:
                    servers[key] = list_models(role, policy.models.allow_remote)
                except CapabilityError as exc:
                    servers[key] = f"{exc.type}: {exc.message}"
            found = servers[key]
            if isinstance(found, str):
                line += f"\n    unreachable: {found}"
                ok = False
            elif role.model in found or (":" not in role.model and f"{role.model}:latest" in found):
                line += "  [available]"
            else:
                hint = f" (ollama pull {role.model})" if role.provider == "ollama" else ""
                line += f"  [missing{hint}]"
                ok = False
        print(line)
    return EXIT_OK if ok else EXIT_INVALID


def cmd_watch(args: argparse.Namespace) -> int:
    """Run a workflow for every new or changed file in a directory, until interrupted (or once, with --once)."""
    import asyncio
    import time

    from .policy import Policy
    from .runtime import RunOptions, Runtime
    from .watch import Watcher, state_path

    directory = Path(args.directory)
    if not directory.is_dir():
        print(f"ael: {args.directory} is not a directory", file=sys.stderr)
        return EXIT_USAGE
    doc = _compile(args)
    if doc is None:
        return EXIT_INVALID
    name = _pick_workflow(doc, args.workflow)
    if name is None:
        return EXIT_USAGE
    wf = doc["workflows"][name]
    if args.file_input not in wf["inputs"]:
        print(f"ael: workflow {name} has no input {args.file_input!r}; it takes: {', '.join(wf['inputs'])}",
              file=sys.stderr)
        return EXIT_USAGE
    base_inputs = _gather_inputs(argparse.Namespace(inputs=None, input=args.input), wf)
    if base_inputs is None:
        return EXIT_USAGE
    policy = _policy(args)
    if policy is None:
        return EXIT_USAGE
    if not policy.permissions.allows("filesystem.read", str(directory), os.getcwd()):
        print(f"ael: the policy does not grant filesystem.read on {directory} "
              f"({policy.source or 'no policy file'}), so it cannot be watched", file=sys.stderr)
        return EXIT_INVALID
    bindings = _bindings(doc, args.mock)
    store = _store(args)
    if bindings is None or store is None:
        return EXIT_USAGE
    interval = max(0.2, args.interval)
    watcher = Watcher(directory, state_path(Path.cwd(), directory, args.file, name, args.file_input), args.pattern,
                      args.recursive, settle_s=interval)
    print(f"watching {watcher.directory} ({args.pattern}{', recursive' if args.recursive else ''}) for {name}; "
          f"state: {watcher.state_path}", file=sys.stderr)
    failures = 0
    try:
        while True:
            ready = watcher.poll()
            if args.once:  # a second look, so files written just now can settle instead of being skipped
                time.sleep(interval)
                seen = {p for p, _ in ready}
                ready += [(p, fp) for p, fp in watcher.poll() if p not in seen]
            for path, fingerprint in ready:
                options = RunOptions(max_workers=policy.max_workers, timeout_ms=policy.timeout_ms,
                                     max_iterations=policy.max_iterations, resources=policy.resources,
                                     policy=policy, approver=_approver(args), store=store,
                                     on_event=None if args.quiet else _progress)
                inputs = {**base_inputs, args.file_input: str(path)}
                result = asyncio.run(Runtime(doc, bindings, options).run(name, inputs))
                watcher.record(path, fingerprint, result.run_id, result.status)
                failures += result.status == "failed"
                err = result.error or {}
                detail = "" if result.ok else f"  {err.get('type')}: {err.get('message')}"
                print(f"{result.status:<9} {path}  run {result.run_id}{detail}", flush=True)
            if args.once:
                break
            time.sleep(interval)
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
    finally:
        store.close()
    return EXIT_INVALID if failures else EXIT_OK


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp import MCPError, manifest_dir, sync

    policy = _policy(args)
    if policy is None:
        return EXIT_USAGE
    servers = policy.mcp.servers
    if not servers:
        print(f"no MCP servers: {policy.source or 'no policy file'} has no [mcp.servers.NAME] tables "
              "(see docs/MCP.md)", file=sys.stderr)
        return EXIT_INVALID
    names = args.servers or list(servers)
    unknown = [n for n in names if n not in servers]
    if unknown:
        print(f"ael: unknown MCP server {', '.join(unknown)}; configured: {', '.join(servers)}", file=sys.stderr)
        return EXIT_USAGE
    folder = manifest_dir(policy.base or ".")
    ok = True
    for name in names:
        if args.action == "sync":
            try:
                path = sync(servers[name], policy.base or ".")
            except MCPError as exc:
                print(f"{name}: {exc.type}: {exc.message}", file=sys.stderr)
                ok = False
                continue
            caps = json.loads(path.read_text(encoding="utf-8"))["capabilities"]
            print(f"{name}: {len(caps)} tool{'s' if len(caps) != 1 else ''} -> {path}")
            for c in caps:
                print(f"  {c['name']}  [{c['effect']}]")
        else:
            path = folder / f"{name}.json"
            if not path.is_file():
                print(f"{name}: not synced (ael mcp sync {name})")
                continue
            caps = json.loads(path.read_text(encoding="utf-8"))["capabilities"]
            print(f"{name}: {len(caps)} tool{'s' if len(caps) != 1 else ''} ({path})")
            for c in caps:
                print(f"  {c['name']}  [{c['effect']}]  needs mcp.{name}")
    return EXIT_OK if ok else EXIT_INVALID


def cmd_policy(args: argparse.Namespace) -> int:
    policy = _policy(args)
    if policy is None:
        return EXIT_USAGE
    print(policy.describe())
    return EXIT_OK


def cmd_run(args: argparse.Namespace) -> int:
    import asyncio

    from .runtime import RunOptions, Runtime

    doc = _compile(args)
    if doc is None:
        return EXIT_INVALID
    name = _pick_workflow(doc, args.workflow)
    if name is None:
        return EXIT_USAGE
    inputs = _gather_inputs(args, doc["workflows"][name])
    if inputs is None:
        return EXIT_USAGE
    if args.dry_run:
        return _dry_run(doc, name, inputs, args)
    bindings = _bindings(doc, args.mock)
    if bindings is None:
        return EXIT_USAGE
    policy = _policy(args)
    if policy is None:
        return EXIT_USAGE
    store = None
    if not args.no_store:
        store = _store(args)
        if store is None:
            return EXIT_USAGE
    quiet = args.quiet or args.json
    options = RunOptions(max_workers=args.max_workers or policy.max_workers,
                         timeout_ms=args.timeout_ms or policy.timeout_ms, max_iterations=policy.max_iterations,
                         resources=policy.resources, policy=policy, approver=_approver(args),
                         on_event=None if quiet else _progress, store=store)
    try:
        result = asyncio.run(Runtime(doc, bindings, options).run(name, inputs))
    finally:
        if store is not None:
            store.close()
    return _report_result(result, policy, args.json, store is not None)


def _dry_run(doc: dict, name: str, inputs: dict, args: argparse.Namespace) -> int:
    """Run on synthesized results: nothing is read, written or called. Shows that data flows end to end."""
    import asyncio

    from .planner.synth import sample_inputs, synth_bindings
    from .policy import Policy
    from .runtime import RunOptions, Runtime

    wf = doc["workflows"][name]
    filled = {**sample_inputs(wf, doc.get("types", {})), **inputs}
    scopes = {p["scope"] for c in doc["capabilities"].values() for p in c.get("permissions", [])}
    options = RunOptions(policy=Policy.permissive(scopes), dry_run=True, workdir="/nonexistent",
                         on_event=None if args.quiet or args.json else _progress)
    result = asyncio.run(Runtime(doc, synth_bindings(doc), options).run(name, filled))
    if not args.json:
        print("dry run: every capability returned a synthesized sample; nothing was touched", file=sys.stderr)
    return _report_result(result, Policy.permissive(scopes), args.json, False)


def _draft_role(policy, wanted: str | None) -> str | None:
    if policy.models is None:
        print(f"ael: drafting needs a model: {policy.source or 'no policy file'} has no [models] section "
              "(see docs/MODELS.md)", file=sys.stderr)
        return None
    role = wanted or ("planner" if "planner" in policy.models.roles else "default")
    if role not in policy.models.roles:
        print(f"ael: no model role {role!r}; configured: {', '.join(policy.models.roles)}", file=sys.stderr)
        return None
    return role


def cmd_draft(args: argparse.Namespace) -> int:
    from .planner import draft
    from .runtime.errors import CapabilityError

    task = sys.stdin.read() if args.task == "-" else args.task
    if not task.strip():
        print("ael: the task is empty", file=sys.stderr)
        return EXIT_USAGE
    registry, policy = _registry(args), _policy(args)
    if registry is None or policy is None:
        return EXIT_USAGE
    role = _draft_role(policy, args.role)
    if role is None:
        return EXIT_USAGE
    hint = None
    if args.policy_hint and policy.permissions.to_dict():
        hint = "; ".join(f"{k}: {', '.join(v)}" for k, v in policy.permissions.to_dict().items())

    def progress(a) -> None:
        if args.json:
            return
        what = "compiles" if not a.errors else f"{len(a.errors)} error{'s' if len(a.errors) != 1 else ''} (" + \
            ", ".join(sorted({e['code'] for e in a.errors})) + ")"
        label = "draft" if a.round == 0 else f"repair {a.round}"
        print(f"  {a.mode:<7} {label:<9} {what}  {a.seconds}s{'  ' + a.note if a.note else ''}", file=sys.stderr)

    if not args.json:
        print(f"drafting with {policy.models.roles[role].model} (role {role})", file=sys.stderr)
    try:
        result = draft(task, registry, policy.models, role=role, max_repairs=args.repairs,
                       use_fallback=not args.no_fallback, policy_hint=hint, think=True if args.think else None,
                       on_attempt=progress)
    except CapabilityError as exc:
        print(f"ael: {exc.type}: {exc.message}", file=sys.stderr)
        return EXIT_INVALID
    if args.json:
        print(json.dumps(result.to_dict(), indent=2, ensure_ascii=False))
        return EXIT_OK if result.ok else EXIT_INVALID
    if not result.ok:
        from .checker import check_source

        print("ael: no draft compiled; the last attempt:", file=sys.stderr)
        diags = check_source(result.source or "", registry).diagnostics
        print(render(diags.errors, result.source, "draft.ael"), file=sys.stderr)
        return EXIT_INVALID
    for w in result.attempts[-1].warnings:
        print(f"  warning {w['code']} line {w['line']}: {w['message']}", file=sys.stderr)
    if args.output:
        Path(args.output).write_text(result.source, encoding="utf-8")
        print(f"wrote {args.output} (workflow {', '.join(result.workflows)}); review it, then: "
              f"ael plan {args.output} / ael run {args.output} --dry-run / ael run {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(result.source)
    return EXIT_OK


def cmd_eval(args: argparse.Namespace) -> int:
    from .planner.evals import load_tasks, run_eval

    registry, policy = _registry(args), _policy(args)
    if registry is None or policy is None:
        return EXIT_USAGE
    role = _draft_role(policy, args.role)
    if role is None:
        return EXIT_USAGE
    try:
        tasks = load_tasks(args.tasks)
    except (OSError, ValueError, KeyError) as exc:
        print(f"ael: cannot load the eval tasks: {exc}", file=sys.stderr)
        return EXIT_USAGE
    if args.only:
        wanted = set(args.only.split(","))
        tasks = [t for t in tasks if t["id"] in wanted]
        if not tasks:
            print(f"ael: no eval task with id {args.only}", file=sys.stderr)
            return EXIT_USAGE

    def show(r) -> None:
        if args.json:
            return
        mark = "PASS" if r.passed else "FAIL"
        why = r.error or ("" if r.passed else "does not compile" if not r.compiled else
                          f"missing {', '.join(r.missing)}" if r.missing else
                          f"uses {', '.join(r.forbidden)}" if r.forbidden else f"dry run: {r.dry_run_error}")
        print(f"{mark}  {r.id:<20} attempts {r.attempts}{' (outline)' if r.used_fallback else '':<10} "
              f"{r.seconds:>6}s  {why}", file=sys.stderr)

    if not args.json:
        print(f"planner eval: {len(tasks)} tasks, model {policy.models.roles[role].model} (role {role}), "
              f"up to {args.repairs} repairs{'' if not args.no_fallback else ', no outline fallback'}",
              file=sys.stderr)
    report = run_eval(tasks, registry, policy.models, role=role, max_repairs=args.repairs,
                      use_fallback=not args.no_fallback, on_result=show)
    if args.output:
        Path(args.output).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        n = report["tasks"]
        print(f"\npassed {report['passed']}/{n}  compiled {report['compiled']}/{n} "
              f"(first try {report['first_try']}, outline {report['used_fallback']})  "
              f"right capabilities {report['uses_ok']}/{n}  dry run {report['dry_run_ok']}/{n}  "
              f"mean attempts {report['mean_attempts']}  {report['seconds']}s")
    return EXIT_OK


def cmd_runs(args: argparse.Namespace) -> int:
    store = _store(args, create=False)
    if store is None:
        return EXIT_USAGE
    runs = store.list_runs(args.limit)
    pending = {}
    for a in store.approvals():
        pending[a["run_id"]] = pending.get(a["run_id"], 0) + 1
    store.close()
    if args.json:
        print(json.dumps([{**r, "pending_approvals": pending.get(r["run_id"], 0)} for r in runs], indent=2))
        return EXIT_OK
    if not runs:
        print("no runs stored")
        return EXIT_OK
    print(f"{'RUN':<12}  {'WORKFLOW':<20}  {'STATUS':<12}  {'MODE':<7}  {'EXEC':>4}  CREATED")
    for r in runs:
        status = r["status"] + (f" ({pending[r['run_id']]})" if r["run_id"] in pending else "")
        print(f"{r['run_id']:<12}  {r['workflow'][:20]:<20}  {status:<12}  {r['mode']:<7}  {r['executions']:>4}  "
              f"{r['created_at'][:19].replace('T', ' ')}"
              + (f"  of {r['parent_run_id']}" if r.get("parent_run_id") else ""))
    return EXIT_OK


def _find_run(store, run_id: str):
    from .store import StoreError

    try:
        run = store.get_run(run_id)
    except StoreError as exc:
        print(f"ael: {exc}", file=sys.stderr)
        return None
    if run is None:
        print(f"ael: no run {run_id!r} in the store (`ael runs` lists them)", file=sys.stderr)
    return run


def cmd_inspect(args: argparse.Namespace) -> int:
    store = _store(args, create=False)
    if store is None:
        return EXIT_USAGE
    run = _find_run(store, args.run)
    if run is None:
        store.close()
        return EXIT_USAGE
    rid = run["run_id"]
    nodes = store.nodes(rid)
    approvals = store.approvals(rid, status=None)
    events = store.events(rid) if args.events or args.json else []
    store.close()
    if args.json:
        run = {k: v for k, v in run.items() if k != "ir"}
        print(json.dumps({"run": run, "nodes": nodes, "approvals": approvals, "events": events}, indent=2,
                         default=str))
        return EXIT_OK
    print(f"run {rid}  workflow {run['workflow']}  {run['status']}  (mode {run['mode']}, "
          f"{run['executions']} execution{'s' if run['executions'] != 1 else ''})")
    if run.get("parent_run_id"):
        print(f"replay of {run['parent_run_id']}")
    print(f"created {run['created_at']}  updated {run['updated_at']}  workdir {run['workdir']}")
    print(f"policy {run['policy_source'] or '(none: deny all)'}  ir sha256 {(run['ir_sha256'] or '')[:16]}")
    if run["inputs"]:
        print("inputs " + json.dumps(run["inputs"], ensure_ascii=False, default=str))
    print()
    print(f"{'NODE':<36}  {'STATE':<20}  {'TRY':>3}  {'EXEC':>4}  CALL")
    for n in nodes:
        dur = (f"  {round(n['finished_ms'] - n['started_ms'], 1)} ms"
               if n["finished_ms"] is not None and n["started_ms"] is not None else "")
        print(f"{n['path'][:36]:<36}  {n['state']:<20}  {n['attempts']:>3}  {n['execution']:>4}  "
              f"{n['call'] or n['kind']}{dur}")
        if n["error"]:
            print(f"{'':<38}{n['error'].get('type')}: {n['error'].get('message')}")
    if approvals:
        print()
        print("approvals")
        for a in approvals:
            who = f" by {a['decided_by']}" if a.get("decided_by") else ""
            print(f"  {a['path']}  {a['status']}{who}  {a['capability']} ({a['effect']})"
                  + (f"  reason: {a['reason']}" if a.get("reason") else ""))
            for k, v in a["args"].items():
                print(f"      {k}: {v}")
    if run["error"]:
        print(f"\nerror {run['error'].get('type')}: {run['error'].get('message')}")
    if run["outputs"] is not None:
        print("\noutputs " + json.dumps(run["outputs"], ensure_ascii=False, default=str))
    if args.events:
        print("\nevents")
        for e in events:
            data = {k: v for k, v in e.items() if k not in ("execution", "t_ms", "event")}
            print(f"  [{e['execution']}] {e['t_ms']:>9.1f}ms  {e['event']}  {json.dumps(data, default=str)}")
    return EXIT_OK


def cmd_approve(args: argparse.Namespace) -> int:
    import getpass

    store = _store(args, create=False)
    if store is None:
        return EXIT_USAGE
    try:
        run = _find_run(store, args.run)
        if run is None:
            return EXIT_USAGE
        rid = run["run_id"]
        pending = store.approvals(rid)
        if args.node:
            targets = [a for a in pending if a["path"] == args.node]
            if not targets:
                have = ", ".join(a["path"] for a in pending) or "none"
                print(f"ael: no pending approval for {args.node!r} in run {rid} (pending: {have})", file=sys.stderr)
                return EXIT_USAGE
        elif args.all:
            targets = pending
        else:
            if not pending:
                print(f"run {rid} has no pending approvals")
                return EXIT_OK
            print(f"pending approvals in run {rid}:")
            for a in pending:
                print(f"  {a['path']}  {a['capability']} ({a['effect']})"
                      + (f"  reason: {a['reason']}" if a.get("reason") else ""))
                for k, v in a["args"].items():
                    print(f"      {k}: {v}")
            print(f"decide with: ael approve {rid} NODE [--deny], or --all")
            return EXIT_OK
        try:
            who = getpass.getuser()
        except Exception:
            who = "cli"
        for a in targets:
            store.decide(rid, a["path"], not args.deny, who)
            print(f"{'denied' if args.deny else 'approved'} {a['path']} ({a['capability']})")
        if targets and run["status"] == "waiting":
            print(f"continue with: ael resume {rid}")
        return EXIT_OK
    finally:
        store.close()


def cmd_resume(args: argparse.Namespace) -> int:
    import asyncio

    from .policy import Policy, PolicyError
    from .runtime import RunOptions, resume
    from .store import StoreError

    store = _store(args, create=False)
    if store is None:
        return EXIT_USAGE
    try:
        run = _find_run(store, args.run)
        if run is None:
            return EXIT_USAGE
        bindings = _bindings(run["ir"], args.mock)
        if bindings is None:
            return EXIT_USAGE
        try:  # the policy beside the run's working directory, unless one is given
            policy = Policy.load(args.policy) if args.policy else Policy.find(run["workdir"])
        except PolicyError as exc:
            print(f"ael: {exc}", file=sys.stderr)
            return EXIT_USAGE
        quiet = args.quiet or args.json
        options = RunOptions(max_workers=policy.max_workers, timeout_ms=policy.timeout_ms,
                             max_iterations=policy.max_iterations, resources=policy.resources, policy=policy,
                             approver=_approver(args), on_event=None if quiet else _progress)
        try:
            result = asyncio.run(resume(store, run["run_id"], bindings, options, force=args.force))
        except StoreError as exc:
            print(f"ael: {exc}", file=sys.stderr)
            return EXIT_USAGE
        return _report_result(result, policy, args.json, True)
    finally:
        store.close()


def cmd_replay(args: argparse.Namespace) -> int:
    import asyncio

    from .runtime import RunOptions, replay
    from .store import StoreError

    store = _store(args, create=False)
    if store is None:
        return EXIT_USAGE
    try:
        run = _find_run(store, args.run)
        if run is None:
            return EXIT_USAGE
        try:
            report = asyncio.run(replay(store, run["run_id"], RunOptions(
                on_event=None if args.quiet or args.json else _progress)))
        except StoreError as exc:
            print(f"ael: {exc}", file=sys.stderr)
            return EXIT_USAGE
    finally:
        store.close()
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, default=str))
    elif report.matches:
        print(f"replay {report.result.run_id} of run {run['run_id']} matches: {report.result.status}, "
              "same outputs, nothing called")
    else:
        print(f"replay {report.result.run_id} of run {run['run_id']} differs:", file=sys.stderr)
        for d in report.differences:
            print(f"  {d}", file=sys.stderr)
        err = report.result.error or {}
        if err.get("type") == "ReplayDiverged":
            print(f"  {err['message']}", file=sys.stderr)
    return EXIT_OK if report.matches else EXIT_INVALID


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
    run_p.add_argument("--store", metavar="URL", help=f"run store (default: $AEL_STORE or {DEFAULT_STORE})")
    run_p.add_argument("--no-store", action="store_true",
                       help="keep nothing: no resume, and approvals nobody answers are denied")
    run_p.add_argument("--dry-run", action="store_true",
                       help="synthesized results for every capability: touches nothing, calls no model")
    run_p.set_defaults(func=cmd_run)

    store_help = f"run store (default: $AEL_STORE or {DEFAULT_STORE})"
    runs_p = sub.add_parser("runs", help="list stored runs, newest first")
    runs_p.add_argument("--limit", type=int, default=20)
    runs_p.add_argument("--json", action="store_true")
    runs_p.add_argument("--store", metavar="URL", help=store_help)
    runs_p.set_defaults(func=cmd_runs)

    inspect_p = sub.add_parser("inspect", help="show a stored run: nodes, approvals, outputs")
    inspect_p.add_argument("run", help="run id (a unique prefix of 4+ characters is enough)")
    inspect_p.add_argument("--events", action="store_true", help="also print every event")
    inspect_p.add_argument("--json", action="store_true")
    inspect_p.add_argument("--store", metavar="URL", help=store_help)
    inspect_p.set_defaults(func=cmd_inspect)

    approve_p = sub.add_parser("approve", help="approve or deny a pending approval of a stored run")
    approve_p.add_argument("run")
    approve_p.add_argument("node", nargs="?", help="the node path; omit to list what is pending")
    approve_p.add_argument("--all", action="store_true", help="decide every pending approval of the run")
    approve_p.add_argument("--deny", action="store_true", help="deny instead of approve")
    approve_p.add_argument("--store", metavar="URL", help=store_help)
    approve_p.set_defaults(func=cmd_approve)

    resume_p = sub.add_parser("resume", help="continue a failed, cancelled or waiting run from its checkpoints")
    resume_p.add_argument("run")
    resume_p.add_argument("--policy", metavar="FILE", help="default: ael.toml in the run's working directory")
    resume_p.add_argument("--mock", action="append", metavar="FILE", help="mock capability results (repeatable)")
    resume_p.add_argument("--yes", action="store_true", help="approve every effect that needs approval")
    resume_p.add_argument("--force", action="store_true", help="resume a run marked running (its process died)")
    resume_p.add_argument("--json", action="store_true")
    resume_p.add_argument("--quiet", "-q", action="store_true")
    resume_p.add_argument("--store", metavar="URL", help=store_help)
    resume_p.set_defaults(func=cmd_resume)

    replay_p = sub.add_parser("replay", help="re-run a finished run from its checkpoints, calling nothing")
    replay_p.add_argument("run")
    replay_p.add_argument("--json", action="store_true")
    replay_p.add_argument("--quiet", "-q", action="store_true")
    replay_p.add_argument("--store", metavar="URL", help=store_help)
    replay_p.set_defaults(func=cmd_replay)

    draft_p = sub.add_parser("draft", help="a local model writes a workflow for a task; checked and repaired")
    draft_p.add_argument("task", help="what the workflow should do, or - to read it from stdin")
    draft_p.add_argument("-o", "--output", metavar="FILE", help="write the source here (default: stdout)")
    draft_p.add_argument("--role", help="model role (default: planner if configured, else default)")
    draft_p.add_argument("--repairs", type=int, default=2, help="repair rounds per mode (default 2)")
    draft_p.add_argument("--no-fallback", action="store_true", help="no JSON-outline fallback")
    draft_p.add_argument("--think", action="store_true", help="let a reasoning model think first (slower)")
    draft_p.add_argument("--policy-hint", action="store_true",
                         help="tell the model what the policy grants (it sees the granted paths)")
    draft_p.add_argument("--policy", metavar="FILE")
    draft_p.add_argument("--manifest", action="append", metavar="PATH")
    draft_p.add_argument("--json", action="store_true", help="every attempt, with sources and errors")
    draft_p.set_defaults(func=cmd_draft)

    eval_p = sub.add_parser("eval", help="run the planner eval set against the configured model")
    eval_p.add_argument("--tasks", metavar="FILE", help="an eval set (default: the built-in one)")
    eval_p.add_argument("--only", metavar="IDS", help="comma-separated task ids")
    eval_p.add_argument("--role")
    eval_p.add_argument("--repairs", type=int, default=2)
    eval_p.add_argument("--no-fallback", action="store_true")
    eval_p.add_argument("--policy", metavar="FILE")
    eval_p.add_argument("--manifest", action="append", metavar="PATH")
    eval_p.add_argument("-o", "--output", metavar="FILE", help="write the full report as JSON")
    eval_p.add_argument("--json", action="store_true")
    eval_p.set_defaults(func=cmd_eval)

    models_p = sub.add_parser("models", help="show the model roles in the policy")
    models_p.add_argument("--policy", metavar="FILE")
    models_p.add_argument("--check", action="store_true",
                          help="ask each server whether it has the model (loads nothing)")
    models_p.set_defaults(func=cmd_models)

    watch_p = sub.add_parser("watch", help="run a workflow for every new or changed file in a directory")
    watch_p.add_argument("directory")
    watch_p.add_argument("file", help="the .ael (or IR .json) file to run")
    watch_p.add_argument("--file-input", required=True, metavar="NAME",
                         help="the workflow input that receives each file's path")
    watch_p.add_argument("--workflow", help="which workflow, when the file has several")
    watch_p.add_argument("--pattern", default="*", help="file name pattern, e.g. '*.pdf' (default: all)")
    watch_p.add_argument("--recursive", action="store_true")
    watch_p.add_argument("--interval", type=float, default=2.0, metavar="SECONDS",
                         help="between polls; also how long a file must be unchanged (default: 2)")
    watch_p.add_argument("--once", action="store_true", help="process what is ready now, then exit")
    watch_p.add_argument("--input", "-i", action="append", metavar="NAME=VALUE", help="other inputs (repeatable)")
    watch_p.add_argument("--mock", action="append", metavar="FILE", help="mock capability results (repeatable)")
    watch_p.add_argument("--manifest", action="append", metavar="PATH")
    watch_p.add_argument("--policy", metavar="FILE")
    watch_p.add_argument("--store", metavar="URL", help=store_help)
    watch_p.add_argument("--yes", action="store_true", help="approve every effect the policy marks for approval")
    watch_p.add_argument("--quiet", "-q", action="store_true")
    watch_p.set_defaults(func=cmd_watch)

    mcp_p = sub.add_parser("mcp", help="MCP servers from the policy: sync their tools into contracts, or list them")
    mcp_p.add_argument("action", choices=["sync", "list"])
    mcp_p.add_argument("servers", nargs="*", help="server names (default: all configured)")
    mcp_p.add_argument("--policy", metavar="FILE")
    mcp_p.set_defaults(func=cmd_mcp)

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
