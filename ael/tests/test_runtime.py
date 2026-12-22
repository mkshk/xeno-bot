import asyncio
import json
import time
from pathlib import Path

import pytest

from ael.capabilities import Registry
from ael.checker import check_source
from ael.ir import lower
from ael.policy import Policy
from ael.runtime import Bindings, BindingError, MockProvider, RunOptions, Runtime
from ael.runtime.errors import CapabilityError

ROOT = Path(__file__).parent.parent
REG = Registry.default()
FS = 'permissions { filesystem.read: ["/d"]  filesystem.write: ["/o"] }'
FILE = {"path": "{{path}}", "content": "c:{{path}}", "size": 1}


def compile_src(src):
    result = check_source(src, REG)
    assert result.ok, [(d.code, d.message) for d in result.diagnostics.errors]
    return lower(result, src)


def run(src, mocks=None, inputs=None, workflow=None, bindings=None, **opts):
    doc = compile_src(src)
    b = bindings or Bindings()
    b.bind_contracts(doc["capabilities"])
    if mocks:
        MockProvider(mocks).bind_into(b)
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(round(s * 1000))

    opts.setdefault("sleep", fake_sleep)
    opts.setdefault("policy", Policy.permissive(REG.scopes()))
    result = Runtime(doc, b, RunOptions(**opts)).run_sync(workflow or next(iter(doc["workflows"])), inputs or {})
    result.sleeps = sleeps
    return result


def wf(body, head=FS):
    return f"workflow w {{ {head} {body} }}"


def states(result):
    return {p: r.state for p, r in result.nodes.items()}


# ------------------------------------------------------------------ examples


@pytest.mark.parametrize("name,inputs", [
    ("summarize_documents", {"directory": "/docs"}),
    ("triage_invoices", {"invoice": "/in/inv.pdf"}),
    ("compare_sources", {"left": "/data/left.txt", "right": "/data/right.txt"}),
    ("ask_documents", {"question": "why local?", "directory": "/docs"}),
])
def test_examples_run_with_mocks(name, inputs):
    src = (ROOT / "examples" / f"{name}.ael").read_text()
    mocks = json.loads((ROOT / "examples" / "mocks" / f"{name}.json").read_text())
    if name == "ask_documents":  # its mock file covers only the models; files come from the summarize mocks
        mocks = {**json.loads((ROOT / "examples" / "mocks" / "summarize_documents.json").read_text()), **mocks}
    r = run(src, mocks, inputs)
    assert r.ok, r.error
    assert {"summarize_documents": {"report": "out/report.md", "count": 2},
            "triage_invoices": {"needs_review": True},
            "compare_sources": {"same": True},
            "ask_documents": {"source": "/docs/a.txt", "kind": "concept",
                              "answer": "Because the data never leaves your machine."}}[name] == r.outputs


def test_missing_implementation_refuses_to_start():
    if REG.resolve("demo.unbound") is None:  # every built-in capability has an implementation
        REG.add_manifest({"manifest_version": 1, "capabilities": [
            {"name": "demo.unbound", "version": "1.0.0", "input": {"x": "String"}, "output": "Int"}]}, "test")
    r = run(wf('step s { use demo.unbound x: "x" } output { o = s }', head=""))
    assert r.status == "failed" and r.error["type"] == "ImplementationMissing"
    assert not any(e["event"] == "node_started" for e in r.events)


# ------------------------------------------------------------------ retries, timeouts, verification


def test_retry_with_exponential_backoff_then_success():
    r = run(wf('step s { use filesystem.read path: "/d/a" retry { attempts: 3, backoff: exponential, delay: 1s } } '
               'output { o = s.content }'),
            {"filesystem.read": {"error": {"type": "Busy", "message": "try later"}, "times": 2, "then": {"result": FILE}}})
    assert r.ok and r.outputs == {"o": "c:/d/a"}
    assert r.sleeps == [1000, 2000] and r.nodes["s"].attempts == 3
    assert [e["attempt"] for e in r.events if e["event"] == "node_retry"] == [1, 2]


def test_retry_exhausted_fails_the_run():
    r = run(wf('step s { use filesystem.read path: "/d/a" retry: 2 } output { o = s.content }'),
            {"filesystem.read": {"error": {"type": "Busy", "message": "nope"}}})
    assert r.status == "failed" and r.error == {"type": "Busy", "message": "nope", "step": "s", "attempt": 2}


def test_non_retryable_errors_are_not_retried():
    r = run(wf('step s { use filesystem.read path: "/d/a" retry: 5 } output { o = s.content }'),
            {"filesystem.read": {"error": {"type": "Denied", "message": "no", "retryable": False}}})
    assert r.nodes["s"].attempts == 1 and r.error["type"] == "Denied"


