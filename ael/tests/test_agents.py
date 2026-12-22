"""Model-backed agents: the turn loop, tools as steps, budgets, approvals, resume and replay."""
import asyncio
import json
import time

import pytest

from ael.capabilities import Registry
from ael.checker import check_source
from ael.ir import lower
from ael.policy import Policy
from ael.runtime import Bindings, RunOptions, Runtime, replay, resume
from ael.store import SQLiteStore
from fake_server import FakeServer

REG = Registry.default()

AGENT = """
agent reader {
  model: local.default
  objective: "Summarise the file ${input.path}"
  instructions: "Be brief."
  tools: [filesystem.read, filesystem.delete]
  input { path: Path }
  output: String
  max_iterations: 4
  BUDGET
}
workflow w {
  input { path: Path = "/d/a.txt" }
  permissions { filesystem.read: ["/d"]  filesystem.delete: ["/d"] }
  step q { use agent.reader path: input.path }
  output { summary = q }
}
"""


def compile_src(src):
    result = check_source(src, REG)
    assert result.ok, [(d.code, d.message) for d in result.diagnostics.errors]
    return lower(result, src)


def agent_doc(budget="", *replace):
    src = AGENT.replace("BUDGET", budget)
    for old, new in replace:
        assert old in src, old
        src = src.replace(old, new)
    return compile_src(src)


ITER = "max_iterations: 4"


class Script:
    """The fake model: answers turn n with replies[n-1] (a dict is sent as JSON)."""

    def __init__(self, server, replies, tokens=(12, 5), delay=0.0):
        self.replies = list(replies)
        self.tokens = tokens
        self.delay = delay
        server.routes["/api/chat"] = self.route

    def route(self, body):
        turn = sum(1 for m in body["messages"] if m["role"] == "assistant")
        if self.delay:
            time.sleep(self.delay)
        reply = self.replies[min(turn, len(self.replies) - 1)]
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return 200, {"model": body["model"], "message": {"role": "assistant", "content": text},
                     "done_reason": "stop", "prompt_eval_count": self.tokens[0], "eval_count": self.tokens[1]}


class Files:
    def __init__(self):
        self.calls = []

    def bindings(self):
        b = Bindings()

        def read(args, ctx):
            self.calls.append(("read", args["path"]))
            if args["path"].endswith("missing.txt"):
                raise FileNotFoundError(args["path"])
            return {"path": args["path"], "content": "cats purr. " * 3, "size": 30}

        def delete(args, ctx):
            self.calls.append(("delete", args["path"]))
            return True

        b.bind("filesystem.read", read)
        b.bind("filesystem.delete", delete)
        return b


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.close()


def policy(server, approvals=None, models=True):
    data = {"permissions": {"filesystem.read": ["/d"], "filesystem.delete": ["/d"]}}
    if models:
        data["models"] = {"url": server.url, "options": {"num_ctx": 8192}, "roles": {"default": "chat:1"}}
    if approvals:
        data["approvals"] = {"effects": approvals}
    return Policy.from_dict(data, base="/", source="test")


def go(doc, server, files=None, inputs=None, **kw):
    kw.setdefault("policy", policy(server))
    return Runtime(doc, (files or Files()).bindings(), RunOptions(workdir="/", **kw)).run_sync("w", inputs or {})


READ = {"action": "call", "tool": "filesystem.read", "args": {"path": "/d/a.txt"}}
DONE = {"action": "finish", "result": "Cats purr."}


