import json
from pathlib import Path

from ael.cli import main

EXAMPLE = str(Path(__file__).parent.parent / "examples" / "summarize_documents.ael")


def test_check_ok(capsys):
    assert main(["check", EXAMPLE]) == 0
    assert ": OK (summarize_documents)" in capsys.readouterr().out


def test_check_reports_errors(tmp_path, capsys):
    bad = tmp_path / "bad.ael"
    bad.write_text("workflow w {\n  step s { path: 1 }\n}\n")
    assert main(["check", str(bad)]) == 1
    err = capsys.readouterr().err
    assert "bad.ael:2:3: error[E0112]" in err and "^~~~" in err


def test_check_json(tmp_path, capsys):
    bad = tmp_path / "bad.ael"
    bad.write_text("workflow w { step s { path: 1 } }")
    assert main(["check", str(bad), "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False and data["diagnostics"][0]["code"] == "E0112"


def test_missing_file(capsys):
    assert main(["check", "/nonexistent.ael"]) == 2


def test_ast_dump(capsys):
    assert main(["ast", EXAMPLE]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["node"] == "Module" and data["workflows"][0]["name"] == "summarize_documents"


def test_check_runs_semantic_analysis(tmp_path, capsys):
    bad = tmp_path / "bad.ael"
    bad.write_text("workflow w { permissions: read_only step s { use filesystem.scan path: input.nope } output { o = s } }")
    assert main(["check", str(bad)]) == 1
    assert "E0207" in capsys.readouterr().err
    assert main(["check", str(bad), "--syntax-only"]) == 0


def test_check_with_extra_manifest(tmp_path, capsys):
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"manifest_version": 1, "capabilities": [
        {"name": "demo.echo", "version": "1.0.0", "input": {"text": "String"}, "output": "String"}]}))
    src = tmp_path / "w.ael"
    src.write_text('workflow w { step e { use demo.echo text: "hi" } output { o = e } }')
    assert main(["check", str(src)]) == 1
    assert main(["check", str(src), "--manifest", str(manifest)]) == 0
    manifest.write_text("{")
    assert main(["check", str(src), "--manifest", str(manifest)]) == 2


def test_capabilities_commands(capsys):
    assert main(["capabilities", "list"]) == 0
    assert "filesystem.scan@1.0.0" in capsys.readouterr().out
    assert main(["capabilities", "describe", "filesystem.scan@1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["output"] == "List<File>"
    assert main(["capabilities", "describe", "filesystem.raed"]) == 1
    assert "did you mean filesystem.read" in capsys.readouterr().err
    assert main(["builtins"]) == 0
    assert "default(T?, T) -> T" in capsys.readouterr().out


def test_compile_plan_visualize(tmp_path, capsys):
    out = tmp_path / "ir.json"
    assert main(["compile", EXAMPLE, "-o", str(out)]) == 0
    doc = json.loads(out.read_text())
    assert doc["version"] == "ael-ir/1"
    capsys.readouterr()
    assert main(["plan", str(out)]) == 0
    assert "stage 1" in capsys.readouterr().out
    assert main(["visualize", EXAMPLE, "--workflow", "summarize_documents"]) == 0
    assert capsys.readouterr().out.startswith("flowchart TD")
    assert main(["plan", EXAMPLE, "--workflow", "nope"]) == 2
    assert main(["ir", EXAMPLE]) == 0
    assert json.loads(capsys.readouterr().out)["workflows"]


def test_compile_refuses_invalid_source(tmp_path, capsys):
    bad = tmp_path / "bad.ael"
    bad.write_text("workflow w { step s { use nope.x } }")
    assert main(["compile", str(bad)]) == 1
    assert "E0301" in capsys.readouterr().err
    broken = tmp_path / "broken.json"
    broken.write_text('{"version": "ael-ir/1", "workflows": {}}')
    assert main(["plan", str(broken)]) == 1


ROOT = Path(__file__).parent.parent


def open_policy(tmp_path):
    policy = tmp_path / "open.toml"
    policy.write_text('[permissions]\n"filesystem.read" = ["/"]\n"filesystem.write" = ["/"]\n')
    return str(policy)


def test_run_command(tmp_path, capsys):
    mocks = str(ROOT / "examples" / "mocks" / "summarize_documents.json")
    pol = ["--policy", open_policy(tmp_path)]
    assert main(["run", EXAMPLE, "-i", "directory=/docs", "--mock", mocks, "-q", *pol]) == 0
    assert json.loads(capsys.readouterr().out) == {"report": "out/report.md", "count": 2}
    assert main(["run", EXAMPLE, "-i", "directory=/docs", "--mock", mocks, "--json", *pol]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["status"] == "succeeded" and any(n["path"] == "for#1[1]/text" for n in record["nodes"])
    inputs = tmp_path / "in.json"
    inputs.write_text(json.dumps({"directory": "/docs", "pattern": "*.md"}))
    assert main(["run", EXAMPLE, "--inputs", str(inputs), "--mock", mocks, "-q", *pol]) == 0


def test_run_failures(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no ael.toml here: nothing is granted
    assert main(["run", EXAMPLE, "-i", "directory=/docs"]) == 1
    assert "no policy file" in capsys.readouterr().err
    assert main(["run", EXAMPLE, "-i", "nope=1"]) == 2
    assert main(["run", EXAMPLE, "-i", "directory"]) == 2