def test_retry_on_filters_error_kinds():
    r = run(wf('step s { use filesystem.read path: "/d/a" retry { attempts: 3, on: [timeout] } } output { o = s.content }'),
            {"filesystem.read": {"error": {"message": "boom"}}})
    assert r.nodes["s"].attempts == 1


def test_timeout_and_retry_on_timeout():
    r = run(wf('step s { use filesystem.read path: "/d/a" timeout: 30ms retry { attempts: 2, on: [timeout], delay: 1ms } } '
               'output { o = s.content }'),
            {"filesystem.read": {"result": FILE, "delay_ms": 300}})
    assert r.error["type"] == "Timeout" and r.nodes["s"].attempts == 2


def test_verification_failure_is_retried_then_passes():
    r = run(wf('step s { use filesystem.read path: "/d/a" retry: 2 verify { expect s.size > 0, "empty file ${s.path}" } } '
               'output { o = s.size }'),
            {"filesystem.read": {"results": [{"path": "/d/a", "content": "", "size": 0}, {"path": "/d/a", "content": "x", "size": 1}]}})
    assert r.ok and r.outputs == {"o": 1}
    retry = next(e for e in r.events if e["event"] == "node_retry")
    assert retry["error"] == {"type": "VerificationFailed", "message": "empty file /d/a", "step": "s", "attempt": 1}


def test_check_clause_uses_result():
    src = wf('step s { use filesystem.read path: "/d/a" verify { check filesystem.exists { path: s.path } expect result == true } } '
             'output { o = s.size }')
    assert run(src, {"filesystem.read": {"result": FILE}, "filesystem.exists": {"result": True}}).ok
    r = run(src, {"filesystem.read": {"result": FILE}, "filesystem.exists": {"result": False}})
    assert r.error["type"] == "VerificationFailed" and "filesystem.exists" in r.error["message"]


def test_contract_violation_is_not_retried():
    r = run(wf('step s { use filesystem.read path: "/d/a" retry: 3 } output { o = s.size }'),
            {"filesystem.read": {"result": {"path": "/d/a", "content": 5}}})
    assert r.error["type"] == "ContractViolation" and r.nodes["s"].attempts == 1
    assert "content should be String" in r.error["message"] or "missing field" in r.error["message"]


def test_standalone_verify_failure():
    r = run(wf("let n = 3 verify enough { expect n > 5 } output { o = n }"))
    assert r.error == {"type": "VerificationFailed", "message": "expected n > 5", "step": "enough", "attempt": 0}


# ------------------------------------------------------------------ failure handling


def test_on_failure_continue():
    r = run(wf("""
      step s { use filesystem.read path: "/d/a" on_failure: continue }
      output { content = default(s.content, "fallback")  bad = failed(s)  why = default(error(s).type, "") }
    """), {"filesystem.read": {"error": {"type": "Gone", "message": "missing", "retryable": False}}})
    assert r.ok and r.outputs == {"content": "fallback", "bad": True, "why": "Gone"}
    assert r.nodes["s"].state == "FAILED"


def test_fail_fast_cancels_running_and_pending_nodes():
    r = run(wf("""
      parallel {
        step slow { use filesystem.read path: "/d/slow" }
        step bad { use filesystem.stat path: "/d/bad" }
      }
      step after_it { use data.hash values: [slow.content] }
      output { o = after_it }
    """), {"filesystem.read": {"result": FILE, "delay_ms": 2000},
           "filesystem.stat": {"error": {"type": "Broken", "message": "x", "retryable": False}}})
    s = states(r)
    assert r.status == "failed" and r.error["step"] == "bad"
    assert s["bad"] == "FAILED" and s["slow"] == "CANCELLED" and s["after_it"] == "CANCELLED"
    assert r.duration_ms < 1500


def test_cancellation():
    doc = compile_src(wf('step s { use filesystem.read path: "/d/a" } output { o = s.size }'))
    b = Bindings()
    MockProvider({"filesystem.read": {"result": FILE, "delay_ms": 5000}}).bind_into(b)

    async def main():
        task = asyncio.create_task(Runtime(doc, b, RunOptions(policy=Policy.permissive(REG.scopes()))).run("w"))
        await asyncio.sleep(0.05)
        task.cancel()
        return await task

    r = asyncio.run(main())
    assert r.status == "cancelled" and r.nodes["s"].state == "CANCELLED"


