"""Resume and replay of stored runs.

resume: run the stored IR again under the same run id. Every step that already
    SUCCEEDED with the same arguments is taken from its checkpoint; the rest
    executes. A step with a non-idempotent effect that was interrupted (or that
    ran before with different arguments) needs approval again.
replay: run the stored IR under a new run id (mode `replay`, parent = the
    original) taking every result from checkpoints. Nothing is called, so a
    replay has no side effects; it shows that the recording is complete and
    that the workflow is deterministic over it.
"""
from __future__ import annotations

import dataclasses

from ..store.base import Store, StoreError, canonical
from .bindings import Bindings
from .engine import RunOptions, RunResult, Runtime

RESUMABLE = ("failed", "cancelled", "waiting")
REPLAYABLE = ("succeeded", "failed")


def load_run(store: Store, run_id: str) -> dict:
    run = store.get_run(run_id)
    if run is None:
        raise StoreError(f"no run {run_id!r} in the store")
    return run


def checkpoints(store: Store, run_id: str) -> dict[str, dict]:
    return {n["path"]: n for n in store.nodes(run_id)}


async def resume(store: Store, run_id: str, bindings: Bindings, options: RunOptions,
                 force: bool = False) -> RunResult:
    run = load_run(store, run_id)
    if run["mode"] == "replay":
        raise StoreError(f"run {run['run_id']} is a replay; replays are not resumed")
    if run["status"] == "succeeded":
        raise StoreError(f"run {run['run_id']} already succeeded: nothing to resume (`ael replay` re-checks it)")
    if run["status"] == "running" and not force:
        raise StoreError(f"run {run['run_id']} is marked running: if its process died, resume with --force; "
                         "two processes must never execute the same run")
    opts = dataclasses.replace(options, store=store, run_id=run["run_id"], mode="resume",
                               checkpoints=checkpoints(store, run["run_id"]), workdir=run["workdir"])
    return await Runtime(run["ir"], bindings, opts).run(run["workflow"], run["inputs"])


@dataclasses.dataclass
class ReplayReport:
    original: dict
    result: RunResult
    differences: list[str]

    @property
    def matches(self) -> bool:
        return not self.differences

    def to_dict(self) -> dict:
        return {"run_id": self.original["run_id"], "replay_run_id": self.result.run_id, "matches": self.matches,
                "differences": self.differences, "status": self.result.status, "outputs": self.result.outputs,
                "error": self.result.error}


async def replay(store: Store, run_id: str, options: RunOptions | None = None) -> ReplayReport:
    run = load_run(store, run_id)
    if run["status"] not in REPLAYABLE:
        raise StoreError(f"run {run['run_id']} is {run['status']}; only finished runs (succeeded or failed) "
                         "can be replayed")
    opts = dataclasses.replace(options or RunOptions(), store=store, run_id=None, mode="replay",
                               parent_run_id=run["run_id"], checkpoints=checkpoints(store, run["run_id"]),
                               original_status=run["status"], workdir=run["workdir"], approver=None)
    result = await Runtime(run["ir"], Bindings(), opts).run(run["workflow"], run["inputs"])
    differences = []
    if result.status != run["status"]:
        differences.append(f"status: recorded {run['status']}, replayed {result.status}")
    if canonical(result.outputs) != canonical(run["outputs"]):
        differences.append("outputs differ")
    recorded_error = run["error"] or {}
    replayed_error = result.error or {}
    for key in ("type", "step"):
        if recorded_error.get(key) != replayed_error.get(key):
            differences.append(f"error {key}: recorded {recorded_error.get(key)!r}, "
                               f"replayed {replayed_error.get(key)!r}")
    return ReplayReport(run, result, differences)
