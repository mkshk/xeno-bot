from pathlib import Path

import pytest

from ael import ast as A
from ael.diagnostics import CompileError
from ael.parser import parse, parse_type

EXAMPLES = sorted((Path(__file__).parent.parent / "examples").glob("*.ael"))


def ok(src):
    module, diags = parse(src)
    assert diags.ok, [d.message for d in diags.errors]
    return module


def codes(src):
    _, diags = parse(src)
    return [d.code for d in diags.sorted()]


def wf(body, head=""):
    return ok(f"workflow w {{ {head} {body} }}").workflows[0]


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_examples_parse(path):
    ok(path.read_text())


def test_examples_exist():
    assert len(EXAMPLES) >= 3


def test_workflow_header_blocks():
    w = wf("", head="""
      description: "d"
      input { a: Int  b: List<String>? = null }
      config { model: "x" }
      permissions { filesystem.read: ["/tmp"] }
    """)
    assert w.description == "d"
    assert [(i.name, str(i.type)) for i in w.inputs] == [("a", "Int"), ("b", "List<String>?")]
    assert w.config[0].key == "model"
    assert w.permissions.entries[0].key == "filesystem.read"


def test_permission_preset():
    assert wf("", head="permissions: read_only").permissions.preset == "read_only"


def test_step_with_all_options():
    s = wf("""step s {
        use filesystem.scan@2
        path: "/x"
        retry { attempts: 4, backoff: exponential, delay: 2s, max_delay: 1m, on: [timeout] }
        timeout: 30s
        after: [a, b]
        on_failure: continue
        description: "scan"
        verify { expect len(s) > 0, "empty"  check filesystem.exists { path: "/x" } expect result }
    }""").body[0]
    assert str(s.capability) == "filesystem.scan@2"
    assert [a.key for a in s.args] == ["path"]
    assert (s.retry.attempts, s.retry.backoff, s.retry.delay_ms, s.retry.max_delay_ms, s.retry.on) == (
        4, "exponential", 2000, 60_000, ["timeout"])
    assert s.timeout_ms == 30_000 and [n.id for n in s.after] == ["a", "b"]
    assert s.on_failure == "continue" and s.description == "scan"
    assert isinstance(s.verify[0], A.ExpectClause) and isinstance(s.verify[1], A.CheckClause)


def test_retry_shorthand_and_keyword_argument_name():
    s = wf("step s { use data.extract retry: 3 schema: Invoice }").body[0]
    assert s.retry.attempts == 3 and s.args[0].key == "schema"


def test_control_flow():
    w = wf("""
      if a > 1 { step x { use t.a } } else if b { step y { use t.b } } else { step z { use t.c } }
      for each f in files limit 10 parallel 3 { step r { use t.r p: f } }
      parallel { step p1 { use t.p } step p2 { use t.p } }
      let n: Int = len(files)
      verify done { expect n > 0 }
    """)
    i, f, p, let, v = w.body
    assert isinstance(i.otherwise[0], A.IfStmt) and i.otherwise[0].otherwise[0].name == "z"
    assert (f.var, f.limit, f.parallel) == ("f", 10, 3)
    assert [s.name for s in p.body] == ["p1", "p2"]
    assert str(let.type) == "Int" and v.name == "done"
    assert [s.name for s in A.walk_stmts(w.body) if isinstance(s, A.StepStmt)] == [
        "x", "y", "z", "r", "p1", "p2"]


def expr(src):
    return wf(f"let v = {src}").body[0].value


def test_precedence():
    e = expr("a or b and not c == 1 + 2 * 3")
    assert e.op == "or" and e.right.op == "and"
    neg = e.right.right
    assert neg.op == "not" and neg.operand.op == "=="
    assert neg.operand.right.op == "+" and neg.operand.right.right.op == "*"


def test_postfix_and_literals():
    e = expr('x.items[0].name')
    assert isinstance(e, A.Attr) and isinstance(e.obj, A.Index)
    m = expr('{ a: [1, 2.5, true, null], "b c": -1, d: 5m }')
    assert [k for k, _ in m.items] == ["a", "b c", "d"]
    assert isinstance(m.items[2][1], A.DurationLit) and m.items[2][1].ms == 300_000


def test_interpolation_spans_point_into_the_string():
    src = 'workflow w {\n  let v = "hi ${user.name}"\n}'
    attr = ok(src).workflows[0].body[0].value.parts[1]
    assert isinstance(attr, A.Attr)
    assert (attr.span.line, attr.span.col) == (2, src.splitlines()[1].index("user") + 1)


def test_agent_declaration():
    m = ok("""agent reviewer {
      model: local.reasoning
      objective: "Review ${input.doc}"
      tools: [filesystem.read, document.extract_text@1]
      input { doc: Path }
      output: Report
      max_iterations: 5
      timeout: 2m
      budget { tokens: 20000, tool_calls: 10 }
      memory: read
      permissions: read_only
    }""")
    a = m.agents[0]
    assert a.model == "local.reasoning" and [str(t) for t in a.tools] == ["filesystem.read", "document.extract_text@1"]
    assert a.budget == {"tokens": 20000, "tool_calls": 10} and a.timeout_ms == 120_000 and a.max_iterations == 5


def test_schema():
    s = ok("schema Inv { vendor: String total: Float = 0.0 }").schemas[0]
    assert [(f.name, str(f.type)) for f in s.fields] == [("vendor", "String"), ("total", "Float")]


def test_parse_type():
    assert str(parse_type("Map<String, List<File>>?")) == "Map<String, List<File>>?"
    with pytest.raises(CompileError):
        parse_type("List<")


# ------------------------------------------------------------------ errors


@pytest.mark.parametrize("src,code", [
    ("step s { use a }", "E0104"),                                  # statement at top level
    ("workflow w { step s { path: 1 } }", "E0112"),                 # no `use`
    ("workflow w { step s { use a use b } }", "E0109"),
    ("workflow w { step s { use a p: 1 p: 2 } }", "E0110"),
    ("workflow w { step s { use a on_failure: maybe } }", "E0111"),
    ("workflow w { step s { use a timeout: 30 } }", "E0119"),
    ("workflow w { step s { use a retry { attempts: 2 foo: 1 } } }", "E0113"),
    ("workflow w { let v = a < b < c }", "E0120"),
    ("workflow w { for f in x { } }", "E0114"),
    ("workflow w { step if { use a } }", "E0102"),
    ("workflow w { path: 1 }", "E0107"),
    ("workflow w { step s { use a if: 1 x } }", "E0101"),
    ("workflow w { step s { use a  if x {} } }", "E0127"),
    ("workflow w { step s { use a verify { foo } } }", "E0115"),
    ("workflow w { step s { use a", "E0103"),
    ('workflow w { let v = "${1 +}" }', "E0123"),
])
def test_error_codes(src, code):
    assert code in codes(src)


def test_recovery_reports_several_errors():
    found = codes("""workflow w {
      step a { path: 1 }
      step b { use x.y  foo: }
      let = 3
      step c { use fs.read p: 1 }
    }""")
    assert found == ["E0112", "E0123", "E0101"]


def test_lexer_error_is_a_diagnostic_not_an_exception():
    assert codes('workflow w { let v = "open }') == ["E0002"]


def test_hint_present_for_reserved_word():
    _, diags = parse("workflow w { step if { use a } }")
    assert "reserved" in diags.errors[0].message and diags.errors[0].hint
