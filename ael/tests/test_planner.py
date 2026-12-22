"""The planner: prompts, the draft / repair / outline loop, rendering, dry runs and the eval set."""
import json
from pathlib import Path

import pytest

from ael.capabilities import Registry
from ael.checker import check_source
from ael.ir import lower
from ael.parser import parse, parses_as_expression
from ael.planner import draft, sample, synth_bindings
from ael.planner.evals import dry_run, load_tasks, run_eval, score, used_capabilities
from ael.planner.fallback import SCHEMA, render
from ael.planner.prompt import catalog, extract_source, repair_prompt, system_prompt
from ael.policy import Policy
from ael.runtime import Bindings, RunOptions, Runtime
from fake_server import FakeServer

ROOT = Path(__file__).parent.parent
REG = Registry.default()

GOOD = '''workflow count_files {
  input { directory: Path }
  permissions { filesystem.read: [input.directory] }
  step files { use filesystem.scan  path: input.directory }
  output { count = len(files) }
}
'''
BAD = GOOD.replace("len(files)", "[for f in files]")
OUTLINE = {"name": "count_files", "inputs": [{"name": "directory", "type": "Path"}],
           "permissions": [{"scope": "filesystem.read", "resources": ["input.directory"]}],
           "statements": [{"kind": "step", "name": "files", "capability": "filesystem.scan",
                           "args": [{"name": "path", "value": "input.directory"}]}],
           "outputs": [{"name": "count", "value": "len(files)"}]}


