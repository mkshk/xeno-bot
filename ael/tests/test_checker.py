from pathlib import Path

import pytest

from ael import types as ty
from ael.capabilities import Registry
from ael.checker import check_source

EXAMPLES = sorted((Path(__file__).parent.parent / "examples").glob("*.ael"))
REG = Registry.default()

FS = "permissions { filesystem.read: [\"/data\"]  filesystem.write: [\"/out\"] }"


def run(src):
    return check_source(src, REG)


def codes(src, warnings=False):
    r = run(src)
    items = r.diagnostics.sorted() if warnings else r.diagnostics.errors
    return [d.code for d in items]


def wf(body, head=FS, inputs="dir: Path = \"/data\""):
    return f"workflow w {{ input {{ {inputs} }} {head} {body} }}"


def ok(src):
    r = run(src)
    assert r.ok, [(d.code, d.message) for d in r.diagnostics.errors]
    return r


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_examples_check_clean(path):
    r = ok(path.read_text())
    assert not r.diagnostics.warnings


# ------------------------------------------------------------------ resolution and types


def test_step_types_and_regions():
    r = ok(wf("""
      step files { use filesystem.scan path: input.dir }
      for each f in files limit 5 {
        step doc { use document.extract_text path: f.path }
        if doc.pages > 1 { step big { use filesystem.stat path: f.path } }
      }
      output { texts = doc.content  bigs = big  n: Int = len(files) }
    """))
    w = r.workflows["w"]
    out = dict(w.output_type.fields)
    assert str(out["texts"]) == "List<String>"            # projection over List<Document>
    assert str(out["bigs"]) == "List<File?>"              # if inside for
    assert r.steps[("w", "big")].region[0].startswith("for") and r.steps[("w", "big")].region[1].startswith("if")


def test_pinned_versions():
    ok(wf("step s { use filesystem.scan@1 path: input.dir }  output { o = s }"))
    assert codes(wf("step s { use filesystem.scan@2 path: input.dir } output { o = s }")) == ["E0309"]


def test_schema_argument_sets_output_type():
    r = ok("schema Inv { total: Float } " + wf(
        "step t { use document.extract_text path: input.dir } step d { use data.extract text: t.content schema: Inv } "
        "output { total: Float = d.total }"))
    assert r.steps[("w", "d")].result_type == r.schemas["Inv"]
    assert codes("schema Inv { total: Float } " + wf(
        "step d { use data.extract text: \"x\" schema: Nope } output { o = d }")) == ["E0218"]


def test_optional_from_branch_requires_default():
    src = wf("""
      if input.flag { step s { use filesystem.read path: input.dir } }
      step w2 { use filesystem.write path: "/out/x" content: %s }
    """, inputs="dir: Path = \"/data\"  flag: Bool = false")
    assert codes(src % "s.content") == ["E0214"]
    ok(src % "default(s.content, \"\")")


def test_on_failure_continue_makes_optional_and_enables_failed():
    ok(wf("""
      step s { use filesystem.read path: input.dir on_failure: continue }
      let bad = failed(s)
      let msg = default(error(s).message, "")
      output { b = bad  m = msg  c = default(s.content, "") }
    """))
    assert codes(wf("step s { use filesystem.read path: input.dir } let b = failed(s) output { o = b  p = s }")) == ["E0210"]