def test_agent_calls_a_tool_then_finishes(server):
    Script(server, [READ, DONE])
    files = Files()
    r = go(agent_doc(), server, files)
    assert r.ok, r.error
    assert r.outputs == {"summary": "Cats purr."} and files.calls == [("read", "/d/a.txt")]
    assert [p for p in r.nodes if p.startswith("q/")] == ["q/turn1", "q/tool1", "q/turn2"]
    assert all(r.nodes[p].state == "SUCCEEDED" for p in ("q", "q/turn1", "q/tool1", "q/turn2"))
    assert r.nodes["q/tool1"].call.startswith("filesystem.read@") and r.nodes["q/turn1"].call == "model.default"
    first, second = server.bodies("/api/chat")
    assert first["options"] == {"num_ctx": 8192, "temperature": 0.0, "seed": 0, "num_predict": 2048}
    assert "keep_alive" not in first and first["think"] is False
    system, user = first["messages"]
    assert "filesystem.read: Read a text file. (effect: read)" in system["content"] and "Be brief." in system["content"]
    assert "Objective: Summarise the file /d/a.txt" in user["content"] and "at most 4 turns" in user["content"]
    tools = [o["properties"]["tool"]["const"] for o in first["format"]["anyOf"] if "tool" in o["properties"]]
    assert tools == ["filesystem.read", "filesystem.delete"]
    read_args = first["format"]["anyOf"][0]["properties"]["args"]
    assert read_args["required"] == ["path"] and read_args["properties"]["path"] == {"type": "string"}
    observation = second["messages"][-1]["content"]
    assert observation.startswith("Result of filesystem.read:") and "cats purr" in observation
    turns = [e for e in r.events if e["event"] == "agent_turn"]
    assert [(t["action"], t.get("tool")) for t in turns] == [("call", "filesystem.read"), ("finish", None)]
    assert turns[-1]["tokens"] == 34


def test_the_last_turn_and_a_spent_tool_budget_offer_only_finish(server):
    Script(server, [READ, DONE])
    r = go(agent_doc("budget { tool_calls: 1 }"), server)
    assert r.ok, r.error
    second = server.bodies("/api/chat")[1]
    assert "anyOf" not in second["format"] and second["format"]["properties"]["action"] == {"const": "finish"}
    assert second["messages"][-1]["content"].endswith("The tool call budget is spent: finish now.")
    server.requests.clear()
    Script(server, [DONE])
    r = go(agent_doc("", (ITER, "max_iterations: 1")), server)
    assert r.ok and "anyOf" not in server.bodies("/api/chat")[0]["format"]
    assert "last turn" in server.bodies("/api/chat")[0]["messages"][-1]["content"]


def test_bad_replies_are_reported_back_to_the_model(server):
    Script(server, ["not json",
                    {"action": "call", "tool": "shell.exec", "args": {}},
                    {"action": "call", "tool": "filesystem.read", "args": {"path": 3}},
                    DONE])
    files = Files()
    r = go(agent_doc("", (ITER, "max_iterations: 5")), server, files)
    assert r.ok, r.error
    observations = [m["content"] for m in server.bodies("/api/chat")[-1]["messages"] if m["role"] == "user"][1:]
    assert observations == ["Your reply was not accepted: it was not JSON",
                            "Your reply was not accepted: there is no tool 'shell.exec'; the tools are "
                            "filesystem.read, filesystem.delete",
                            "Your reply was not accepted: argument 'path' should be Path, got Int 3"]
    assert files.calls == []  # nothing ran on a rejected call


def test_tool_errors_and_permission_denials_go_back_to_the_model(server):
    Script(server, [{"action": "call", "tool": "filesystem.read", "args": {"path": "/etc/passwd"}},
                    {"action": "call", "tool": "filesystem.read", "args": {"path": "/d/missing.txt"}},
                    DONE])
    files = Files()
    r = go(agent_doc(), server, files)
    assert r.ok, r.error
    assert files.calls == [("read", "/d/missing.txt")]  # /etc/passwd was refused before the call
    assert r.nodes["q/tool1"].state == "FAILED" and r.nodes["q/tool1"].error["type"] == "PermissionDenied"
    observations = [m["content"] for m in server.bodies("/api/chat")[-1]["messages"] if m["role"] == "user"][1:]
    assert observations[0].startswith("filesystem.read failed (PermissionDenied): ")
    assert "/etc/passwd" in observations[0]
    assert observations[1].startswith("filesystem.read failed (ImplementationError): FileNotFoundError")


def test_agent_permissions_narrow_the_callers(server):
    doc = compile_src(AGENT.replace("BUDGET", 'permissions { filesystem.read: ["/d/public"] '
                                              'filesystem.delete: ["/d/public"] }'))
    Script(server, [READ, DONE])
    files = Files()
    r = go(doc, server, files)
    assert r.ok and files.calls == []  # the caller may read /d, the agent only /d/public
    assert r.nodes["q/tool1"].error["type"] == "PermissionDenied"


