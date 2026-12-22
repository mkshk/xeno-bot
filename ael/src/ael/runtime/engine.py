"""The AEL runtime: executes an `ael-ir/1` document.

Scheduling follows the compiled graph exactly. A node starts when every node it
depends on has reached a terminal state; independent nodes run concurrently,
limited by a worker pool (capability calls only) and by per-resource
semaphores (`gpu` defaults to 1). The first failure that is not declared
`on_failure: continue` stops the run: running nodes are cancelled and nodes
that never started are marked CANCELLED.

Node states: PENDING -> RUNNING -> SUCCEEDED | FAILED, or SKIPPED (branch not
taken) or CANCELLED; WAITING_FOR_APPROVAL while the approver decides.
Permissions are narrowed (policy ∩ workflow ∩ callee) and checked against the
actual argument values before every capability call; see docs/SECURITY.md.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections import ChainMap
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from ..ir import IR_VERSION, iter_nodes, validate
from ..plan import fmt
from ..policy import Policy
from .bindings import Bindings, CallContext, invoke
from .errors import (AELRuntimeError, CapabilityError, ContractViolation, EvaluationError, ImplementationMissing,
                     InputError, LimitExceeded, PermissionDenied, StepFailed, StepTimeout, VerificationFailed)
from ..permissions import PermissionSet
from .evaluator import OUTCOME, Evaluator
from .values import conforms

PENDING, RUNNING, SUCCEEDED, FAILED, SKIPPED, CANCELLED = (
    "PENDING", "RUNNING", "SUCCEEDED", "FAILED", "SKIPPED", "CANCELLED")
WAITING = "WAITING_FOR_APPROVAL"
PERMS, READ_ONLY = "$perms", "$read_only"  # scope keys; `$` never occurs in AEL names
TERMINAL = {SUCCEEDED, FAILED, SKIPPED, CANCELLED}


@dataclass
class RunOptions:
    max_workers: int = 4
    resources: dict[str, int] = field(default_factory=lambda: {"gpu": 1})
    max_iterations: int = 1000  # cap for loops that declare no limit
    timeout_ms: int | None = None  # whole run
    max_call_depth: int = 8
    keep_results: bool = True
    sleep: Callable[[float], Any] = asyncio.sleep  # injectable for tests
    on_event: Callable[[dict], None] | None = None
    policy: Policy = field(default_factory=Policy.deny_all)
    # asked before effects the policy marks for approval; returns True to approve. None denies.
    approver: Callable[[dict], Any] | None = None
    workdir: str = field(default_factory=os.getcwd)


@dataclass
class NodeRecord:
    path: str
    kind: str
    state: str = PENDING
    call: str | None = None
    attempts: int = 0
    started_ms: float | None = None
    finished_ms: float | None = None
    error: dict | None = None
    result: Any = None

    def to_dict(self) -> dict:
        d = {"path": self.path, "kind": self.kind, "state": self.state}
        if self.call:
            d["call"] = self.call
        if self.attempts:
            d["attempts"] = self.attempts
        if self.started_ms is not None:
            d["started_ms"] = self.started_ms
        if self.finished_ms is not None and self.started_ms is not None:
            d["duration_ms"] = round(self.finished_ms - self.started_ms, 1)
        if self.error:
            d["error"] = self.error
        if self.kind == "step" and self.state == SUCCEEDED:
            d["result"] = self.result
        return d


@dataclass
class RunResult:
    run_id: str
    workflow: str
    status: str  # succeeded | failed | cancelled
    outputs: dict | None
    error: dict | None
    nodes: dict[str, NodeRecord]
    events: list[dict]
    started_at: str
    duration_ms: float

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "workflow": self.workflow,
            "status": self.status,
            "outputs": self.outputs,
            "error": self.error,
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
            "nodes": [r.to_dict() for r in self.nodes.values()],
            "events": self.events,
        }


def defined_names(graph: dict) -> list[str]:
    return [n["id"] for n in iter_nodes(graph) if n["kind"] in ("step", "let", "verify")]


def step_names(graph: dict) -> list[str]:
    return [n["id"] for n in iter_nodes(graph) if n["kind"] == "step"]


class Runtime:
    """Runs workflows of one IR document. A Runtime can run many times; each run is independent."""

    def __init__(self, doc: dict, bindings: Bindings | None = None, options: RunOptions | None = None):
        problems = validate(doc)
        if problems:
            raise ValueError("invalid IR document: " + "; ".join(problems[:5]))
        self.doc = doc
        self.bindings = bindings or Bindings()
        self.options = options or RunOptions()

    async def run(self, workflow: str, inputs: dict | None = None) -> RunResult:
        return await _Run(self, workflow).execute(inputs or {})

    def run_sync(self, workflow: str, inputs: dict | None = None) -> RunResult:
        return asyncio.run(self.run(workflow, inputs))


class _Run:
    def __init__(self, rt: Runtime, workflow: str):
        self.rt = rt
        self.doc = rt.doc
        self.opts = rt.options
        self.workflow_name = workflow
        self.run_id = uuid.uuid4().hex[:12]
        self.evaluator = Evaluator(self.doc.get("types", {}))
        self.records: dict[str, NodeRecord] = {}
        self.events: list[dict] = []
        self.t0 = time.monotonic()
        self.workers = asyncio.Semaphore(max(1, self.opts.max_workers))
        self.resources: dict[str, asyncio.Semaphore] = {}
        self.approval_lock = asyncio.Lock()
        self.policy = self.opts.policy

    # ------------------------------------------------------------ bookkeeping
    def now_ms(self) -> float:
        return round((time.monotonic() - self.t0) * 1000, 1)

    def emit(self, event: str, data: dict | None = None) -> None:
        ev = {"t_ms": self.now_ms(), "event": event, **(data or {})}
        self.events.append(ev)
        if self.opts.on_event is not None:
            self.opts.on_event(ev)

    def record(self, path: str, node: dict, state: str = PENDING) -> NodeRecord:
        call = None
        if node["kind"] == "step":
            c = node["call"]
            call = c["ref"] if c["type"] == "capability" else f"{c['type']}.{c['name']}"
        rec = NodeRecord(path, node["kind"], state, call)
        self.records[path] = rec
        return rec

    def start(self, rec: NodeRecord) -> None:
        rec.state, rec.started_ms = RUNNING, self.now_ms()
        self.emit("node_started", {"node": rec.path, "kind": rec.kind, **({"call": rec.call} if rec.call else {})})

    def finish(self, rec: NodeRecord, state: str, error: dict | None = None, **data: Any) -> None:
        rec.state, rec.finished_ms, rec.error = state, self.now_ms(), error
        event = {SUCCEEDED: "node_succeeded", FAILED: "node_failed", CANCELLED: "node_cancelled"}[state]
        info: dict[str, Any] = {"node": rec.path}
        if rec.started_ms is not None:
            info["duration_ms"] = round(rec.finished_ms - rec.started_ms, 1)
        if error:
            info["error"] = error
        info.update(data)
        self.emit(event, info)

    def fail(self, rec: NodeRecord, error: AELRuntimeError, attempt: int = 0) -> StepFailed:
        self.finish(rec, FAILED, error.record(rec.path.rsplit("/", 1)[-1], attempt))
        return StepFailed(rec.path, error, attempt)

    def mark_skipped(self, graph: dict, prefix: str) -> None:
        for node in iter_nodes(graph):
            self.record(prefix + node["id"], node, SKIPPED)
            self.emit("node_skipped", {"node": prefix + node["id"]})

    # ------------------------------------------------------------ run
    async def execute(self, raw_inputs: dict) -> RunResult:
        started_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        status, outputs, error = "failed", None, None
        self.emit("run_started", {"run_id": self.run_id, "workflow": self.workflow_name, "ir": IR_VERSION})
        try:
            wf = self.doc["workflows"].get(self.workflow_name)
            if wf is None:
                raise InputError(f"no workflow named {self.workflow_name!r}; available: {', '.join(self.doc['workflows'])}")
            inputs = self.prepare_inputs(wf, raw_inputs)
            missing = self.rt.bindings.missing(self.doc, self.workflow_name)
            if missing:
                raise ImplementationMissing("no implementation bound for " + ", ".join(missing))
            timeout = self.opts.timeout_ms / 1000 if self.opts.timeout_ms else None
            try:
                outputs = await asyncio.wait_for(self.workflow(wf, inputs, "", self.policy.permissions), timeout)
            except asyncio.TimeoutError:
                raise AELRuntimeError(f"the run exceeded its time limit of {self.opts.timeout_ms} ms",
                                      type="RunTimeout") from None
            status = "succeeded"
        except StepFailed as exc:
            error = exc.error.record(exc.path, exc.attempt)
        except AELRuntimeError as exc:
            error = exc.record()
        except asyncio.CancelledError:
            status, error = "cancelled", {"type": "Cancelled", "message": "the run was cancelled", "step": "",
                                          "attempt": 0}
        finally:
            for rec in self.records.values():
                if rec.state in (PENDING, RUNNING, WAITING):
                    rec.state = CANCELLED
                    rec.finished_ms = self.now_ms()
        self.emit("run_finished", {"status": status, **({"error": error} if error else {})})
        return RunResult(self.run_id, self.workflow_name, status, outputs, error, self.records, self.events,
                         started_at, self.now_ms())

    def prepare_inputs(self, wf: dict, raw: Mapping[str, Any]) -> dict:
        declared = wf["inputs"]
        unknown = sorted(set(raw) - set(declared))
        if unknown:
            raise InputError(f"unknown input{'s' if len(unknown) > 1 else ''} {', '.join(unknown)} for workflow "
                             f"{wf['name']}; it takes: {', '.join(declared) or 'no inputs'}")
        out: dict[str, Any] = {}
        types = self.doc.get("types", {})
        for name, spec in declared.items():
            if name in raw:
                value = raw[name]
            elif spec["default"] is not None:
                value = self.evaluator.eval(spec["default"], {})
            elif spec["required"]:
                raise InputError(f"missing required input '{name}' for workflow {wf['name']}")
            else:
                value = None
            problem = conforms(value, spec["type"], types, f"input '{name}'")
            if problem:
                raise InputError(problem)
            out[name] = value
        return out

    async def workflow(self, wf: dict, inputs: dict, prefix: str, parent: PermissionSet) -> dict:
        if prefix.count("/") > self.opts.max_call_depth:
            raise AELRuntimeError("sub-workflow calls are nested too deeply", type="LimitExceeded")
        config = {k: self.evaluator.eval(v, {}) for k, v in wf["config"].items()}
        scope: dict[str, Any] = {"input": inputs, "config": config}
        perms = self.narrow(wf["permissions"], scope, parent)
        scope[PERMS] = perms
        scope[READ_ONLY] = (wf["permissions"] or {}).get("preset") == "read_only"
        for req in wf["requirements"]:
            if not perms.has(req["scope"]):
                why = ("the policy grants nothing for it" if not self.policy.permissions.has(req["scope"])
                       else "the workflow's grants do not overlap with what is allowed here")
                raise PermissionDenied(f"workflow {wf['name']} needs '{req['scope']}', but {why}"
                                       + (f" (policy: {self.policy.source})" if self.policy.source else
                                          " (no policy file: create ael.toml or pass --policy)"))
        self.emit("permissions", {"workflow": wf["name"], "prefix": prefix, "granted": perms.to_dict()})
        values = await self.graph(wf["graph"], scope, prefix)
        full = ChainMap(values, scope)
        outputs: dict[str, Any] = {}
        types = self.doc.get("types", {})
        for name, out in wf["outputs"].items():
            path = f"{prefix}output.{name}"
            try:
                value = self.evaluator.eval(out["expr"], full)
            except EvaluationError as exc:
                raise StepFailed(path, exc, 0) from None
            problem = conforms(value, out["type"], types, f"output '{name}'")
            if problem:
                raise StepFailed(path, ContractViolation(problem), 0)
            outputs[name] = value
        return outputs

    # ------------------------------------------------------------ graphs
    async def graph(self, graph: dict, scope: Mapping[str, Any], prefix: str) -> dict:
        values: dict[str, Any] = {}
        local = ChainMap(values, scope)
        state: dict[str, str] = {}
        for node in graph["nodes"]:
            self.record(prefix + node["id"], node)
        pending = list(graph["nodes"])
        running: dict[asyncio.Task, dict] = {}
        try:
            while pending or running:
                for node in list(pending):
                    if all(state.get(d["node"]) in TERMINAL for d in node["deps"]):
                        pending.remove(node)
                        running[asyncio.create_task(self.node(node, local, prefix))] = node
                if not running:
                    raise AELRuntimeError("the scheduler stalled: a dependency can never be satisfied",
                                          type="InternalError")
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    node = running.pop(task)
                    values.update(task.result())  # re-raises StepFailed: the finally block cancels the rest
                    state[node["id"]] = self.records[prefix + node["id"]].state
        finally:
            for task in running:
                task.cancel()
            if running:
                await asyncio.gather(*running, return_exceptions=True)
            for node in pending:
                rec = self.records[prefix + node["id"]]
                if rec.state == PENDING:
                    rec.state = CANCELLED
        return values

    async def node(self, node: dict, scope: Mapping[str, Any], prefix: str) -> dict:
        rec = self.records[prefix + node["id"]]
        try:
            kind = node["kind"]
            if kind == "step":
                return await self.step(node, rec, scope, prefix)
            self.start(rec)
            if kind == "let":
                try:
                    value = self.evaluator.eval(node["expr"], scope)
                except EvaluationError as exc:
                    raise self.fail(rec, exc) from None
                rec.result = value
                self.finish(rec, SUCCEEDED)
                return {node["id"]: value}
            if kind == "verify":
                try:
                    await self.verify(node["clauses"], scope, rec.path, 1)
                except AELRuntimeError as exc:
                    raise self.fail(rec, exc) from None
                self.finish(rec, SUCCEEDED)
                return {node["id"]: True}
            if kind == "if":
                return await self.if_node(node, rec, scope, prefix)
            if kind == "foreach":
                return await self.foreach(node, rec, scope, prefix)
            if kind == "parallel":
                values = await self.graph(node["body"], scope, prefix)
                self.finish(rec, SUCCEEDED)
                return values
            raise self.fail(rec, AELRuntimeError(f"unknown node kind {kind}", type="InternalError"))
        except asyncio.CancelledError:
            if rec.state in (PENDING, RUNNING, WAITING):
                self.finish(rec, CANCELLED)
            raise

    async def if_node(self, node: dict, rec: NodeRecord, scope: Mapping[str, Any], prefix: str) -> dict:
        try:
            cond = self.evaluator.eval(node["condition"], scope)
        except EvaluationError as exc:
            raise self.fail(rec, exc) from None
        taken, other = ("then", "else") if cond is True else ("else", "then")
        self.mark_skipped(node[other], prefix)
        values = await self.graph(node[taken], scope, prefix)
        for name in defined_names(node[other]):
            values.setdefault(name, None)
        for name in step_names(node[other]):
            values.setdefault(OUTCOME + name, None)
        self.finish(rec, SUCCEEDED, branch=taken)
        return values

    async def foreach(self, node: dict, rec: NodeRecord, scope: Mapping[str, Any], prefix: str) -> dict:
        try:
            items = self.evaluator.eval(node["iterable"], scope)
        except EvaluationError as exc:
            raise self.fail(rec, exc) from None
        if not isinstance(items, list):
            raise self.fail(rec, EvaluationError(f"for each needs a list, got {type(items).__name__}"))
        limit = node["limit"] or self.opts.max_iterations
        if len(items) > limit:
            where = "its limit" if node["limit"] else "the runtime's default limit"
            raise self.fail(rec, LimitExceeded(f"{len(items)} items exceed {where} of {limit}"))
        gate = asyncio.Semaphore(max(1, node["parallel"]))
        body = node["body"]

        async def iteration(i: int, item: Any) -> dict:
            async with gate:
                return await self.graph(body, ChainMap({node["var"]: item}, scope), f"{prefix}{node['id']}[{i}]/")

        tasks = [asyncio.create_task(iteration(i, item)) for i, item in enumerate(items)]
        results: list[dict] = []
        try:
            if tasks:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
                for t in done:
                    if t.exception() is not None:
                        raise t.exception()  # type: ignore[misc]
                results = [t.result() for t in tasks]
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        values: dict[str, Any] = {}
        for name in defined_names(body):
            values[name] = [r.get(name) for r in results]
        for name in step_names(body):
            values[OUTCOME + name] = [r.get(OUTCOME + name) for r in results]
        self.finish(rec, SUCCEEDED, iterations=len(items))
        return values

    # ------------------------------------------------------------ steps
    def narrow(self, decl: dict | None, scope: Mapping[str, Any], parent: PermissionSet) -> PermissionSet:
        """Permissions inside a workflow or agent: what the caller has, narrowed by what it declares."""
        if decl is None or decl.get("preset") == "none":
            return PermissionSet()
        if "preset" in decl:  # read_only: effects are excluded statically and at run time
            return parent
        raw: dict[str, list[str]] = {}
        for scope_name, items in decl["grants"].items():
            values = []
            for item in items:
                value = self.evaluator.eval(item, scope)
                if value is None:
                    continue  # an optional input that was not given grants nothing
                if not isinstance(value, str):
                    raise InputError(f"permission {scope_name} needs strings, got {value!r}")
                values.append(value)
            raw[scope_name] = values
        return parent.intersect(PermissionSet.from_values(raw, self.opts.workdir))

    async def approve(self, node: dict, rec: NodeRecord, args: dict) -> None:
        call = node["call"]
        if not self.policy.needs_approval(call["name"], node["effect"]):
            return
        request = {"run_id": self.run_id, "node": rec.path, "capability": call["ref"], "effect": node["effect"],
                   "args": _summarise(args)}
        rec.state = WAITING
        self.emit("approval_requested", request)
        approved = False
        if self.opts.approver is not None:
            async with self.approval_lock:  # one question at a time
                answer = self.opts.approver(request)
                approved = bool(await answer if asyncio.iscoroutine(answer) else answer)
        rec.state = RUNNING
        if not approved:
            self.emit("approval_denied", {"node": rec.path})
            raise PermissionDenied(f"{call['ref']} ({node['effect']}) needs approval, which was not given",
                                   type="ApprovalDenied")
        self.emit("approval_granted", {"node": rec.path})

    async def step(self, node: dict, rec: NodeRecord, scope: Mapping[str, Any], prefix: str) -> dict:
        self.start(rec)
        sid = node["id"]
        try:
            args = {k: self.evaluator.eval(v, scope) for k, v in node["args"].items()}
        except EvaluationError as exc:
            raise self.fail(rec, exc) from None
        if scope.get(READ_ONLY) and node["effect"] != "read":
            raise self.fail(rec, PermissionDenied(f"{rec.call} has effect '{node['effect']}', which a read_only "
                                                  "workflow may not use"))
        if node["call"]["type"] == "capability":
            try:
                await self.approve(node, rec, args)
            except PermissionDenied as exc:
                raise self.fail(rec, exc) from None
        retry = node["retry"]
        attempts = max(1, retry["attempts"])
        types = self.doc.get("types", {})
        for attempt in range(1, attempts + 1):
            rec.attempts = attempt
            try:
                result = await self.call(node, args, rec.path, attempt, scope)
                problem = conforms(result, node["result_type"], types, "result")
                if problem:
                    raise ContractViolation(f"{rec.call} broke its contract: {problem}")
                await self.verify(node["verify"], ChainMap({sid: result}, scope), rec.path, attempt)
            except AELRuntimeError as exc:
                kind = "timeout" if isinstance(exc, StepTimeout) else (
                    "verification" if isinstance(exc, VerificationFailed) else "error")
                if exc.retryable and kind in retry["on"] and attempt < attempts:
                    delay = self.backoff(retry, attempt)
                    self.emit("node_retry", {"node": rec.path, "attempt": attempt, "error": exc.record(sid, attempt),
                                             "delay_ms": delay})
                    await self.opts.sleep(delay / 1000)
                    continue
                if node["on_failure"] == "continue":
                    error = exc.record(sid, attempt)
                    self.finish(rec, FAILED, error, continued=True)
                    return {sid: None, OUTCOME + sid: {"error": error}}
                raise self.fail(rec, exc, attempt) from None
            if self.opts.keep_results:
                rec.result = result
            self.finish(rec, SUCCEEDED, attempts=attempt)
            return {sid: result, OUTCOME + sid: {"error": None}}
        raise AssertionError("unreachable")

    @staticmethod
    def backoff(retry: dict, attempt: int) -> int:
        delay = retry["delay_ms"]
        if retry["backoff"] == "exponential":
            delay = delay * (2 ** (attempt - 1))
        return min(delay, retry["max_delay_ms"])

    async def call(self, node: dict, args: dict, path: str, attempt: int, scope: Mapping[str, Any]) -> Any:
        call = node["call"]
        timeout = node["timeout_ms"]
        perms: PermissionSet = scope[PERMS]
        if call["type"] == "capability":
            return await self.invoke_capability(call, args, path, attempt, timeout, node.get("resources", []),
                                                node["requirements"], perms)
        if call["type"] == "workflow":
            return await self.subworkflow(call["name"], args, path, timeout, perms)
        agent = self.find_agent(call["name"], path)
        if agent.get("workflow"):
            narrowed = self.narrow(agent.get("permissions"), {"input": args}, perms) if agent.get("permissions") \
                else perms
            return await self.subworkflow(agent["workflow"], args, path, timeout, narrowed)
        raise ImplementationMissing(f"agent {call['name']} is model-backed; model-backed agents are not implemented "
                                    "yet (planned for PR 9)")

    def find_agent(self, name: str, path: str) -> dict:
        for wf in self.doc["workflows"].values():
            if name in wf.get("agents", {}):
                return wf["agents"][name]
        if name in self.doc.get("agents", {}):
            return self.doc["agents"][name]
        raise AELRuntimeError(f"agent {name} is not in the IR", type="InternalError")

    async def subworkflow(self, name: str, args: dict, path: str, timeout: int | None, perms: PermissionSet) -> dict:
        sub = self.doc["workflows"][name]
        inputs = self.prepare_inputs(sub, args)
        try:
            return await asyncio.wait_for(self.workflow(sub, inputs, f"{path}/", perms),
                                          timeout / 1000 if timeout else None)
        except asyncio.TimeoutError:
            raise StepTimeout(f"workflow {name} timed out after {timeout} ms", retryable=False) from None
        except StepFailed as exc:
            # side effects may have happened inside: never retried automatically
            raise AELRuntimeError(f"workflow {name} failed at {exc.path}: {exc.error.message}",
                                  type=exc.error.type, retryable=False) from None

    async def invoke_capability(self, call: dict, args: dict, path: str, attempt: int, timeout: int | None,
                                resources: list[str], requirements: list[dict], perms: PermissionSet) -> Any:
        fn = self.rt.bindings.lookup(call["name"], call["version"])
        if fn is None:
            raise ImplementationMissing(f"no implementation bound for {call['ref']}")
        for req in requirements:
            targets = args.get(req["target"]) if req.get("target") else None
            for target in (targets if isinstance(targets, list) else [targets]):
                if not perms.allows(req["scope"], target, self.opts.workdir):
                    on = f" on {target}" if target is not None else ""
                    raise PermissionDenied(f"{call['ref']} needs {req['scope']}{on}, which is not granted "
                                           f"(granted: {perms.describe(req['scope'])})")
        ctx = CallContext(self.run_id, path, call["ref"], attempt, self.emit,
                          self.doc["capabilities"].get(call["ref"], {}), perms, self.opts.workdir,
                          {"max_file_bytes": self.policy.max_file_bytes})
        sems = [self.resources.setdefault(r, asyncio.Semaphore(self.opts.resources.get(r, 1)))
                for r in sorted(resources)]
        async with self.workers:
            for sem in sems:
                await sem.acquire()
            try:
                return await asyncio.wait_for(invoke(fn, args, ctx), timeout / 1000 if timeout else None)
            except asyncio.TimeoutError:
                raise StepTimeout(f"{call['ref']} timed out after {timeout} ms") from None
            except AELRuntimeError:
                raise
            except Exception as exc:  # an implementation bug or an unexpected I/O error
                raise CapabilityError(f"{type(exc).__name__}: {exc}", type="ImplementationError") from None
            finally:
                for sem in reversed(sems):
                    sem.release()

    async def verify(self, clauses: list[dict], scope: Mapping[str, Any], path: str, attempt: int) -> None:
        for clause in clauses:
            if "check" not in clause:
                ok = self.evaluator.eval(clause["expect"], scope)
                if ok is not True:
                    message = (self.evaluator.eval(clause["message"], scope) if clause.get("message")
                               else f"expected {fmt(clause['expect'])}")
                    raise VerificationFailed(str(message))
                continue
            check = clause["check"]
            result = await self.invoke_capability(check, clause_args(self.evaluator, clause, scope), path, attempt,
                                                  clause.get("timeout_ms"), [], clause.get("requirements", []),
                                                  scope[PERMS])
            if clause.get("expect") is not None:
                ok = self.evaluator.eval(clause["expect"], ChainMap({"result": result}, scope))
                if ok is not True:
                    raise VerificationFailed(f"check {check['name']} did not satisfy {fmt(clause['expect'])}")
            elif result is not True:
                raise VerificationFailed(f"check {check['name']} returned {result!r}")


def _summarise(args: dict) -> dict:
    """Arguments for an approval prompt: long text shortened."""
    out = {}
    for k, v in args.items():
        text = v if isinstance(v, str) else json.dumps(v, default=str)
        out[k] = text if len(text) <= 200 else text[:197] + "..."
    return out


def clause_args(evaluator: Evaluator, clause: dict, scope: Mapping[str, Any]) -> dict:
    return {k: evaluator.eval(v, scope) for k, v in clause["args"].items()}
