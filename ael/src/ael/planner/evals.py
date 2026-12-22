"""The planner eval set: how often does a model produce a workflow that compiles, does the job and runs?"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Callable

from ..capabilities import Registry
from ..checker import check_source
from ..ir import iter_nodes, lower
from ..policy import Policy
from ..runtime import RunOptions, Runtime
from ..runtime.errors import CapabilityError
from .planner import DraftResult, draft
from .synth import sample_inputs, synth_bindings


def load_tasks(path: str | None = None) -> list[dict]:
    text = Path(path).read_text(encoding="utf-8") if path else \
        (resources.files("ael.planner") / "eval_tasks.json").read_text(encoding="utf-8")
    data = json.loads(text)
    tasks = data["tasks"] if isinstance(data, dict) else data
    for t in tasks:
        if not isinstance(t, dict) or not t.get("id") or not t.get("task"):
            raise ValueError("every eval task needs an id and a task")
    return tasks


def used_capabilities(doc: dict) -> set[str]:
    used = set()
    for wf in doc["workflows"].values():
        for node in iter_nodes(wf["graph"]):
            if node["kind"] == "step" and node["call"]["type"] == "capability":
                used.add(node["call"]["name"])
            for clause in node.get("clauses", []) + node.get("verify", []) if node["kind"] in ("step", "verify") \
                    else []:
                if "check" in clause:
                    used.add(clause["check"]["name"])
    return used


def dry_run(source: str, registry: Registry) -> tuple[bool, str]:
    """Run every workflow-of-the-file's first workflow on synthesized results. Nothing real is touched."""
    result = check_source(source, registry)
    doc = lower(result, source)
    name = next(iter(doc["workflows"]))
    wf = doc["workflows"][name]
    options = RunOptions(policy=Policy.permissive(registry.scopes()), workdir="/nonexistent", timeout_ms=10_000,
                         dry_run=True)
    run = Runtime(doc, synth_bindings(doc), options).run_sync(name, sample_inputs(wf, doc.get("types", {})))
    if run.ok:
        return True, ""
    err = run.error or {}
    return False, f"{err.get('type')} at {err.get('step')}: {err.get('message')}"


@dataclass
class TaskResult:
    id: str
    passed: bool
    compiled: bool
    uses_ok: bool
    dry_run_ok: bool
    missing: list[str] = field(default_factory=list)
    forbidden: list[str] = field(default_factory=list)
    dry_run_error: str = ""
    attempts: int = 0
    used_fallback: bool = False
    seconds: float = 0.0
    error: str = ""
    draft: DraftResult | None = None

    def to_dict(self) -> dict:
        d = {k: v for k, v in self.__dict__.items() if k != "draft"}
        if self.draft is not None:
            d["source"] = self.draft.source
            d["errors"] = self.draft.errors
        return d


def score(task: dict, d: DraftResult, registry: Registry) -> TaskResult:
    r = TaskResult(task["id"], False, d.ok, False, False, attempts=len(d.attempts), used_fallback=d.used_fallback,
                   seconds=round(sum(a.seconds for a in d.attempts), 2), draft=d)
    if not d.ok:
        return r
    doc = lower(check_source(d.source, registry), d.source)
    used = used_capabilities(doc)
    r.missing = [u for u in task.get("uses", []) if not any(alt in used for alt in u.split("|"))]
    r.forbidden = sorted(used & set(task.get("forbid", [])))
    r.uses_ok = not r.missing and not r.forbidden
    r.dry_run_ok, r.dry_run_error = dry_run(d.source, registry)
    r.passed = r.compiled and r.uses_ok and r.dry_run_ok
    return r


def run_eval(tasks: list[dict], registry: Registry, models, *, role: str = "default", max_repairs: int = 2,
             use_fallback: bool = True, on_result: Callable[[TaskResult], None] | None = None) -> dict:
    results: list[TaskResult] = []
    started = time.monotonic()
    for task in tasks:
        try:
            d = draft(task["task"], registry, models, role=role, max_repairs=max_repairs, use_fallback=use_fallback)
            r = score(task, d, registry)
        except CapabilityError as exc:
            r = TaskResult(task["id"], False, False, False, False, error=f"{exc.type}: {exc.message}")
        results.append(r)
        if on_result is not None:
            on_result(r)
    n = len(results) or 1
    return {
        "model": models.role(role).model,
        "tasks": len(results),
        "passed": sum(r.passed for r in results),
        "compiled": sum(r.compiled for r in results),
        "uses_ok": sum(r.uses_ok for r in results),
        "dry_run_ok": sum(r.dry_run_ok for r in results),
        "first_try": sum(r.compiled and r.attempts == 1 for r in results),
        "used_fallback": sum(r.used_fallback for r in results),
        "mean_attempts": round(sum(r.attempts for r in results) / n, 2),
        "seconds": round(time.monotonic() - started, 1),
        "results": [r.to_dict() for r in results],
    }
