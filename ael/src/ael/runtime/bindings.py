"""Binding capability contracts to implementations.

An implementation is a callable `fn(args: dict, ctx: CallContext)` returning the
result (or an awaitable). Sync implementations run in a worker thread so they
never block the scheduler.

Implementations come from three places:
  - a manifest's `"implementation": "module:function"`, imported only when the
    module is under an allowed prefix (default: `ael.capabilities.impl.`);
  - mocks (`MockProvider`), for tests and dry runs;
  - `Bindings.bind()` in Python.
"""
from __future__ import annotations

import asyncio
import copy
import importlib
import inspect
import os
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from ..ir import iter_nodes
from .errors import CapabilityError, PermissionDenied
from ..permissions import PermissionSet

DEFAULT_ALLOWED_PREFIXES = ("ael.capabilities.impl.",)

Implementation = Callable[[dict, "CallContext"], Any]


@dataclass
class CallContext:
    run_id: str
    node: str
    capability: str
    attempt: int
    emit: Callable[[str, dict], None] = lambda event, data: None
    contract: dict = field(default_factory=dict)
    permissions: PermissionSet = field(default_factory=PermissionSet)
    workdir: str = field(default_factory=os.getcwd)
    limits: dict = field(default_factory=dict)
    # stable across retries and resumes of the same call with the same arguments: pass it to external
    # services that de-duplicate requests
    idempotency_key: str = ""
    models: Any = None  # ael.models.ModelConfig from the policy; None when no models are configured
    policy: Any = None  # the trusted ael.policy.Policy (sandbox and web settings); None outside a run

    def log(self, message: str, **data: Any) -> None:
        self.emit("capability_log", {"node": self.node, "message": message, **data})

    def resolve(self, path: str) -> str:
        """An absolute path for `path`, relative paths taken from the run's working directory."""
        path = os.path.expanduser(str(path))
        return path if os.path.isabs(path) else os.path.join(self.workdir, path)

    def allowed(self, scope: str, path: str) -> bool:
        return self.permissions.allows(scope, path, self.workdir)

    def require(self, scope: str, path: str) -> None:
        """Implementations call this for every extra resource they touch (e.g. files found by a scan)."""
        if not self.allowed(scope, path):
            raise PermissionDenied(f"{self.capability} needs {scope} on {path}, which is not granted "
                                   f"(granted: {self.permissions.describe(scope)})")


class BindingError(Exception):
    pass


class Bindings:
    """Explicit bindings (`bind()`, mocks) take precedence over manifest implementations."""

    def __init__(self) -> None:
        self._impl: dict[str, Implementation] = {}
        self._manifest: dict[str, Implementation] = {}
        self.sources: dict[str, str] = {}

    def bind(self, name: str, fn: Implementation, version: str | None = None, source: str = "python") -> None:
        key = f"{name}@{version}" if version else name
        self._impl[key] = fn
        self.sources[key] = source

    @staticmethod
    def _keys(name: str, version: str) -> tuple[str, ...]:
        return (f"{name}@{version}", f"{name}@{version.split('.')[0]}", name)

    def lookup(self, name: str, version: str) -> Implementation | None:
        for table in (self._impl, self._manifest):
            for key in self._keys(name, version):
                if key in table:
                    return table[key]
        return None

    def source_of(self, name: str, version: str) -> str | None:
        for table in (self._impl, self._manifest):
            for key in self._keys(name, version):
                if key in table:
                    return self.sources.get(key)
        return None

    def bind_contracts(self, contracts: dict[str, dict],
                       allowed_prefixes: tuple[str, ...] = DEFAULT_ALLOWED_PREFIXES) -> None:
        """Bind every contract that names an implementation."""
        for ref, contract in contracts.items():
            target = contract.get("implementation")
            if not target:
                continue
            module_name, _, func_name = target.partition(":")
            if not any(module_name.startswith(p) for p in allowed_prefixes):
                raise BindingError(f"{ref}: implementation module {module_name!r} is not under an allowed prefix "
                                   f"({', '.join(allowed_prefixes)})")
            try:
                fn = getattr(importlib.import_module(module_name), func_name)
            except (ImportError, AttributeError) as exc:
                raise BindingError(f"{ref}: cannot load implementation {target!r}: {exc}") from None
            key = f"{contract['name']}@{contract['version']}"
            self._manifest[key] = fn
            self.sources.setdefault(key, target)

    def missing(self, doc: dict, workflow: str) -> list[str]:
        """Capabilities the workflow (and the workflows it calls) would need but that have no implementation."""
        seen_wf: set[str] = set()
        needed: dict[str, None] = {}

        def visit(name: str) -> None:
            if name in seen_wf or name not in doc["workflows"]:
                return
            seen_wf.add(name)
            for node in iter_nodes(doc["workflows"][name]["graph"]):
                if node["kind"] == "step":
                    call = node["call"]
                    if call["type"] == "capability":
                        needed[call["ref"]] = None
                    elif call["type"] == "workflow":
                        visit(call["name"])
                    elif call["type"] == "agent":
                        agent = doc["workflows"][name]["agents"].get(call["name"]) or doc["agents"].get(call["name"])
                        if agent and agent.get("workflow"):
                            visit(agent["workflow"])
                        elif agent:  # model-backed: every tool it may call
                            needed.update(dict.fromkeys(agent.get("tools", [])))
                for clause in node.get("verify", []) + node.get("clauses", []):
                    if "check" in clause:
                        needed[clause["check"]["ref"]] = None

        visit(workflow)
        return [ref for ref in needed if self.lookup(*ref.split("@")) is None]


