"""Natural language -> checked AEL source.

    1. Ask the model for a complete AEL file (system prompt: reference + catalog).
    2. Parse and check it. If there are errors, send them back (code, line, message, hint) and ask for the whole
       corrected file. Repeat up to `max_repairs` times.
    3. If it still does not compile, ask for a JSON outline under a JSON Schema the server enforces, render it to
       source and check that, with the same number of repairs.

The result is source text and its diagnostics, never an executed workflow:
running it is a separate, explicit step under the operator's policy. Model output
is treated as untrusted input throughout.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Callable

from ..capabilities import Registry
from ..checker import check_source
from ..models import ModelConfig
from ..models import client
from ..runtime.errors import CapabilityError
from . import fallback
from .prompt import extract_source, repair_prompt, system_prompt, task_prompt


@dataclass
class Attempt:
    mode: str  # source | outline
    round: int  # 0 = first try, then repairs
    source: str
    errors: list[dict]
    warnings: list[dict]
    seconds: float
    output_tokens: int = 0
    note: str = ""

    def to_dict(self) -> dict:
        return {"mode": self.mode, "round": self.round, "errors": self.errors, "warnings": self.warnings,
                "seconds": self.seconds, "output_tokens": self.output_tokens,
                **({"note": self.note} if self.note else {}), "source": self.source}


@dataclass
class DraftResult:
    task: str
    ok: bool
    source: str | None  # the last source tried (the accepted one when ok)
    attempts: list[Attempt] = field(default_factory=list)
    model: str = ""
    workflows: list[str] = field(default_factory=list)

    @property
    def used_fallback(self) -> bool:
        return any(a.mode == "outline" for a in self.attempts)

    @property
    def repairs(self) -> int:
        return max(0, len(self.attempts) - 1)

    @property
    def errors(self) -> list[dict]:
        return self.attempts[-1].errors if self.attempts else []

    def to_dict(self) -> dict:
        return {"task": self.task, "ok": self.ok, "model": self.model, "workflows": self.workflows,
                "used_fallback": self.used_fallback, "repairs": self.repairs, "source": self.source,
                "errors": self.errors, "attempts": [a.to_dict() for a in self.attempts]}


def check(source: str, registry: Registry) -> tuple[list[dict], list[dict], list[str]]:
    result = check_source(source, registry)
    errors = [d.to_dict() for d in result.diagnostics.errors]
    warnings = [d.to_dict() for d in result.diagnostics.warnings]
    if not errors and not result.module.workflows:
        errors.append({"code": "P0001", "severity": "error", "message": "the file has no workflow",
                       "line": 1, "col": 1, "hint": "write one `workflow name { ... }`"})
    for wf in result.module.workflows if not errors else []:
        if not wf.body:
            errors.append({"code": "P0003", "severity": "error", "message": f"workflow {wf.name} does nothing",
                           "line": wf.span.line, "col": wf.span.col, "hint": "add the steps the task needs"})
    return errors, warnings, [w.name for w in result.module.workflows]


def draft(task: str, registry: Registry, models: ModelConfig, *, role: str = "default", max_repairs: int = 2,
          use_fallback: bool = True, policy_hint: str | None = None, max_tokens: int = 2048,
          think: bool | None = None, on_attempt: Callable[[Attempt], None] | None = None) -> DraftResult:
    if not task.strip():
        raise ValueError("the task is empty")
    spec = models.role(role)
    system = system_prompt(registry)
    user = task_prompt(task, policy_hint)
    result = DraftResult(task, False, None, model=spec.model)

    def ask(messages: list[dict], schema: dict | None, round_no: int):
        return client.chat(spec, messages, allow_remote=models.allow_remote, schema=schema, max_tokens=max_tokens,
                           seed=models.seed + round_no, think=False if think is None and spec.think is None
                           else (think if think is not None else spec.think))

    def record(attempt: Attempt, workflows: list[str]) -> bool:
        result.attempts.append(attempt)
        result.source = attempt.source
        if on_attempt is not None:
            on_attempt(attempt)
        if not attempt.errors:
            result.ok, result.workflows = True, workflows
            return True
        return False

    # 1-2: free-form source, repaired
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    for round_no in range(max_repairs + 1):
        started = time.monotonic()
        reply = ask(messages, None, round_no)
        source = extract_source(reply.text)
        errors, warnings, workflows = check(source, registry)
        note = "" if reply.finished else "the reply was cut off by the token limit"
        if record(Attempt("source", round_no, source, errors, warnings, round(time.monotonic() - started, 2),
                          reply.output_tokens, note), workflows):
            return result
        # keep the context small: the task, the last attempt and its errors
        messages = [{"role": "system", "content": system}, {"role": "user", "content": user},
                    {"role": "assistant", "content": f"```ael\n{source}```"},
                    {"role": "user", "content": repair_prompt(errors, source)}]

    if not use_fallback:
        return result

    # 3: a JSON outline under a schema, rendered to source
    outline_system = system + fallback.SYSTEM_SUFFIX
    messages = [{"role": "system", "content": outline_system}, {"role": "user", "content": user}]
    for round_no in range(max_repairs + 1):
        started = time.monotonic()
        reply = ask(messages, fallback.SCHEMA, 100 + round_no)
        try:
            outline = json.loads(reply.text)
            source = fallback.render(outline)
            errors, warnings, workflows = check(source, registry)
            note = ""
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            outline, source, warnings, workflows = None, reply.text, [], []
            errors = [{"code": "P0002", "severity": "error", "message": f"the outline is not usable: {exc}",
                       "line": 1, "col": 1, "hint": None}]
            note = "outline did not parse"
        if record(Attempt("outline", round_no, source, errors, warnings, round(time.monotonic() - started, 2),
                          reply.output_tokens, note), workflows):
            return result
        messages = [{"role": "system", "content": outline_system}, {"role": "user", "content": user},
                    {"role": "assistant", "content": reply.text},
                    {"role": "user", "content": "The outline rendered to this AEL file:\n```ael\n" + source + "```\n"
                     + repair_prompt(errors, source).replace("Reply with the whole corrected file in a ```ael code block.",
                                                     "Reply with the corrected JSON outline.")}]
    return result


__all__ = ["Attempt", "DraftResult", "check", "draft", "CapabilityError"]