@pytest.mark.parametrize("body,code", [
    ("step s { use filesystm.scan path: input.dir }", "E0301"),
    ("step s { use filesystem.scan path: input.dir  patern: \"*\" } output { o = s }", "E0212"),
    ("step s { use filesystem.scan } output { o = s }", "E0213"),
    ("step s { use filesystem.scan path: 3 } output { o = s }", "E0214"),
    ("step s { use filesystem.read path: input.nope } output { o = s }", "E0207"),
    ("step s { use filesystem.read path: missing } output { o = s }", "E0205"),
    ("step a { use filesystem.read path: b.path } step b { use filesystem.stat path: input.dir } output { o = a }", "E0205"),
    ("step a { use filesystem.read path: input.dir } step a { use filesystem.read path: input.dir } output { o = a }", "E0204"),
    ("step input { use filesystem.read path: input.dir }", "E0220"),
    ("step a { use filesystem.read path: a.path }", "E0229"),
    ("parallel { step a { use filesystem.read path: input.dir } step b { use filesystem.stat path: a.path } } output { o = b }", "E0206"),
    ("let x = len(3) output { o = x }", "E0226"),
    ("let x = lenn([1]) output { o = x }", "E0224"),
    ("let x = len([1], 2) output { o = x }", "E0225"),
    ("let x = 1 + \"a\" output { o = x }", "E0222"),
    ("let x = not 1 output { o = x }", "E0227"),
    ("if 1 { } ", "E0237"),
    ("for each x in 5 { }", "E0219"),
    ("let m = { a: 1, a: 2 } output { o = m }", "E0228"),
    ("let n: Int = \"x\" output { o = n }", "E0214"),
    ("step s { use filesystem.read path: input.dir retry: 50 } output { o = s }", "E0215"),
    ("step s { use filesystem.read path: input.dir verify { expect 1 } } output { o = s }", "E0237"),
    ("step s { use filesystem.read path: input.dir verify { check filesystem.write { path: \"/out/x\" content: \"\" } } } output { o = s }", "E0217"),
    ("step s { use workflow.nope }", "E0301"),
    ("step s { use workflow.w }", "E0211"),
    ("let x = [1][\"a\"] output { o = x }", "E0214"),
    ("output { o: Int = \"x\" }", "E0234"),
    ("output { o = 1  o = 2 }", "E0235"),
])
def test_errors(body, code):
    assert code in codes(wf(body)), codes(wf(body))


def test_unknown_types_and_schemas():
    assert codes("workflow w { input { a: Strng } }") == ["E0201"]
    assert codes("schema A { b: B } schema B { x: Int }") == ["E0201"]
    assert codes("schema File { x: Int }") == ["E0202"]
    assert codes("workflow w { input { a: List<Int, Int> } }") == ["E0201"]
    assert codes("workflow w { input { a: Int = \"x\" } }") == ["E0214"]


def test_did_you_mean_hints():
    r = run(wf("step s { use filesystem.scan path: input.dir  patern: \"*\" } output { o = s }"))
    assert r.diagnostics.errors[0].hint == "did you mean 'pattern'?"
    r = run(wf("step s { use filesystem.raed path: input.dir }"))
    assert r.diagnostics.errors[0].hint == "did you mean 'filesystem.read'?"


def test_used_before_defined_hint():
    r = run(wf("step a { use filesystem.read path: b.path } step b { use filesystem.stat path: input.dir } output { o = a }"))
    assert "defined at line" in r.diagnostics.errors[0].hint


def test_recursion_between_workflows():
    src = """
      workflow a { permissions: read_only  step x { use workflow.b } }
      workflow b { permissions: read_only  step y { use workflow.a } }
    """
    assert "E0211" in codes(src)


def test_subworkflow_call_types_and_permissions():
    src = """
      workflow inner {
        input { p: Path }
        permissions { filesystem.write: [input.p] }
        step s { use filesystem.write path: input.p content: "x" }
        output { bytes = s.bytes }
      }
      workflow outer {
        %s
        step r { use workflow.inner p: "/out/a" }
        output { b: Int = r.bytes }
      }
    """
    ok(src % 'permissions { filesystem.write: ["/out"] }')
    assert codes(src % "permissions: read_only") == ["E0306"]
    assert codes(src % 'permissions { filesystem.read: ["/"] }') == ["E0304"]


# ------------------------------------------------------------------ permissions


def test_permissions_required_and_checked():
    body = 'step s { use filesystem.write path: "/out/x" content: "hi" }'
    assert codes(wf(body, head="")) == ["E0305"]
    assert codes(wf(body, head="permissions: read_only")) == ["E0306"]
    assert codes(wf(body, head='permissions { filesystem.read: ["/"] }')) == ["E0304"]
    ok(wf(body, head='permissions { filesystem.write: ["/out"] }'))


