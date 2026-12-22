"""Model-backed agents: a local model works toward an objective with a fixed set of tools.

The loop is driven by the runtime, not by the model. Each turn is one model
call whose reply is constrained by a JSON Schema to either a call of one of
the agent's tools, with arguments typed from the tool's contract, or a final
result of the agent's output type. On the last allowed turn, and once the tool
call budget is spent, the schema offers only the result.

Everything the model asks for is untrusted input:

- a tool call is checked against the tool's contract and then executed as an
  ordinary step (`<step>/toolN`): the same permission checks against the actual
  arguments, approvals, read_only rule, timeout and checkpoint as any step. It
  can pause the run for approval; resume continues the agent where it stopped;
- errors, denials and contract mismatches are reported back to the model as
  observations, not hidden, and count against its turns;
- the result is checked against the output type before it is returned.

Each model turn (`<step>/turnN`) is checkpointed with a hash of the model and
the whole conversation so far, so resume and replay reuse it rather than asking
the model again, and a replay whose conversation differs diverges.
"""
from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

from ..models import client
from ..models.schema import fit, json_schema
from ..store.base import args_hash
from .errors import (AELRuntimeError, CapabilityError, ImplementationMissing, InputError, LimitExceeded,
                     StepFailed, StepTimeout)
from .evaluator import OUTCOME
from .values import conforms

if TYPE_CHECKING:
    from ..permissions import PermissionSet
    from .engine import _Run

OBSERVATION_CHARS = 4000  # longer tool results are cut, with a marker that says so
TURN_TOKENS = 2048  # per reply; a reply cut off at this length is reported to the model

SYSTEM = """You are an agent inside an AEL workflow. Work toward the objective using only the tools listed.

Each turn, reply with one JSON object and nothing else:
- to call a tool: {"action": "call", "tool": "<tool name>", "args": {<arguments>}}
- to finish: {"action": "finish", "result": <the result>}

After a call, the next message gives you the tool's result or its error. Call one tool per turn. Use only
values from the objective, the inputs and earlier tool results: never invent paths, names or data. Finish as
soon as you can. If a tool fails, try another way or finish with the best result you have."""


def role_name(model: str | None) -> str:
    """`model: local.reasoning` names the policy's model role `reasoning`; `model: reasoning` too."""
    if not model:
        return "default"
    return model.split(".", 1)[1] if model.startswith("local.") else model


def type_text(t: Any, types: dict, depth: int = 0) -> str:
    """An IR type as AEL source, records expanded one level, for the prompt."""
    if isinstance(t, str):
        return t
    if "optional" in t:
        return type_text(t["optional"], types, depth) + "?"
    if "list" in t:
        return f"List<{type_text(t['list'], types, depth)}>"
    if "map" in t:
        return f"Map<{type_text(t['map'][0], types, depth)}, {type_text(t['map'][1], types, depth)}>"
    name = t.get("record")
    fields = types.get(name, {}).get("fields", {}) if name else t.get("fields", {})
    if depth > 0:
        return name or "{...}"
    inner = ", ".join(f"{k}: {type_text(v, types, depth + 1)}" for k, v in fields.items())
    return f"{name + ' ' if name else ''}{{{inner}}}"


