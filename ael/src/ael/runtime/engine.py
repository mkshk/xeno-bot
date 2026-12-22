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

With a store (`RunOptions.store`) every event and node transition is written
as it happens. A resumed run re-executes the workflow deterministically and
takes the result of every step that already SUCCEEDED with the same arguments
from its checkpoint instead of calling the capability again; a replay takes
every result from checkpoints and never calls a capability. See
docs/RUNTIME_SPEC.md, "Persistence".
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
import uuid
from collections import ChainMap
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from ..ir import IR_VERSION, iter_nodes, validate
from ..plan import fmt
from ..policy import Policy
from ..store.base import args_hash, canonical
from .agent import run_agent
from .bindings import Bindings, CallContext, invoke
from .errors import (AELRuntimeError, CapabilityError, ContractViolation, EvaluationError, ImplementationMissing,
                     InputError, LimitExceeded, Paused, PermissionDenied, PersistenceError, ReplayDiverged,
                     StepFailed, StepTimeout, VerificationFailed)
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
    # persistence (see ael.store); without a store nothing is kept and approvals cannot wait
    store: Any = None
    run_id: str | None = None  # resume passes the run's id; otherwise a new one is made
    parent_run_id: str | None = None  # the run a replay reproduces
    mode: str = "run"  # run | resume | replay
    checkpoints: dict[str, dict] = field(default_factory=dict)  # node path -> stored node (resume, replay)
    original_status: str | None = None  # replay: how the reproduced run ended
    # dry run: every implementation must be synthesized (ael.planner.synth); argument values are not checked
    # against grants, because they are samples. A real implementation is refused.
    dry_run: bool = False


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
    effect: str | None = None
    idempotent: bool | None = None
    args_hash: str | None = None
    restored: bool = False  # taken from a checkpoint, not executed
    execution: int = 0  # which execution of the run produced this state
    saved: tuple | None = field(default=None, repr=False)

    def store_dict(self) -> dict:
        return {"path": self.path, "kind": self.kind, "state": self.state, "call": self.call, "effect": self.effect,
                "idempotent": self.idempotent, "attempts": self.attempts, "args_hash": self.args_hash,
                "started_ms": self.started_ms, "finished_ms": self.finished_ms, "error": self.error,
                "result": self.result if self.state == SUCCEEDED and self.kind == "step" else None,
                "execution": self.execution}

    def to_dict(self) -> dict:
        d = {"path": self.path, "kind": self.kind, "state": self.state}
        if self.call:
            d["call"] = self.call
        if self.attempts:
            d["attempts"] = self.attempts
        if self.restored:
            d["restored"] = True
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
    status: str  # succeeded | failed | cancelled | waiting (an approval is pending in the store)
    outputs: dict | None
    error: dict | None
    nodes: dict[str, NodeRecord]
    events: list[dict]
    started_at: str
    duration_ms: float
    mode: str = "run"
    execution: int = 1
    parent_run_id: str | None = None
    pending_approvals: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "workflow": self.workflow,
            "status": self.status,
            "mode": self.mode,
            "execution": self.execution,
            **({"parent_run_id": self.parent_run_id} if self.parent_run_id else {}),
            **({"pending_approvals": self.pending_approvals} if self.pending_approvals else {}),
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
        self.run_id = self.opts.run_id or uuid.uuid4().hex[:12]
        self.store = self.opts.store
        self.mode = self.opts.mode
        if self.mode not in ("run", "resume", "replay"):
            raise ValueError(f"unknown run mode {self.mode!r}")
        self.checkpoints = self.opts.checkpoints or {}
        self.execution = 0  # set by the store; 0 means nothing is persisted
        self.event_lock = threading.Lock()  # capability logs may arrive from worker threads
        self.paused: list[str] = []  # nodes waiting for a stored approval
        self.parked: list[asyncio.Future] = []  # replay: nodes that did not finish in the recorded run
        self.progress = 0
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

    def persist(self, fn: Callable, *args: Any) -> Any:
        try:
            return fn(*args)
        except Exception as exc:  # a full disk, a lost database connection, ...
            raise PersistenceError(f"the run store failed: {type(exc).__name__}: {exc}") from None

    def emit(self, event: str, data: dict | None = None) -> None:
        with self.event_lock:
            ev = {"t_ms": self.now_ms(), "event": event, **(data or {})}
            self.events.append(ev)
            seq = len(self.events) - 1
            self.progress += 1
            if self.execution:
                self.persist(self.store.add_event, self.run_id, self.execution, seq, ev)
        if self.opts.on_event is not None:
            self.opts.on_event(ev)

    def checkpoint(self, rec: NodeRecord) -> None:
        if not self.execution:
            return
        key = (rec.state, rec.attempts, rec.finished_ms)
        if rec.saved != key:
            self.persist(self.store.save_node, self.run_id, rec.store_dict())
            rec.saved = key

    def record(self, path: str, node: dict, state: str = PENDING) -> NodeRecord:
        rec = NodeRecord(path, node["kind"], state)
        if node["kind"] == "step":
            c = node["call"]
            rec.call = c["ref"] if c["type"] == "capability" else f"{c['type']}.{c['name']}"
            rec.effect, rec.idempotent = node.get("effect"), node.get("idempotent")
        rec.execution = self.execution
        self.records[path] = rec
        return rec

    def start(self, rec: NodeRecord, announce: bool = True) -> None:
        rec.state, rec.started_ms = RUNNING, self.now_ms()
        if announce:
            self.announce(rec)

    def announce(self, rec: NodeRecord) -> None:
        self.checkpoint(rec)
        self.emit("node_started", {"node": rec.path, "kind": rec.kind, **({"call": rec.call} if rec.call else {})})

    def finish(self, rec: NodeRecord, state: str, error: dict | None = None, **data: Any) -> None:
        rec.state, rec.finished_ms, rec.error = state, self.now_ms(), error
        self.checkpoint(rec)
        event = {SUCCEEDED: "node_succeeded", FAILED: "node_failed", CANCELLED: "node_cancelled"}[state]
        info: dict[str, Any] = {"node": rec.path}
        if rec.started_ms is not None:
            info["duration_ms"] = round(rec.finished_ms - rec.started_ms, 1)
        if error:
            info["error"] = error
        info.update(data)
        self.emit(event, info)

    def restore(self, rec: NodeRecord, cp: dict, values: dict) -> dict:
        """Finish a node from its checkpoint, without executing it."""
        rec.result = cp.get("result")
        rec.attempts = cp.get("attempts") or 0
        rec.restored = True
        rec.execution = cp.get("execution") or rec.execution
        self.finish(rec, SUCCEEDED, restored=True)
        return values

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
        watchdog: asyncio.Task | None = None
        try:
            if self.store is not None:
                self.execution = self.persist(self.store.begin_run, {
                    "run_id": self.run_id, "workflow": self.workflow_name, "mode": self.mode,
                    "parent_run_id": self.opts.parent_run_id, "ir": self.doc,
                    "ir_sha256": hashlib.sha256(canonical(self.doc).encode("utf-8")).hexdigest(),
                    "inputs": raw_inputs, "workdir": self.opts.workdir, "policy_source": self.policy.source})
            self.emit("run_started", {"run_id": self.run_id, "workflow": self.workflow_name, "ir": IR_VERSION,
                                      "mode": self.mode, "execution": self.execution or 1,
                                      **({"parent_run_id": self.opts.parent_run_id} if self.opts.parent_run_id
                                         else {})})
            wf = self.doc["workflows"].get(self.workflow_name)
            if wf is None:
                raise InputError(f"no workflow named {self.workflow_name!r}; available: {', '.join(self.doc['workflows'])}")
            inputs = self.prepare_inputs(wf, raw_inputs)
            if self.mode == "replay":
                watchdog = asyncio.create_task(self.replay_watchdog())
            else:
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
        except Paused:
            status = "waiting"
            error = {"type": "WaitingForApproval", "step": self.paused[0], "attempt": 0,
                     "message": "waiting for approval of " + ", ".join(self.paused)}
        except StepFailed as exc:
            error = exc.error.record(exc.path, exc.attempt)
        except AELRuntimeError as exc:
            error = exc.record()
        except asyncio.CancelledError:
            status, error = "cancelled", {"type": "Cancelled", "message": "the run was cancelled", "step": "",
                                          "attempt": 0}
        finally:
            if watchdog is not None:
                watchdog.cancel()
            for rec in self.records.values():
                if rec.state in (PENDING, RUNNING) or (rec.state == WAITING and status != "waiting"):
                    rec.state = CANCELLED
                    rec.finished_ms = self.now_ms()
        try:
            for rec in self.records.values():
                self.checkpoint(rec)
            self.emit("run_finished", {"status": status, **({"error": error} if error else {})})
            if self.execution:
                self.persist(self.store.finish_run, self.run_id, status, outputs, error)
        except PersistenceError as exc:
            status, outputs, error = "failed", None, exc.record()
        return RunResult(self.run_id, self.workflow_name, status, outputs, error, self.records, self.events,
                         started_at, self.now_ms(), self.mode, self.execution or 1, self.opts.parent_run_id,
                         list(self.paused) if status == "waiting" else [])

    async def replay_watchdog(self) -> None:
        """Replay of a failed run: nodes that never finished in the recording wait (parked) until the recorded
        failure cancels them. If the run goes quiet without that happening, the replay has diverged: release
        them so they fail with ReplayDiverged. A replay calls nothing, so quiet means stuck."""
        idle, last, since = 0, -1, time.monotonic()
        while True:
            await asyncio.sleep(0)
            self.parked = [f for f in self.parked if not f.done()]
            if self.parked and self.progress == last:
                idle += 1
                if idle >= 200 and time.monotonic() - since > 0.05:
                    for fut in self.parked:
                        fut.set_result(None)
                    self.parked = []
            else:
                idle, last, since = 0, self.progress, time.monotonic()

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
        for req in wf["requirements"] if self.mode != "replay" else []:  # a replay calls nothing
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
        paused = False
        try:
            while pending or running:
                if not self.paused:  # once an approval is pending, nothing new starts; running nodes finish
                    for node in list(pending):
                        if all(state.get(d["node"]) in TERMINAL for d in node["deps"]):
                            pending.remove(node)
                            running[asyncio.create_task(self.node(node, local, prefix))] = node
                if not running:
                    if self.paused:
                        break
                    raise AELRuntimeError("the scheduler stalled: a dependency can never be satisfied",
                                          type="InternalError")
                done, _ = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    node = running.pop(task)
                    try:
                        values.update(task.result())  # re-raises StepFailed: the finally block cancels the rest
                    except Paused:
                        paused = True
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
        if paused or pending:
            raise Paused(list(self.paused))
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
                    rec.args_hash = h = self.verify_key(node["clauses"], scope)
                except AELRuntimeError as exc:
                    raise self.fail(rec, exc) from None
                cp = self.checkpoints.get(rec.path)
                if cp is not None and cp["state"] == SUCCEEDED and cp.get("args_hash") == h:
                    return self.restore(rec, cp, {node["id"]: True})
                if self.mode == "replay":
                    return await self.replay_miss(node, rec, cp, h)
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
            remaining, paused = set(tasks), False
            while remaining:
                done, remaining = await asyncio.wait(remaining, return_when=asyncio.FIRST_EXCEPTION)
                errors = [t.exception() for t in done if t.exception() is not None]
                for exc in errors:
                    if not isinstance(exc, Paused):
                        raise exc  # a failure wins over a pause; the finally block cancels the rest
                paused = paused or bool(errors)
            if paused:
                raise Paused(list(self.paused))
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

    async def approve(self, node: dict, rec: NodeRecord, args: dict, h: str, forced: str | None) -> None:
        """Ask for approval when the policy or an interrupted earlier execution requires it.

        A decision already in the store for these exact arguments is used first; then the interactive
        approver, if any; then, when there is a store, the request is stored and the run pauses."""
        call = node["call"]
        stored = self.persist(self.store.approval, self.run_id, rec.path) if self.store is not None else None
        if stored is not None and stored["args_hash"] != h:
            stored = None  # it was for other arguments: ask again
        if stored is not None and stored["status"] == "approved":
            self.emit("approval_granted", {"node": rec.path, "by": stored.get("decided_by"), "stored": True})
            return
        if stored is not None and stored["status"] == "denied":
            self.emit("approval_denied", {"node": rec.path, "by": stored.get("decided_by"), "stored": True})
            raise PermissionDenied(f"{call['ref']} ({node['effect']}) was denied approval"
                                   + (f" by {stored['decided_by']}" if stored.get("decided_by") else ""),
                                   type="ApprovalDenied")
        reason = forced or (stored or {}).get("reason")
        if stored is None and not reason and not self.policy.needs_approval(call["name"], node["effect"]):
            return
        request = {"run_id": self.run_id, "node": rec.path, "capability": call["ref"], "effect": node["effect"],
                   "args": _summarise(args), "args_hash": h, **({"reason": reason} if reason else {})}
        rec.state = WAITING
        self.checkpoint(rec)
        self.emit("approval_requested", request)
        if self.opts.approver is not None:
            async with self.approval_lock:  # one question at a time
                answer = self.opts.approver(request)
                approved = bool(await answer if asyncio.iscoroutine(answer) else answer)
            if self.store is not None:
                self.persist(self.store.request_approval, self.run_id, rec.path, request)
                self.persist(self.store.decide, self.run_id, rec.path, approved, "approver")
        elif self.store is not None:
            self.persist(self.store.request_approval, self.run_id, rec.path, request)
            self.paused.append(rec.path)
            self.emit("approval_pending", {"node": rec.path})
            raise Paused([rec.path])
        else:
            approved = False
        rec.state = RUNNING
        if not approved:
            self.emit("approval_denied", {"node": rec.path})
            raise PermissionDenied(f"{call['ref']} ({node['effect']}) needs approval, which was not given",
                                   type="ApprovalDenied")
        self.emit("approval_granted", {"node": rec.path})

    def forced_approval(self, node: dict, cp: dict | None) -> str | None:
        """On resume, a step that may already have had its effect is not repeated without approval."""
        if self.mode != "resume" or cp is None or node["call"]["type"] != "capability":
            return None
        if node["effect"] == "read" or node.get("idempotent"):
            return None  # repeating it is harmless
        if cp["state"] in (RUNNING, CANCELLED, WAITING) and (cp.get("attempts") or 0) > 0:
            return "it was interrupted in an earlier execution: the effect may already have happened"
        if cp["state"] == SUCCEEDED:  # (its arguments differ, or it would have been restored)
            return "it already ran in an earlier execution with different arguments"
        return None

    async def replay_miss(self, node: dict, rec: NodeRecord, cp: dict | None, h: str) -> dict:
        """Replay of a node without a matching successful checkpoint: reproduce a recorded failure, or diverge."""
        sid = node["id"]
        if cp is not None and cp["state"] == FAILED and cp.get("args_hash") == h:
            error = cp.get("error") or {"type": "RuntimeError", "message": "failed", "step": sid, "attempt": 0}
            rec.restored, rec.attempts = True, cp.get("attempts") or 0
            if node.get("on_failure") == "continue":
                self.finish(rec, FAILED, error, continued=True, restored=True)
                return {sid: None, OUTCOME + sid: {"error": error}}
            self.finish(rec, FAILED, error, restored=True)
            raise StepFailed(rec.path, AELRuntimeError(error["message"], type=error["type"]),
                             error.get("attempt", 0))
        unfinished = cp is None or cp["state"] not in (SUCCEEDED, FAILED)
        if self.opts.original_status == "failed" and unfinished:
            # the recorded run stopped before this node finished: wait for the recorded failure to cancel it
            fut = asyncio.get_running_loop().create_future()
            self.parked.append(fut)
            await fut
        if cp is None:
            why = "the recording has no checkpoint for it"
        elif cp.get("args_hash") != h:
            why = "its arguments differ from the recording"
        else:
            why = f"it was recorded as {cp['state']}"
        raise self.fail(rec, ReplayDiverged(f"replay diverged at {rec.path}: {why}"))

    async def step(self, node: dict, rec: NodeRecord, scope: Mapping[str, Any], prefix: str) -> dict:
        self.start(rec, announce=False)  # announced once it is known that it executes
        sid = node["id"]
        try:
            args = {k: self.evaluator.eval(v, scope) for k, v in node["args"].items()}
        except EvaluationError as exc:
            raise self.fail(rec, exc) from None
        if scope.get(READ_ONLY) and node["effect"] != "read":
            raise self.fail(rec, PermissionDenied(f"{rec.call} has effect '{node['effect']}', which a read_only "
                                                  "workflow may not use"))
        rec.args_hash = h = args_hash(args)
        cp = self.checkpoints.get(rec.path)
        if cp is not None and cp["state"] == SUCCEEDED and cp.get("args_hash") == h:
            return self.restore(rec, cp, {sid: cp.get("result"), OUTCOME + sid: {"error": None}})
        if self.mode == "replay":
            return await self.replay_miss(node, rec, cp, h)
        self.announce(rec)
        if node["call"]["type"] == "capability":
            forced = self.forced_approval(node, cp)
            if forced and cp is not None:
                rec.attempts = cp.get("attempts") or 0  # keep the evidence if the run pauses again
            try:
                await self.approve(node, rec, args, h, forced)
            except PermissionDenied as exc:
                raise self.fail(rec, exc) from None
        retry = node["retry"]
        attempts = max(1, retry["attempts"])
        types = self.doc.get("types", {})
        for attempt in range(1, attempts + 1):
            rec.attempts = attempt
            self.checkpoint(rec)  # attempts > 0 marks that the effect may have started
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
            if self.opts.keep_results or self.execution:
                rec.result = result  # a stored run needs results to resume and replay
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
        narrowed = self.narrow(agent["permissions"], {"input": args}, perms) if agent.get("permissions") else perms
        read_only = bool(scope.get(READ_ONLY)) or (agent.get("permissions") or {}).get("preset") == "read_only"
        return await run_agent(self, agent, args, path, timeout, narrowed, read_only)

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
        if self.opts.dry_run:
            if self.rt.bindings.source_of(call["name"], call["version"]) != "synthesized":
                raise AELRuntimeError(f"a dry run may only call synthesized implementations, not {call['ref']}",
                                      type="InternalError")
            requirements = []  # sample values say nothing about real resources
        for req in requirements:
            targets = args.get(req["target"]) if req.get("target") else None
            for target in (targets if isinstance(targets, list) else [targets]):
                if not perms.allows(req["scope"], target, self.opts.workdir):
                    on = f" on {target}" if target is not None else ""
                    raise PermissionDenied(f"{call['ref']} needs {req['scope']}{on}, which is not granted "
                                           f"(granted: {perms.describe(req['scope'])})")
        ctx = CallContext(self.run_id, path, call["ref"], attempt, self.emit,
                          self.doc["capabilities"].get(call["ref"], {}), perms, self.opts.workdir,
                          {"max_file_bytes": self.policy.max_file_bytes},
                          f"{self.run_id}:{path}:{args_hash(args)[:16]}", self.policy.models, self.policy)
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


    def verify_key(self, clauses: list[dict], scope: Mapping[str, Any]) -> str:
        """What a verify node depends on: the arguments of its checks and the values of its plain expectations."""
        return args_hash({"verify": [clause_args(self.evaluator, c, scope) if "check" in c
                                     else self.evaluator.eval(c["expect"], scope) for c in clauses]})


def _summarise(args: dict) -> dict:
    """Arguments for an approval prompt: long text shortened."""
    out = {}
    for k, v in args.items():
        text = v if isinstance(v, str) else json.dumps(v, default=str)
        out[k] = text if len(text) <= 200 else text[:197] + "..."
    return out


def clause_args(evaluator: Evaluator, clause: dict, scope: Mapping[str, Any]) -> dict:
    return {k: evaluator.eval(v, scope) for k, v in clause["args"].items()}