def test_run_timeout():
    r = run(wf('step s { use filesystem.read path: "/d/a" } output { o = s.size }'),
            {"filesystem.read": {"result": FILE, "delay_ms": 2000}}, timeout_ms=50)
    assert r.error["type"] == "RunTimeout"


def test_evaluation_errors_fail_cleanly():
    r = run(wf('step s { use filesystem.scan path: "/d" } let x = s[5] output { o = x.path }'),
            {"filesystem.scan": {"result": []}})
    assert r.error["type"] == "EvaluationError" and "out of range" in r.error["message"] and r.error["step"] == "x"


# ------------------------------------------------------------------ scheduling


def test_independent_reads_run_concurrently_and_workers_limit():
    src = wf('step a { use filesystem.read path: "/d/a" } step b { use filesystem.read path: "/d/b" } '
             'output { o = [a.size, b.size] }')
    mocks = {"filesystem.read": {"result": FILE, "delay_ms": 150}}
    t = time.monotonic()
    assert run(src, mocks).ok
    concurrent = time.monotonic() - t
    t = time.monotonic()
    assert run(src, mocks, max_workers=1).ok
    serial = time.monotonic() - t
    assert concurrent < 0.28 <= serial


def test_hazard_order_is_respected():
    r = run(wf("""
      step w1 { use filesystem.write path: "/o/x" content: "hi" }
      step r1 { use filesystem.read path: "/o/x" }
      output { o = r1.size }
    """, head='permissions { filesystem.read: ["/o"]  filesystem.write: ["/o"] }'), {"filesystem.write": {"result": {"path": "/o/x", "bytes": 2, "created": True}, "delay_ms": 50},
           "filesystem.read": {"result": FILE}})
    assert r.ok
    assert r.nodes["r1"].started_ms >= r.nodes["w1"].finished_ms


def test_gpu_resource_is_serialised():
    src = "schema S { v: Int } " + wf("""
      parallel {
        step a { use data.extract text: "x" schema: S }
        step b { use data.extract text: "y" schema: S }
      }
      output { o = a.v + b.v }
    """, head="")
    mocks = {"data.extract": {"result": {"v": 1}, "delay_ms": 120}}
    t = time.monotonic()
    assert run(src, mocks).ok
    assert time.monotonic() - t >= 0.24
    t = time.monotonic()
    assert run(src, mocks, resources={"gpu": 2}).ok
    assert time.monotonic() - t < 0.22


def test_foreach_collects_in_order_with_parallelism():
    r = run(wf("""
      step files { use filesystem.scan path: "/d" }
      for each f in files limit 10 parallel 3 {
        step doc { use document.extract_text path: f.path }
      }
      output { names = doc.path  n = len(doc) }
    """), {"filesystem.scan": {"result": [{"path": f"/d/{i}", "name": str(i), "extension": "", "size": 1,
                                           "modified": ""} for i in range(5)]},
           "document.extract_text": {"by": "path", "cases": {
               "/d/0": {"result": {"path": "{{path}}", "content": "", "pages": 1, "format": "txt"}, "delay_ms": 60},
               "*": {"result": {"path": "{{path}}", "content": "", "pages": 1, "format": "txt"}}}}})
    assert r.ok and r.outputs == {"names": [f"/d/{i}" for i in range(5)], "n": 5}
    assert r.nodes["for#1[4]/doc"].state == "SUCCEEDED"


def test_foreach_limit_and_empty_list():
    src = wf("""
      step files { use filesystem.scan path: "/d" }
      for each f in files limit 2 { step doc { use document.extract_text path: f.path } }
      output { n = len(doc) }
    """)
    item = {"path": "/d/x", "name": "x", "extension": "", "size": 1, "modified": ""}
    r = run(src, {"filesystem.scan": {"result": [item] * 3}, "document.extract_text": {"result": {}}})
    assert r.error["type"] == "LimitExceeded" and "3 items exceed its limit of 2" in r.error["message"]
    r = run(src, {"filesystem.scan": {"result": []}, "document.extract_text": {"result": {}}})
    assert r.ok and r.outputs == {"n": 0}


def test_if_skips_the_other_branch():
    src = wf("""
      if input.big { step a { use filesystem.read path: "/d/a" } } else { step b { use filesystem.stat path: "/d/b" } }
      output { got_a = present(a)  got_b = present(b) }
    """).replace("workflow w {", "workflow w { input { big: Bool }")
    mocks = {"filesystem.read": {"result": FILE},
             "filesystem.stat": {"result": {"path": "/d/b", "name": "b", "extension": "", "size": 1, "modified": ""}}}
    r = run(src, mocks, {"big": True})
    assert r.outputs == {"got_a": True, "got_b": False} and r.nodes["b"].state == "SKIPPED"
    r = run(src, mocks, {"big": False})
    assert r.outputs == {"got_a": False, "got_b": True} and r.nodes["a"].state == "SKIPPED"


