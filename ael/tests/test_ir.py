import json
from pathlib import Path

import pytest

from ael.capabilities import Registry
from ael.checker import check_source
from ael.ir import IRError, iter_nodes, lower, validate
from ael.plan import fmt, render_mermaid, render_plan, stages

EXAMPLES = sorted((Path(__file__).parent.parent / "examples").glob("*.ael"))
REG = Registry.default()
FS = 'permissions { filesystem.read: ["/d"]  filesystem.write: ["/o"] }'


def compile_src(src):
    result = check_source(src, REG)
    assert result.ok, [(d.code, d.message) for d in result.diagnostics.errors]
    return lower(result, src, "t.ael")


def graph(body, head=FS):
    return compile_src(f"workflow w {{ {head} {body} }}")["workflows"]["w"]["graph"]


def deps(g, node_id):
    node = next(n for n in iter_nodes(g) if n["id"] == node_id)
    return {(d["node"], d["kind"]) for d in node["deps"]}


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_examples_lower_validate_and_are_deterministic(path):
    src = path.read_text()
    a, b = compile_src(src), compile_src(src)
    assert validate(a) == []
    assert json.dumps(a, sort_keys=False) == json.dumps(b, sort_keys=False)
    assert json.loads(json.dumps(a)) == a  # pure JSON


def test_lowering_refuses_modules_with_errors():
    with pytest.raises(IRError):
        lower(check_source("workflow w { step s { use nope.x } }", REG))


def test_independent_reads_have_no_edges():
    g = graph('step a { use filesystem.read path: "/d/a" } step b { use filesystem.read path: "/d/b" } '
              'output { o = [a.content, b.content] }')
    assert deps(g, "a") == set() and deps(g, "b") == set()
    assert [len(s) for s in stages(g)] == [2]


def test_data_edges():
    g = graph('step a { use filesystem.scan path: "/d" } step b { use filesystem.read path: a[0].path } output { o = b }')
    assert deps(g, "b") == {("a", "data")}


def test_effect_hazards_follow_source_order():
    g = graph("""
      step r1 { use filesystem.read path: "/d/a" }
      step w1 { use filesystem.write path: "/o/x" content: "hi" }
      step r2 { use filesystem.read path: "/o/x" }
      step h { use data.hash values: ["x"] }
      step w2 { use filesystem.write path: "/o/y" content: "yo" }
      output { o = [r1.content, r2.content, h[0]] }
    """)
    assert deps(g, "w1") == {("r1", "order")}            # write after read
    assert deps(g, "r2") == {("w1", "order")}            # read after write
    assert deps(g, "h") == set()                         # pure: different resource family
    assert deps(g, "w2") == {("w1", "order"), ("r2", "order")}


def test_parallel_block_has_no_hazards_inside():
    g = graph("""
      parallel {
        step w1 { use filesystem.write path: "/o/a" content: "1" }
        step w2 { use filesystem.write path: "/o/b" content: "2" }
      }
    """)
    par = g["nodes"][0]
    assert par["kind"] == "parallel" and par["effect"] == "write"
    assert all(n["deps"] == [] for n in par["body"]["nodes"])


def test_region_lifting():
    g = graph("""
      step files { use filesystem.scan path: "/d" }
      let n = 3
      for each f in files {
        step t { use document.extract_text path: f.path max_pages: n }
      }
      let total = len(t)
      output { o = total }
    """)
    loop = g["nodes"][2]
    assert loop["id"] == "for#1"
    assert deps(g, "for#1") == {("files", "data"), ("n", "data")}   # outer needs lifted to the region
    assert deps(g, "t") == set()                                      # inside: nothing in its own graph
    assert deps(g, "total") == {("for#1", "data")}                    # inner result -> the region


def test_completion_and_explicit_order():
    g = graph("""
      step a { use filesystem.read path: "/d/a" on_failure: continue }
      step b { use data.hash values: ["x"] after: [a] }
      let bad = failed(a)
      output { o = [bad, present(b)] }
    """)
    assert deps(g, "b") == {("a", "order")}
    assert deps(g, "bad") == {("a", "completion")}
    node = next(n for n in g["nodes"] if n["id"] == "bad")
    assert node["expr"] == {"failed": "a"}


