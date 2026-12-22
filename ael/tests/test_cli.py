import json
from pathlib import Path

from ael.cli import main

EXAMPLE = str(Path(__file__).parent.parent / "examples" / "summarize_documents.ael")


def test_check_ok(capsys):
    assert main(["check", EXAMPLE]) == 0
    assert "syntax OK" in capsys.readouterr().out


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