# ------------------------------------------------------------------ sub-workflows and agents


SUB = """
  workflow inner { input { p: Path } permissions: read_only
    step s { use filesystem.read path: input.p } output { size = s.size } }
  agent reader { workflow: inner }
  agent thinker { model: local.reasoning objective: "think" }
  workflow outer { permissions: read_only
    step r { use workflow.inner p: "/d/a" }
    step q { use agent.reader p: "/d/b" }
    output { total = r.size + q.size } }
"""


def test_subworkflows_and_deterministic_agents():
    r = run(SUB, {"filesystem.read": {"result": FILE}}, workflow="outer")
    assert r.ok and r.outputs == {"total": 2}
    assert r.nodes["r/s"].state == "SUCCEEDED" and r.nodes["q/s"].state == "SUCCEEDED"


def test_subworkflow_failure_fails_the_calling_step():
    r = run(SUB, {"filesystem.read": {"error": {"type": "Gone", "message": "no file", "retryable": False}}},
            workflow="outer")
    step = r.error["step"]  # r and q are independent reads, so either can fail first
    assert step in ("r", "q") and f"workflow inner failed at {step}/s: no file" in r.error["message"]


def test_model_backed_agents_are_not_implemented_yet():
    src = SUB.replace("step q { use agent.reader p: \"/d/b\" }", "step q { use agent.thinker }").replace(
        "r.size + q.size", "r.size")
    r = run(src, {"filesystem.read": {"result": FILE}}, workflow="outer")
    assert r.error["type"] == "ImplementationMissing" and "PR 9" in r.error["message"]


# ------------------------------------------------------------------ inputs


def test_inputs_are_validated():
    src = "workflow w { input { n: Int  name: String = \"x\"  tag: String? } let v = input.n output { o = v } }"
    assert run(src, inputs={"n": 3}).outputs == {"o": 3}
    assert run(src).error["type"] == "InputError"
    assert "unknown input" in run(src, inputs={"n": 1, "zzz": 2}).error["message"]
    assert "should be Int" in run(src, inputs={"n": "three"}).error["message"]


# ------------------------------------------------------------------ bindings and mocks


def test_implementation_allowlist():
    b = Bindings()
    with pytest.raises(BindingError):
        b.bind_contracts({"x.y@1.0.0": {"name": "x.y", "version": "1.0.0", "implementation": "os:system"}})


@pytest.mark.parametrize("spec", [
    {"x.y": []}, {"x.y": {"result": 1, "error": {}}}, {"x.y": {"cases": {}}}, {"x.y": {"result": 1, "bogus": 1}},
])
def test_mock_validation(spec):
    with pytest.raises(BindingError):
        MockProvider(spec)


def test_data_capabilities_are_real():
    r = run(wf('step h { use data.hash values: ["abc"] } step j { use data.parse_json text: "{\\"a\\": [1, 2]}" } '
               'step t { use data.to_json value: j indent: 0 } output { h = h[0]  t = t }', head=""))
    assert r.ok
    assert r.outputs["h"] == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    assert r.outputs["t"] == '{"a": [1, 2]}'
    bad = run(wf('step j { use data.parse_json text: "{nope" } output { o = j }', head=""))
    assert bad.error["type"] == "InvalidJSON"


def test_implementation_exceptions_become_errors():
    b = Bindings()

    def broken(args, ctx):
        raise OSError("disk on fire")

    b.bind("filesystem.read", broken)
    r = run(wf('step s { use filesystem.read path: "/d/a" } output { o = s.size }'), bindings=b)
    assert r.error["type"] == "ImplementationError" and "disk on fire" in r.error["message"]


def test_python_bindings_receive_context():
    seen = {}

    async def impl(args, ctx):
        seen.update(node=ctx.node, cap=ctx.capability, attempt=ctx.attempt)
        ctx.log("hello")
        return {"path": args["path"], "content": "", "size": 0}

    b = Bindings()
    b.bind("filesystem.read", impl, version="1")
    r = run(wf('step s { use filesystem.read path: "/d/a" } output { o = s.size }'), bindings=b)
    assert r.ok and seen == {"node": "s", "cap": "filesystem.read@1.0.0", "attempt": 1}
    assert any(e["event"] == "capability_log" and e["message"] == "hello" for e in r.events)