def test_step_details_are_pinned():
    doc = compile_src(f'workflow w {{ {FS} step s {{ use filesystem.scan@1 path: "/d" timeout: 5s retry: 2 }} output {{ o = s }} }}')
    s = doc["workflows"]["w"]["graph"]["nodes"][0]
    assert s["call"] == {"type": "capability", "ref": "filesystem.scan@1.0.0", "name": "filesystem.scan", "version": "1.0.0"}
    assert s["args"]["pattern"] == {"lit": "*"} and s["args"]["recursive"] == {"lit": False}   # defaults filled
    assert s["timeout_ms"] == 5000 and s["retry"]["attempts"] == 2
    assert s["requirements"] == [{"scope": "filesystem.read", "effect": "read", "target": "path"}]
    assert s["result_type"] == {"list": {"record": "File"}}
    assert "filesystem.scan@1.0.0" in doc["capabilities"] and "File" in doc["types"]


def test_expressions_lower_and_print_back():
    doc = compile_src(f"""workflow w {{ {FS}
      step files {{ use filesystem.scan path: "/d" }}
      let a = not (len(files) > 2 and true) or files.path[0] == "/x"
      let b = "n=${{len(files)}}\\n" let c = {{ k: -1, l: [1.5, null] }}
      output {{ o = [a] p = b q = c }} }}""")
    nodes = doc["workflows"]["w"]["graph"]["nodes"]
    a = nodes[1]["expr"]
    assert fmt(a) == 'not (len(files) > 2 and true) or files.path[0] == "/x"'
    assert a["args"][1]["args"][0]["index"]["project"] is True       # files.path projects over the list
    assert fmt(nodes[2]["expr"]) == '"n=${len(files)}\\n"'
    assert fmt(nodes[3]["expr"]) == "{ k: -1, l: [1.5, null] }"


def test_subworkflow_and_agents():
    doc = compile_src("""
      agent helper { model: local.reasoning objective: "x" tools: [data.hash] }
      workflow inner { input { p: Path } permissions: read_only step s { use filesystem.read path: input.p } output { c = s.content } }
      workflow outer {
        permissions: read_only
        agent local_one { workflow: inner }
        step r { use workflow.inner p: "/d" }
        step q { use agent.helper }
        output { o = r.c  h = q }
      }
    """)
    outer = doc["workflows"]["outer"]
    r = outer["graph"]["nodes"][0]
    assert r["call"] == {"type": "workflow", "name": "inner"} and r["effect"] == "read"
    assert doc["agents"]["helper"]["tools"] == ["data.hash@1.0.0"]
    assert outer["agents"]["local_one"]["workflow"] == "inner"
    assert validate(doc) == []


def test_validate_catches_bad_documents():
    assert validate([]) == ["the IR must be a JSON object"]
    assert "unsupported IR version" in validate({"version": "x"})[0]
    doc = compile_src(f'workflow w {{ {FS} step a {{ use filesystem.read path: "/d" }} step b {{ use filesystem.read path: a.path }} output {{ o = b }} }}')
    nodes = doc["workflows"]["w"]["graph"]["nodes"]
    nodes.reverse()  # b now comes before the node it depends on
    assert any("not an earlier node" in p for p in validate(doc))
    nodes.reverse()
    nodes[1]["kind"] = "teleport"
    doc["capabilities"].clear()
    problems = validate(doc)
    assert any("unknown node kind" in p for p in problems) and any("not pinned" in p for p in problems)


def test_plan_and_mermaid():
    src = (Path(__file__).parent.parent / "examples" / "summarize_documents.ael").read_text()
    doc = compile_src(src)
    plan = render_plan(doc)
    assert "stage 2\n  for each file in files   [one at a time, at most 100]  after files" in plan
    assert "saved: write (idempotent)  filesystem.write on input.report" in plan
    mm = render_mermaid(doc)
    assert mm.startswith("flowchart TD") and 'subgraph r_for_1["for each file in files"]' in mm
    assert "r_for_1 -.-> n_saved" in mm and "class n_saved write" in mm
    with pytest.raises(KeyError):
        render_plan(doc, "nope")