class Script:
    """Replies in order: strings are returned as message content; the last one repeats."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.bodies = []

    def __call__(self, body):
        self.bodies.append(body)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return 200, {"model": body["model"], "message": {"content": text}, "done_reason": "stop",
                     "prompt_eval_count": 100, "eval_count": 50}


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.close()


def models(server):
    return Policy.from_dict({"models": {"url": server.url, "roles": {"default": "chat:1"}}}, base="/").models


def fenced(src):
    return f"Here you go:\n```ael\n{src}```\nDone."


# ------------------------------------------------------------------ prompts


def test_system_prompt_lists_every_capability_and_fits_a_small_context():
    text = system_prompt(REG)
    for name in REG.names():
        assert f"- {name}(" in text
    assert "record File {" in text and "len(List|Map|String) -> Int" in text
    assert len(text) < 10_000  # ~2.5k tokens: leaves room in an 8k context
    assert "filesystem.scan(path: Path, pattern: String = \"*\"" in catalog(REG)


def test_the_reference_example_compiles():
    from ael.planner.prompt import REFERENCE

    assert check_source(REFERENCE[REFERENCE.index("workflow summarize_folder"):], REG).ok


@pytest.mark.parametrize("reply,expected", [
    (fenced("workflow a {}\n"), "workflow a {}\n"),
    ("```\nworkflow a {}\n```", "workflow a {}\n"),
    ("workflow a {}", "workflow a {}\n"),
    ("```ael\nworkflow a {}", "workflow a {}\n"),  # cut off before the closing fence
])
def test_extract_source(reply, expected):
    assert extract_source(reply) == expected


def test_repair_prompt_quotes_the_line_and_hint():
    src = "workflow w {\n  let x = [for a in b]\n}\n"
    errors = [d.to_dict() for d in parse(src)[1].errors]
    text = repair_prompt(errors, src)
    assert "at: let x = [for a in b]" in text and "no comprehensions" in text


def test_parser_hint_for_comprehensions():
    [err, *_] = parse("workflow w { let x = [for a in b] }")[1].errors
    assert err.code == "E0122" and "projects" in err.hint


# ------------------------------------------------------------------ the loop


def test_first_try(server):
    server.routes["/api/chat"] = Script(fenced(GOOD))
    r = draft("count files", REG, models(server))
    assert r.ok and r.source == GOOD and r.workflows == ["count_files"] and r.repairs == 0
    body = server.bodies("/api/chat")[0]
    assert body["messages"][0]["role"] == "system" and "Task: count files" in body["messages"][1]["content"]
    assert "format" not in body and body["think"] is False


def test_repair_round(server):
    script = Script(fenced(BAD), fenced(GOOD))
    server.routes["/api/chat"] = script
    seen = []
    r = draft("count files", REG, models(server), on_attempt=seen.append)
    assert r.ok and r.repairs == 1 and not r.used_fallback
    assert [len(a.errors) > 0 for a in seen] == [True, False]
    repair = script.bodies[1]["messages"]
    assert repair[2] == {"role": "assistant", "content": f"```ael\n{BAD}```"}
    assert "E0122" in repair[3]["content"] and "at: output { count = [for f in files] }" in repair[3]["content"]
    assert script.bodies[0]["options"]["seed"] != script.bodies[1]["options"]["seed"]


def test_outline_fallback(server):
    script = Script(fenced(BAD), fenced(BAD), OUTLINE)
    server.routes["/api/chat"] = script
    r = draft("count files", REG, models(server), max_repairs=1)
    assert r.ok and r.used_fallback and [a.mode for a in r.attempts] == ["source", "source", "outline"]
    assert script.bodies[2]["format"] == SCHEMA and "JSON outline" in script.bodies[2]["messages"][0]["content"]
    assert check_source(r.source, REG).ok


def test_giving_up(server):
    server.routes["/api/chat"] = Script(fenced(BAD), fenced(BAD), fenced(BAD), "not json")
    r = draft("count files", REG, models(server), max_repairs=1)
    assert not r.ok and len(r.attempts) == 4 and r.errors[0]["code"] == "P0002"
    r = draft("count files", REG, models(server), max_repairs=0, use_fallback=False)
    assert not r.ok and len(r.attempts) == 1


def test_a_file_without_a_workflow_is_not_accepted(server):
    server.routes["/api/chat"] = Script(fenced("schema S { a: Int }\n"), fenced(GOOD))
    r = draft("count files", REG, models(server))
    assert r.ok and r.attempts[0].errors[0]["code"] == "P0001"


def test_policy_hint_is_passed_on_request(server):
    server.routes["/api/chat"] = Script(fenced(GOOD))
    draft("count files", REG, models(server), policy_hint="filesystem.read: /data")
    assert "The operator's policy grants: filesystem.read: /data" in server.bodies("/api/chat")[0]["messages"][1][
        "content"]


# ------------------------------------------------------------------ outline rendering


def test_render_quotes_plain_text_and_keeps_expressions():
    outline = {**OUTLINE,
               "inputs": [{"name": "directory", "type": "Path"}, {"name": "report", "type": "Path",
                                                                   "default": "out/report.md"}],
               "statements": [
                   {"kind": "step", "name": "files", "capability": "filesystem.scan",
                    "args": [{"name": "path", "value": "input.directory"}, {"name": "pattern", "value": "*.txt"}],
                    "expect": [{"expr": "len(files) > 0", "message": "nothing in ${input.directory}"}]},
                   {"kind": "step", "name": "summary", "capability": "llm.generate",
                    "for_each": {"var": "f", "in": "files", "limit": 10}, "when": "len(files) < 100",
                    "args": [{"name": "prompt", "value": "Summarize ${f.name}:\nplease"}]},
                   {"kind": "let", "name": "joined", "value": "join(summary.text, \"\\n\")"}],
               "outputs": [{"name": "text", "value": "default(joined, \"\")"}]}
    src = render(outline)
    assert 'report: Path = "out/report.md"' in src and 'pattern: "*.txt"' in src
    assert 'prompt: "Summarize ${f.name}:\\nplease"' in src and "path: input.directory" in src
    assert "if len(files) < 100 {" in src and "for each f in files limit 10 {" in src
    assert 'expect len(files) > 0, "nothing in \\${input.directory}"' in src


def test_parses_as_expression():
    assert parses_as_expression("a.b + 1") and parses_as_expression('"x"')
    assert not parses_as_expression("*.txt") and not parses_as_expression("a b")


# ------------------------------------------------------------------ dry runs


@pytest.mark.parametrize("name", ["summarize_documents", "triage_invoices", "compare_sources", "ask_documents"])
def test_examples_dry_run(name):
    assert dry_run((ROOT / "examples" / f"{name}.ael").read_text(), REG) == (True, "")


def test_sample_values():
    types = {"F": {"fields": {"p": "Path", "n": "Int", "tags": {"list": "String"}, "o": {"optional": "Bool"}}}}
    assert sample({"record": "F"}, types) == {"p": "sample.txt", "n": 0, "tags": ["sample"], "o": True}


def test_dry_run_refuses_real_implementations():
    doc = lower(check_source(GOOD, REG), GOOD)
    b = Bindings()
    b.bind_contracts(doc["capabilities"])  # the real filesystem.scan
    r = Runtime(doc, b, RunOptions(policy=Policy.permissive(REG.scopes()), dry_run=True)).run_sync(
        "count_files", {"directory": "/"})
    assert not r.ok and "synthesized" in r.error["message"]
    ok = Runtime(doc, synth_bindings(doc), RunOptions(policy=Policy.permissive(REG.scopes()), dry_run=True))
    assert ok.run_sync("count_files", {"directory": "/"}).outputs == {"count": 1}


# ------------------------------------------------------------------ eval set


def test_eval_tasks_load():
    tasks = load_tasks()
    assert len(tasks) >= 10 and len({t["id"] for t in tasks}) == len(tasks)
    known = set(REG.names())
    for t in tasks:
        for u in t.get("uses", []) + t.get("forbid", []):
            assert set(u.split("|")) <= known, (t["id"], u)


def test_eval_scoring(server):
    server.routes["/api/chat"] = Script(fenced(GOOD))
    tasks = [{"id": "count", "task": "count files", "uses": ["filesystem.scan"]},
             {"id": "wrong", "task": "hash files", "uses": ["data.hash"]},
             {"id": "forbidden", "task": "count", "uses": ["filesystem.scan"], "forbid": ["filesystem.scan"]}]
    report = run_eval(tasks, REG, models(server))
    assert report["tasks"] == 3 and report["passed"] == 1 and report["compiled"] == 3 and report["first_try"] == 3
    by_id = {r["id"]: r for r in report["results"]}
    assert by_id["wrong"]["missing"] == ["data.hash"] and by_id["forbidden"]["forbidden"] == ["filesystem.scan"]
    assert by_id["count"]["dry_run_ok"] and by_id["count"]["source"] == GOOD


def test_used_capabilities_include_checks():
    src = (ROOT / "examples" / "summarize_documents.ael").read_text()
    used = used_capabilities(lower(check_source(src, REG), src))
    assert {"filesystem.scan", "filesystem.write", "filesystem.exists"} <= used


# ------------------------------------------------------------------ CLI


def write_policy(tmp_path, server):
    (tmp_path / "ael.toml").write_text(f'[models]\nurl = "{server.url}"\n[models.roles]\ndefault = "chat:1"\n')


def test_cli_draft(server, tmp_path, monkeypatch, capsys):
    from ael.cli import main

    monkeypatch.chdir(tmp_path)
    assert main(["draft", "count files"]) == 2 and "[models]" in capsys.readouterr().err
    write_policy(tmp_path, server)
    server.routes["/api/chat"] = Script(fenced(BAD), fenced(GOOD))
    assert main(["draft", "count files", "-o", "flow.ael"]) == 0
    err = capsys.readouterr().err
    assert "repair 1  compiles" in err and (tmp_path / "flow.ael").read_text() == GOOD
    assert main(["run", "flow.ael", "--dry-run", "-q"]) == 0
    assert json.loads(capsys.readouterr().out) == {"count": 1}
    server.routes["/api/chat"] = Script(fenced(BAD), "{}")
    assert main(["draft", "count files", "--repairs", "0"]) == 1
    assert "no draft compiled" in capsys.readouterr().err
    server.routes["/api/chat"] = Script(fenced(GOOD))
    assert main(["draft", "count files", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_cli_eval(server, tmp_path, monkeypatch, capsys):
    from ael.cli import main

    monkeypatch.chdir(tmp_path)
    write_policy(tmp_path, server)
    server.routes["/api/chat"] = Script(fenced(GOOD))
    assert main(["eval", "--only", "count_files,size_report", "-o", "report.json"]) == 0
    captured = capsys.readouterr()
    assert "PASS  count_files" in captured.err and "FAIL  size_report" in captured.err
    assert "passed 1/2" in captured.out
    assert json.loads((tmp_path / "report.json").read_text())["passed"] == 1
    assert main(["eval", "--only", "nope"]) == 2