def truncate(text: str, limit: int = OBSERVATION_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[truncated: {limit} of {len(text)} characters shown]"


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


class Tool:
    def __init__(self, ref: str, contract: dict, signature: dict):
        self.ref = ref
        self.contract = contract
        self.name = contract["name"]
        self.inputs: dict[str, Any] = signature.get("input", {})
        self.output: Any = signature.get("output", "Any")

    def describe(self, types: dict) -> str:
        params = []
        for pname, ptype in self.inputs.items():
            spec = self.contract["input"].get(pname, {})
            text = f"{pname}: {type_text(ptype, types, 1)}"
            if not spec.get("required"):
                text += f" = {dumps(spec.get('default'))}" if spec.get("default") is not None else " (optional)"
            if spec.get("description"):
                text += f"  // {spec['description']}"
            params.append(text)
        lines = [f"- {self.name}: {self.contract.get('description', '')} (effect: {self.contract['effect']})",
                 "  args: " + ("; ".join(params) or "none"),
                 "  returns: " + type_text(self.output, types)]
        return "\n".join(lines)

    def args_schema(self, types: dict) -> dict:
        props = {k: json_schema(t, types) for k, t in self.inputs.items()}
        required = [k for k in self.inputs if self.contract["input"].get(k, {}).get("required")]
        return {"type": "object", "properties": props, "required": required, "additionalProperties": False}

    def check_args(self, args: Any, types: dict) -> tuple[dict, str | None]:
        """The arguments with contract defaults filled in, or a problem to report to the model."""
        if not isinstance(args, dict):
            return {}, "args must be an object"
        unknown = sorted(set(args) - set(self.inputs))
        if unknown:
            return {}, f"{self.name} has no argument {', '.join(unknown)}; it takes {', '.join(self.inputs)}"
        out: dict[str, Any] = {}
        for pname, ptype in self.inputs.items():
            spec = self.contract["input"].get(pname, {})
            if pname in args and args[pname] is not None:
                value = fit(args[pname], ptype, types)
            elif spec.get("required"):
                return {}, f"{self.name} needs the argument '{pname}'"
            else:
                value = spec.get("default")
            problem = conforms(value, ptype, types, f"argument '{pname}'") if value is not None else None
            if problem:
                return {}, problem
            out[pname] = value
        return out, None

    def node(self, node_id: str, args: dict) -> dict:
        """A step node for one call, as the compiler would lower `step toolN { use <tool> ... }`."""
        c = self.contract
        timeout = c.get("timeout")
        return {
            "id": node_id, "kind": "step",
            "call": {"type": "capability", "ref": self.ref, "name": c["name"], "version": c["version"]},
            "args": {k: {"lit": v} for k, v in args.items()},
            "effect": c["effect"], "idempotent": c["idempotent"],
            "requirements": [{"scope": p["scope"], "effect": c["effect"], **({"target": p["target"]} if p.get("target")
                                                                             else {})} for p in c["permissions"]],
            "resources": list(c.get("resources") or []),
            "timeout_ms": int(timeout[:-2]) if isinstance(timeout, str) and timeout.endswith("ms") else None,
            "retry": {"attempts": 1, "backoff": "fixed", "delay_ms": 0, "max_delay_ms": 0, "on": []},
            "on_failure": "continue", "verify": [], "result_type": self.output,
        }


class AgentLoop:
    def __init__(self, run: "_Run", agent: dict, args: dict, path: str, perms: "PermissionSet", read_only: bool):
        self.run = run
        self.agent = agent
        self.name = agent["name"]
        self.path = path
        self.perms = perms
        self.read_only = read_only
        self.types = self.evaluated_types(run)
        self.output = agent.get("output") or "String"
        self.role_name = role_name(agent.get("model"))
        self.inputs = self.prepare_inputs(args)
        caps = run.doc.get("capabilities", {})
        sigs = agent.get("tool_types") or {}
        self.tools = {}
        for ref in agent.get("tools", []):
            if ref not in caps or ref not in sigs:
                raise AELRuntimeError(f"agent {self.name}: tool {ref} is not pinned in the IR", type="InternalError")
            tool = Tool(ref, caps[ref], sigs[ref])
            self.tools[tool.name] = tool
        budget = agent.get("budget") or {}
        self.max_turns = min(agent.get("max_iterations") or 3, budget.get("model_calls") or 10 ** 6)
        self.max_tool_calls = budget.get("tool_calls")
        self.max_tokens = budget.get("tokens")
        self.tokens = 0
        self.tool_calls = 0

    # ------------------------------------------------------------ setup
    @staticmethod
    def evaluated_types(run: "_Run") -> dict:
        """The IR's record types with their defaults evaluated (the IR keeps them as expressions)."""
        out = {}
        for name, entry in run.doc.get("types", {}).items():
            if entry.get("defaults"):
                entry = {**entry, "defaults": {k: run.evaluator.eval(v, {}) for k, v in entry["defaults"].items()}}
            out[name] = entry
        return out

    def prepare_inputs(self, args: dict) -> dict:
        declared = self.agent.get("inputs") or {}
        unknown = sorted(set(args) - set(declared))
        if unknown:
            raise InputError(f"agent {self.name} has no input {', '.join(unknown)}; "
                             f"it takes: {', '.join(declared) or 'no inputs'}")
        out = {}
        for name, spec in declared.items():
            value = args.get(name)
            if value is None and spec.get("required"):
                raise InputError(f"missing required input '{name}' for agent {self.name}")
            problem = conforms(value, spec["type"], self.types, f"input '{name}'")
            if problem:
                raise InputError(problem)
            out[name] = value
        return out

    def text(self, key: str) -> str | None:
        expr = self.agent.get(key)
        if expr is None:
            return None
        value = self.run.evaluator.eval(expr, {"input": self.inputs})
        if value is None:
            return None
        if isinstance(value, list):
            return "\n".join(f"- {v}" if isinstance(v, str) else f"- {dumps(v)}" for v in value)
        return value if isinstance(value, str) else dumps(value)

    def messages(self) -> list[dict]:
        system = [SYSTEM, "", "Tools:"]
        system += [t.describe(self.types) for t in self.tools.values()] or ["(none: finish directly)"]
        instructions = self.text("instructions")
        if instructions:
            system += ["", "Instructions:", instructions]
        user = [f"Objective: {self.text('objective')}"]
        context = self.text("context")
        if context:
            user.append(f"Context: {context}")
        if self.inputs:
            user.append(f"Inputs: {dumps(self.inputs)}")
        user.append(f"When you finish, \"result\" must be: {type_text(self.output, self.types)}")
        user.append(f"You have at most {self.max_turns} turn{'s' if self.max_turns != 1 else ''}; "
                    "on the last one you must finish.")
        return [{"role": "system", "content": "\n".join(system)}, {"role": "user", "content": "\n".join(user)}]

    def schema(self, can_call: bool) -> dict:
        finish = {"type": "object", "properties": {"action": {"const": "finish"},
                                                   "result": json_schema(self.output, self.types)},
                  "required": ["action", "result"], "additionalProperties": False}
        options = [{"type": "object",
                    "properties": {"action": {"const": "call"}, "tool": {"const": t.name},
                                   "args": t.args_schema(self.types)},
                    "required": ["action", "tool", "args"], "additionalProperties": False}
                   for t in self.tools.values()] if can_call else []
        return {"anyOf": options + [finish]} if options else finish

    # ------------------------------------------------------------ loop
    async def execute(self) -> Any:
        if (self.agent.get("memory") or "none") != "none":
            raise ImplementationMissing(f"agent {self.name} asks for memory '{self.agent['memory']}'; agent memory "
                                        "is not implemented yet: use memory: none")
        if self.run.opts.dry_run:  # sample values only: neither the model nor the tools are called
            from ..planner.synth import sample
            return sample(self.output, self.types)
        messages = self.messages()
        self.run.emit("agent_started", {"node": self.path, "agent": self.name, "role": self.role_name,
                                        "tools": list(self.tools), "max_turns": self.max_turns})
        problem = ""
        for turn in range(1, self.max_turns + 1):
            last = turn == self.max_turns
            spent = self.max_tool_calls is not None and self.tool_calls >= self.max_tool_calls
            can_call = bool(self.tools) and not last and not spent
            if not can_call and self.tools:
                messages[-1] = {**messages[-1], "content": messages[-1]["content"] + "\n" + (
                    "This is your last turn: finish now." if last else
                    "The tool call budget is spent: finish now.")}
            reply = await self.turn(turn, messages, self.schema(can_call))
            self.tokens += reply["input_tokens"] + reply["output_tokens"]
            if self.max_tokens is not None and self.tokens > self.max_tokens:  # a hard cap: nothing more is done
                raise LimitExceeded(f"agent {self.name} used {self.tokens} tokens, more than its budget of "
                                    f"{self.max_tokens}")
            messages.append({"role": "assistant", "content": reply["text"]})
            action, problem, observation = self.interpret(reply, can_call)
            event = {"node": self.path, "turn": turn, "action": action, "tokens": self.tokens}
            if action == "finish" and not problem:
                self.run.emit("agent_turn", event)
                self.run.emit("agent_finished", {"node": self.path, "turns": turn, "tool_calls": self.tool_calls,
                                                 "tokens": self.tokens})
                return observation
            if action == "call" and not problem:
                tool, args = observation
                event["tool"] = tool.name
                self.run.emit("agent_turn", event)
                observation = await self.call(turn, tool, args)
            else:
                event["problem"] = problem
                self.run.emit("agent_turn", event)
                observation = f"Your reply was not accepted: {problem}"
            messages.append({"role": "user", "content": observation})
        why = f": its last reply was not accepted ({problem})" if problem else ""
        raise LimitExceeded(f"agent {self.name} did not finish within {self.max_turns} turn"
                            f"{'s' if self.max_turns != 1 else ''}{why}")

    def interpret(self, reply: dict, can_call: bool) -> tuple[str, str, Any]:
        """(action, problem, value): the result for finish, (tool, args) for a call; problem is '' if accepted."""
        if not reply["finished"]:
            return "invalid", f"it was cut off at {TURN_TOKENS} tokens; reply more briefly", None
        try:
            data = json.loads(reply["text"])
        except ValueError:
            return "invalid", "it was not JSON", None
        if not isinstance(data, dict) or data.get("action") not in ("call", "finish"):
            return "invalid", 'it needs "action": "call" or "finish"', None
        if data["action"] == "finish":
            if "result" not in data:
                return "finish", 'finish needs a "result"', None
            result = fit(data["result"], self.output, self.types)
            wrong = conforms(result, self.output, self.types, "result")
            return "finish", wrong or "", result
        if not can_call:
            return "call", "no more tool calls are allowed: finish now", None
        tool = self.tools.get(data.get("tool"))
        if tool is None:
            return "call", f"there is no tool {data.get('tool')!r}; the tools are {', '.join(self.tools)}", None
        args, wrong = tool.check_args(data.get("args", {}), self.types)
        return "call", wrong or "", (tool, args)

    def model(self):
        """The policy's model configuration and the agent's role; only needed when the model is really called
        (a replay, or a resume that finds every turn checkpointed, needs no model)."""
        config = self.run.policy.models
        if config is None:
            raise CapabilityError(f"agent {self.name} needs a model, and the policy configures none: add a [models] "
                                  "section to ael.toml (see docs/MODELS.md)", type="ModelUnavailable",
                                  retryable=False)
        return config, config.role(self.role_name)

    async def turn(self, n: int, messages: list[dict], schema: dict) -> dict:
        """One model call, checkpointed. The checkpoint key is the role and the whole conversation, so the same
        conversation is answered from the checkpoint and a different one is asked again (or diverges on replay)."""
        from .engine import SUCCEEDED, NodeRecord

        run = self.run
        rec = NodeRecord(f"{self.path}/turn{n}", "step", call=f"model.{self.role_name}", effect="read",
                         idempotent=True, execution=run.execution)
        run.records[rec.path] = rec
        run.start(rec, announce=False)
        rec.args_hash = h = args_hash({"role": self.role_name, "messages": messages, "schema": schema})
        cp = run.checkpoints.get(rec.path)
        if cp is not None and cp["state"] == SUCCEEDED and cp.get("args_hash") == h:
            run.restore(rec, cp, {})
            return cp["result"]
        if run.mode == "replay":
            await run.replay_miss({"id": f"turn{n}"}, rec, cp, h)  # raises
        run.announce(rec)
        try:
            config, role = self.model()
            size = sum(len(m["content"]) for m in messages)
            if size > role.max_input_chars:
                raise LimitExceeded(f"agent {self.name}: the conversation reached {size} characters, more than role "
                                    f"{role.name} accepts ({role.max_input_chars}, models.max_input_chars)")
        except AELRuntimeError as exc:
            raise run.fail(rec, exc) from None
        rec.attempts = 1
        run.checkpoint(rec)
        think = False if role.think is None else role.think
        sems = [run.resources.setdefault("gpu", asyncio.Semaphore(run.opts.resources.get("gpu", 1)))]
        try:
            async with run.workers:
                for sem in sems:
                    await sem.acquire()
                try:
                    reply = await asyncio.to_thread(client.chat, role, messages, allow_remote=config.allow_remote,
                                                    schema=schema, max_tokens=TURN_TOKENS, seed=config.seed,
                                                    think=think)
                finally:
                    for sem in sems:
                        sem.release()
        except AELRuntimeError as exc:
            raise run.fail(rec, exc, 1) from None
        except Exception as exc:  # pragma: no cover - a bug in the client
            raise run.fail(rec, CapabilityError(f"{type(exc).__name__}: {exc}", type="ModelError"), 1) from None
        run.emit("capability_log", {"node": rec.path, "message": "model call", "role": role.name,
                                    "model": reply.model, "input_tokens": reply.input_tokens,
                                    "output_tokens": reply.output_tokens})
        rec.result = {"text": reply.text, "model": reply.model, "input_tokens": reply.input_tokens,
                      "output_tokens": reply.output_tokens, "finished": reply.finished}
        run.finish(rec, SUCCEEDED, attempts=1)
        return rec.result

    async def call(self, n: int, tool: Tool, args: dict) -> str:
        from .engine import PERMS, READ_ONLY

        self.tool_calls += 1
        node = tool.node(f"tool{n}", args)
        rec = self.run.record(f"{self.path}/tool{n}", node)
        scope = {PERMS: self.perms, READ_ONLY: self.read_only}
        try:
            values = await self.run.step(node, rec, scope, self.path + "/")
        except StepFailed as exc:  # denied by permissions, approval or read_only: the model hears why
            error = exc.error.record(node["id"])
        else:
            error = values[OUTCOME + node["id"]]["error"]
            if error is None:
                return f"Result of {tool.name}:\n" + truncate(dumps(values[node["id"]]))
        return f"{tool.name} failed ({error['type']}): {error['message']}"


async def run_agent(run: "_Run", agent: dict, args: dict, path: str, timeout_ms: int | None,
                    perms: "PermissionSet", read_only: bool) -> Any:
    loop = AgentLoop(run, agent, args, path, perms, read_only)
    limits = [t for t in (timeout_ms, agent.get("timeout_ms")) if t]
    timeout = min(limits) if limits else None
    try:
        return await asyncio.wait_for(loop.execute(), timeout / 1000 if timeout else None)
    except asyncio.TimeoutError:
        raise StepTimeout(f"agent {loop.name} timed out after {timeout} ms", retryable=False) from None
    except StepFailed as exc:  # a model turn failed (or diverged on replay)
        raise AELRuntimeError(f"agent {loop.name} failed at {exc.path}: {exc.error.message}", type=exc.error.type,
                              retryable=False) from None
    except AELRuntimeError as exc:
        exc.retryable = False  # tools may have had effects: never repeated by the calling step's retry
        raise