def test_long_tool_results_are_truncated_with_a_marker(server):
    Script(server, [READ, DONE])
    files = Files()
    b = files.bindings()
    b.bind("filesystem.read", lambda args, ctx: {"path": args["path"], "content": "x" * 9000, "size": 9000})
    r = Runtime(agent_doc(), b, RunOptions(workdir="/", policy=policy(server))).run_sync("w", {})
    assert r.ok
    observation = server.bodies("/api/chat")[1]["messages"][-1]["content"]
    assert "[truncated: 4000 of " in observation and len(observation) < 4200


def test_budgets_and_turn_limits(server):
    Script(server, [READ, READ, READ, DONE], tokens=(400, 200))
    files = Files()
    r = go(agent_doc("budget { tokens: 1000 }"), server, files)
    assert r.error["type"] == "LimitExceeded" and "1200 tokens, more than its budget of 1000" in r.error["message"]
    assert len(files.calls) == 1  # the call asked for in the turn that went over was not made
    Script(server, [READ, {"action": "finish", "result": 7}])
    doc = agent_doc("", ("output: String", "output: Bool"), (ITER, "max_iterations: 2"))
    r = go(doc, server)
    assert r.error["type"] == "LimitExceeded" and r.error["step"] == "q"
    assert "did not finish within 2 turns" in r.error["message"] and "should be Bool" in r.error["message"]
    Script(server, [READ, DONE])
    r = go(agent_doc("budget { model_calls: 1 }"), server)  # one call: it must finish at once
    assert r.error["type"] == "LimitExceeded" and "within 1 turn:" in r.error["message"]


def test_structured_output_is_fitted_and_checked(server):
    src = AGENT.replace("BUDGET", "").replace("output: String", "output: Verdict").replace(
        "output { summary = q }", "output { ok = q.ok }") + "schema Verdict { ok: Bool  note: String = \"none\" }"
    Script(server, [{"action": "finish", "result": {"ok": True}}])
    r = go(compile_src(src), server)
    assert r.ok and r.outputs == {"ok": True} and r.nodes["q"].result == {"ok": True, "note": "none"}
    finish = server.bodies("/api/chat")[0]["format"]["anyOf"][-1]["properties"]["result"]
    assert finish["required"] == ["ok"] and set(finish["properties"]) == {"ok", "note"}


def test_agent_timeout(server):
    Script(server, [DONE], delay=0.5)
    r = go(agent_doc("", (ITER, ITER + "\n  timeout: 100ms")), server)
    assert r.error["type"] == "Timeout" and "agent reader timed out after 100 ms" in r.error["message"]


def test_without_models_or_with_memory_the_agent_fails_clearly(server):
    r = go(agent_doc(), server, policy=policy(server, models=False))
    assert r.error["type"] == "ModelUnavailable" and "[models]" in r.error["message"]
    r = go(agent_doc("", (ITER, ITER + "\n  memory: read")), server)
    assert r.error["type"] == "ImplementationMissing" and "memory is not implemented" in r.error["message"]
    assert server.bodies("/api/chat") == []


def test_missing_tool_implementations_are_found_before_the_run(server):
    b = Bindings()
    r = Runtime(agent_doc(), b, RunOptions(workdir="/", policy=policy(server))).run_sync("w", {})
    assert r.error["type"] == "ImplementationMissing" and "filesystem.read@1.0.0" in r.error["message"]


def test_dry_run_samples_the_agent_output(server):
    from ael.planner.synth import synth_bindings

    doc = agent_doc()
    r = Runtime(doc, synth_bindings(doc), RunOptions(workdir="/", policy=policy(server), dry_run=True)).run_sync(
        "w", {})
    assert r.ok and r.outputs == {"summary": "sample"} and server.bodies("/api/chat") == []


# ------------------------------------------------------------------ persistence


@pytest.fixture
def store(tmp_path):
    s = SQLiteStore(str(tmp_path / "runs.sqlite3"))
    yield s
    s.close()


DELETE = {"action": "call", "tool": "filesystem.delete", "args": {"path": "/d/a.txt"}}