def test_pure_capabilities_need_no_permissions():
    ok("workflow w { step h { use data.hash values: [\"a\"] } output { o = h } }")


@pytest.mark.parametrize("head,code", [
    ("permissions: everything", "E0303"),
    ('permissions { filesystem.raed: ["/"] }', "E0302"),
    ('permissions { filesystem.read: "/" }', "E0308"),
    ('permissions { filesystem.read: [1] }', "E0308"),
    ('permissions { filesystem.read: ["/"]  filesystem.read: ["/x"] }', "E0310"),
])
def test_bad_permission_blocks(head, code):
    assert code in codes(wf("", head=head))


def test_check_clause_needs_permission_too():
    body = ('step h { use data.hash values: ["a"] verify { check filesystem.exists { path: "/x" } expect result } } '
            'output { o = h }')
    assert codes(wf(body, head="permissions: none")) == ["E0306"]


# ------------------------------------------------------------------ warnings


def test_warnings():
    assert codes(wf("step s { use filesystem.read path: input.dir }"), warnings=True) == ["W0202"]
    assert codes(wf("let b = 1 == \"a\" output { o = b }"), warnings=True) == ["W0203"]


def test_retry_of_non_idempotent_write_warns(tmp_path):
    reg = Registry.default()
    reg.add_manifest({"manifest_version": 1, "capabilities": [{
        "name": "mail.send", "version": "1.0.0", "input": {"to": "String"}, "output": "Bool",
        "effect": "external", "idempotent": False, "permissions": [{"scope": "mail.send"}]}]}, "test")
    r = check_source('workflow w { permissions { mail.send: ["*"] } step m { use mail.send to: "a" retry: 3 } }', reg)
    assert r.ok and [d.code for d in r.diagnostics.warnings] == ["W0201"]


# ------------------------------------------------------------------ agents


def test_agents():
    src = """
      agent helper {
        model: local.reasoning
        objective: "Summarise ${input.doc}"
        tools: [document.extract_text]
        input { doc: Path }
        output: String
        permissions { filesystem.read: ["/data"] }
      }
      workflow w {
        permissions { filesystem.read: ["/data"] }
        step s { use agent.helper doc: "/data/a.txt" }
        output { o: String = s }
      }
    """
    ok(src)
    assert codes(src.replace("tools: [document.extract_text]", "tools: [document.extrct]")) == ["E0301"]
    assert "E0304" in codes(src.replace('permissions { filesystem.read: ["/data"] }\n        step', 'permissions { filesystem.write: ["/"] }\n        step'))


def test_agent_validation():
    assert codes("agent a { model: m }") == ["E0231"]
    assert codes('agent a { objective: "x" }') == ["E0239"]
    assert codes('agent a { model: m objective: "x" max_iterations: 0 }') == ["E0232"]
    assert codes('agent a { model: m objective: "x" budget { coins: 1 } }') == ["E0233"]
    assert codes("agent a { workflow: nope }") == ["E0230"]


# ------------------------------------------------------------------ types module


def test_assignability():
    rec = ty.Record("R", (("a", ty.INT), ("b", ty.Opt(ty.STRING))))
    assert ty.assignable(ty.INT, ty.FLOAT) and not ty.assignable(ty.FLOAT, ty.INT)
    assert ty.assignable(ty.STRING, ty.PATH)
    assert ty.assignable(ty.NULL, ty.Opt(ty.INT)) and not ty.assignable(ty.Opt(ty.INT), ty.INT)
    assert ty.assignable(ty.Record(None, (("a", ty.INT),)), rec)  # optional field may be absent
    assert not ty.assignable(ty.Record(None, (("b", ty.STRING),)), rec)
    assert ty.assignable(ty.ListT(ty.INT), ty.ListT(ty.FLOAT))
    assert ty.unify([ty.INT, ty.FLOAT]) == ty.FLOAT
    assert ty.unify([ty.INT, ty.NULL]) == ty.Opt(ty.INT)
    assert ty.unify([ty.INT, ty.STRING]) == ty.ANY