async def invoke(fn: Implementation, args: dict, ctx: CallContext) -> Any:
    if inspect.iscoroutinefunction(fn):
        return await fn(args, ctx)
    result = await asyncio.to_thread(fn, args, ctx)
    if inspect.isawaitable(result):
        return await result
    return result


# ---------------------------------------------------------------- mocks

MOCK_KEYS = {"result", "results", "error", "times", "then", "by", "cases", "delay_ms"}
TEMPLATE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class MockProvider:
    """Canned capability results, for tests and dry runs.

    Spec, per capability name:
      {"result": V}                       always V
      {"results": [V1, V2]}               one per call; the last one repeats
      {"error": {...}, "times": N, "then": {...}}   fail the first N calls (default: always)
      {"by": "arg", "cases": {"value": {...}, "*": {...}}}   choose by an argument's value
      "delay_ms": N                       wait before answering (any form)
    String values may use {{arg}} to insert an argument; a string that is only
    {{arg}} keeps the argument's type.
    """

    def __init__(self, spec: dict):
        if not isinstance(spec, dict):
            raise BindingError("a mock file must map capability names to mock specs")
        for name, s in spec.items():
            self._validate(name, s)
        self.spec = spec
        self.calls: dict[str, int] = {}

    def _validate(self, where: str, s: Any) -> None:
        if not isinstance(s, dict):
            raise BindingError(f"mock {where}: expected an object")
        unknown = set(s) - MOCK_KEYS
        if unknown:
            raise BindingError(f"mock {where}: unknown keys {', '.join(sorted(unknown))}")
        forms = [k for k in ("result", "results", "error", "cases") if k in s]
        if len(forms) != 1:
            raise BindingError(f"mock {where}: give exactly one of result, results, error, cases")
        if "cases" in s:
            if "by" not in s:
                raise BindingError(f"mock {where}: cases needs `by` (the argument to switch on)")
            for k, sub in s["cases"].items():
                self._validate(f"{where}.cases[{k!r}]", sub)
        if "then" in s:
            self._validate(f"{where}.then", s["then"])

    def bind_into(self, bindings: Bindings) -> None:
        for name in self.spec:
            bindings.bind(name, self._make(name), source="mock")

    def _make(self, name: str):
        async def call(args: dict, ctx: CallContext) -> Any:
            n = self.calls.get(name, 0)
            self.calls[name] = n + 1
            return await self._answer(self.spec[name], args, n, name)

        return call

    async def _answer(self, s: dict, args: dict, n: int, where: str) -> Any:
        if s.get("delay_ms"):
            await asyncio.sleep(s["delay_ms"] / 1000)
        if "cases" in s:
            key = str(args.get(s["by"]))
            sub = s["cases"].get(key, s["cases"].get("*"))
            if sub is None:
                raise CapabilityError(f"mock {where}: no case for {s['by']}={key!r}", type="MockMissing",
                                      retryable=False)
            return await self._answer(sub, args, n, where)
        if "error" in s:
            times = s.get("times")
            if times is None or n < times:
                err = s["error"]
                raise CapabilityError(err.get("message", "mock failure"), type=err.get("type", "MockError"),
                                      retryable=err.get("retryable", True))
            if "then" in s:
                return await self._answer(s["then"], args, n - times, where)
            raise CapabilityError(f"mock {where}: no answer after {times} failures", type="MockMissing",
                                  retryable=False)
        if "results" in s:
            seq = s["results"]
            return _fill(copy.deepcopy(seq[min(n, len(seq) - 1)]), args)
        return _fill(copy.deepcopy(s["result"]), args)


def _fill(value: Any, args: dict) -> Any:
    if isinstance(value, str):
        whole = TEMPLATE.fullmatch(value)
        if whole:
            return args.get(whole.group(1))
        return TEMPLATE.sub(lambda m: str(args.get(m.group(1), "")), value)
    if isinstance(value, list):
        return [_fill(v, args) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v, args) for k, v in value.items()}
    return value