def test_an_agent_pauses_for_approval_and_resumes(server, store):
    Script(server, [READ, DELETE, DONE])
    files = Files()
    opts = dict(store=store, policy=policy(server, approvals=["irreversible"]))
    first = go(agent_doc(), server, files, **opts)
    assert first.status == "waiting" and first.pending_approvals == ["q/tool2"]
    assert files.calls == [("read", "/d/a.txt")] and len(server.bodies("/api/chat")) == 2
    [pending] = store.approvals(first.run_id)
    assert pending["capability"].startswith("filesystem.delete") and pending["args"] == {"path": "/d/a.txt"}
    assert store.decide(first.run_id, "q/tool2", True, "tester")
    done = asyncio.run(resume(store, first.run_id, files.bindings(), RunOptions(workdir="/", **opts)))
    assert done.ok, done.error
    assert done.outputs == {"summary": "Cats purr."}
    assert files.calls == [("read", "/d/a.txt"), ("delete", "/d/a.txt")]  # the read was not repeated
    assert len(server.bodies("/api/chat")) == 3  # turns 1 and 2 came from checkpoints
    assert done.nodes["q/turn1"].restored and done.nodes["q/tool1"].restored and not done.nodes["q/turn3"].restored


def test_a_denied_tool_call_is_an_observation(server, store):
    Script(server, [DELETE, DONE])
    files = Files()
    opts = dict(store=store, policy=policy(server, approvals=["irreversible"]))
    first = go(agent_doc(), server, files, **opts)
    store.decide(first.run_id, "q/tool1", False, "tester")
    done = asyncio.run(resume(store, first.run_id, files.bindings(), RunOptions(workdir="/", **opts)))
    assert done.ok and files.calls == []
    last = server.bodies("/api/chat")[-1]["messages"][-1]["content"]
    assert last.startswith("filesystem.delete failed (ApprovalDenied)") and "tester" in last


@pytest.mark.parametrize("script", [[READ, DONE], [READ, READ, READ, READ]])
def test_replay_reproduces_an_agent_step_without_the_model(server, store, script):
    Script(server, script)
    files = Files()
    first = go(agent_doc(), server, files, store=store)
    calls = len(server.bodies("/api/chat"))
    report = asyncio.run(replay(store, first.run_id))
    assert report.matches, report.differences
    assert report.result.status == first.status and report.result.nodes["q"].restored
    assert len(server.bodies("/api/chat")) == calls and len(files.calls) == calls - 1


def test_resume_asks_the_model_again_when_the_conversation_changed(server, store):
    Script(server, [READ, DELETE, DONE])
    files = Files()
    opts = dict(store=store, policy=policy(server, approvals=["irreversible"]))
    first = go(agent_doc(), server, files, **opts)
    nodes = {n["path"]: n for n in store.nodes(first.run_id)}
    store.save_node(first.run_id, {**nodes["q/tool1"], "result": {"path": "/d/a.txt", "content": "dogs", "size": 4}})
    store.decide(first.run_id, "q/tool2", True, "tester")
    done = asyncio.run(resume(store, first.run_id, files.bindings(), RunOptions(workdir="/", **opts)))
    assert done.ok, done.error
    assert done.nodes["q/turn1"].restored and done.nodes["q/tool1"].restored and not done.nodes["q/turn2"].restored
    assert len(server.bodies("/api/chat")) == 4 and "dogs" in server.bodies("/api/chat")[2]["messages"][-1]["content"]
    assert files.calls == [("read", "/d/a.txt"), ("delete", "/d/a.txt")]  # same arguments: the approval stands


# ------------------------------------------------------------------ language


def test_memory_modes_are_checked():
    result = check_source('agent a { model: m objective: "x" memory: forever }', REG)
    assert [d.code for d in result.diagnostics.errors] == ["E0241"]


def test_agent_ir_carries_tool_signatures():
    doc = agent_doc()
    sig = doc["agents"]["reader"]["tool_types"]["filesystem.read@1.0.0"]
    assert sig == {"input": {"path": "Path", "encoding": "String", "max_bytes": "Int"},
                   "output": {"record": "FileContent"}}
    assert "FileContent" in doc["types"]


def test_a_read_only_agent_cannot_call_effects_even_in_hand_written_ir(server):
    doc = agent_doc()  # the checker refuses effectful tools in a read_only agent; the runtime refuses them too
    doc["agents"]["reader"]["permissions"] = {"preset": "read_only"}
    Script(server, [DELETE, DONE])
    files = Files()
    r = go(doc, server, files)
    assert r.ok and files.calls == []
    assert r.nodes["q/tool1"].error["type"] == "PermissionDenied" and "read_only" in r.nodes["q/tool1"].error["message"]
