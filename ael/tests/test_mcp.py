"""The MCP bridge: configuration, schema and effect mapping, sync, calls, drift, and workflows."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

from ael import mcp
from ael.capabilities import Registry
from ael.checker import check_source
from ael.cli import main
from ael.ir import lower
from ael.policy import Policy, PolicyError
from ael.runtime import Bindings, RunOptions, Runtime, resume
from ael.runtime.errors import CapabilityError
from ael.store import SQLiteStore

SERVER = str(Path(__file__).parent / "fake_mcp_server.py")


def policy(tmp_path, grants=None, approvals=None, **server):
    data = {"permissions": grants if grants is not None else {"mcp.notes": ["*"]},
            "mcp": {"servers": {"notes": {"command": [sys.executable, SERVER], "timeout": "5s", **server}}}}
    if approvals is not None:
        data["approvals"] = {"effects": approvals}
    return Policy.from_dict(data, base=str(tmp_path), source="test")


@pytest.fixture(autouse=True)
def fresh_pool():
    yield
    mcp.POOL.close()


def synced(tmp_path, **server):
    p = policy(tmp_path, **server)
    path = mcp.sync(p.mcp.servers["notes"], p.base)
    reg = Registry.default([str(path)])
    return p, reg, json.loads(path.read_text())


# ------------------------------------------------------------------ mapping


@pytest.mark.parametrize("schema,text", [
    ({"type": "string"}, "String"), ({"type": "integer"}, "Int"), ({"type": "number"}, "Float"),
    ({"type": "boolean"}, "Bool"), ({"type": "array", "items": {"type": "string"}}, "List<String>"),
    ({"type": "object", "additionalProperties": {"type": "integer"}}, "Map<String, Int>"),
    ({"type": "object", "properties": {"a": {}}}, "Any"), ({"enum": ["a", "b"]}, "String"),
    ({"type": ["string", "null"]}, "String?"), ({"anyOf": [{"type": "string"}]}, "Any"), ({}, "Any"),
])
def test_json_schema_to_types(schema, text):
    assert mcp.type_text(schema) == text


def test_names_become_snake_case():
    assert [mcp.snake(n) for n in ("searchNotes", "max-results", "HTTPGet", "9lives", "a__b")] == \
        ["search_notes", "max_results", "httpget", "t_9lives", "a_b"]


def test_effects_are_conservative_unless_trusted():
    read_only = {"name": "t", "annotations": {"readOnlyHint": True}}
    plain = {"name": "t"}
    server = mcp.ServerConfig("s", ("x",))
    assert mcp.effect_of(read_only, server) == ("external", False)  # hints are untrusted by default
    trusted = mcp.ServerConfig("s", ("x",), trust_annotations=True)
    assert mcp.effect_of(read_only, trusted) == ("read", True)
    assert mcp.effect_of(plain, trusted) == ("irreversible", False)  # MCP: destructive unless said otherwise
    assert mcp.effect_of({"name": "t", "annotations": {"destructiveHint": False, "openWorldHint": False}},
                         trusted) == ("write", False)
    override = mcp.ServerConfig("s", ("x",), effects=(("t", "read"),))
    assert mcp.effect_of(plain, override) == ("read", True)


def test_mcp_policy_section(tmp_path):
    p = policy(tmp_path, env={"A": "1"}, env_pass=["HOME"], effects={"searchNotes": "read"})
    server = p.mcp.servers["notes"]
    assert server.timeout_ms == 5000 and server.cwd == str(tmp_path) and server.env == (("A", "1"),)
    assert "mcp server notes" in p.describe()
    for bad in ({"command": "x", "shell": True}, {"command": []}, {"command": ["x"], "effects": {"t": "huge"}},
                {"command": ["x"], "env": {"A": 1}}, {"command": ["x"], "trust_annotations": "yes"}):
        with pytest.raises(PolicyError):
            Policy.from_dict({"mcp": {"servers": {"notes": bad}}}, base="/")
    with pytest.raises(PolicyError, match="lower_case"):
        Policy.from_dict({"mcp": {"servers": {"Bad-Name": {"command": ["x"]}}}}, base="/")


# ------------------------------------------------------------------ sync and calls


def test_sync_writes_pinned_contracts(tmp_path):
    p, reg, manifest = synced(tmp_path, effects={"searchNotes": "read"})
    names = [c["name"] for c in manifest["capabilities"]]
    assert names == ["mcp.notes.ask_back", "mcp.notes.delete_note", "mcp.notes.env", "mcp.notes.fail",
                     "mcp.notes.search_notes", "mcp.notes.slow"]  # both pages of tools/list
    search = reg.resolve("mcp.notes.search_notes")
    assert search.effect == "read" and [q.scope for q in search.permissions] == ["mcp.notes"]
    assert search.inputs["query"].required and not search.inputs["max_results"].required
    assert search.binding["mcp"]["args"] == {"query": "query", "max_results": "maxResults"}
    assert reg.resolve("mcp.notes.delete_note").effect == "external"  # not trusted, not overridden


def test_calls_map_arguments_and_results(tmp_path):
    p, reg, manifest = synced(tmp_path)
    binding = reg.resolve("mcp.notes.search_notes").binding["mcp"]
    out = mcp.call(binding, {"query": "purr", "max_results": 1}, p.mcp.servers["notes"])
    assert out["text"] == "Cats purr when content."
    assert out["structured"] == {"hits": ["cats"], "args": {"query": "purr", "maxResults": 1}}
    binding = reg.resolve("mcp.notes.fail").binding["mcp"]
    with pytest.raises(CapabilityError) as e:
        mcp.call(binding, {}, p.mcp.servers["notes"])
    assert e.value.type == "McpToolError" and "on fire" in str(e.value)
    ask = reg.resolve("mcp.notes.ask_back").binding["mcp"]
    assert mcp.call(ask, {}, p.mcp.servers["notes"])["text"] == "-32601"  # server requests are refused


def test_servers_get_only_the_environment_they_are_given(tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_TOKEN", "hunter2")
    monkeypatch.setenv("PASSED_ON", "yes")
    p, reg, _ = synced(tmp_path, env={"NOTES_DIR": "/n"}, env_pass=["PASSED_ON"])
    seen = mcp.call(reg.resolve("mcp.notes.env").binding["mcp"], {}, p.mcp.servers["notes"])["text"].split(",")
    assert "SECRET_TOKEN" not in seen and "NOTES_DIR" in seen and "PASSED_ON" in seen and "PATH" in seen


def test_a_changed_tool_is_refused_until_synced_again(tmp_path):
    p, reg, _ = synced(tmp_path)
    binding = reg.resolve("mcp.notes.search_notes").binding["mcp"]
    changed = policy(tmp_path, env={"FAKE_MCP_V2": "1"}).mcp.servers["notes"]
    with pytest.raises(CapabilityError) as e:
        mcp.call(binding, {"query": "purr"}, changed)
    assert e.value.type == "McpContractChanged" and "ael mcp sync" in str(e.value)


def test_timeouts_and_crashes(tmp_path):
    p, reg, _ = synced(tmp_path, timeout="1s")
    server = p.mcp.servers["notes"]
    with pytest.raises(CapabilityError) as e:
        mcp.call(reg.resolve("mcp.notes.slow").binding["mcp"], {"seconds": 3}, server)
    assert e.value.type == "McpTimeout"
    # the stuck server was dropped: the next call gets a fresh one
    assert mcp.call(reg.resolve("mcp.notes.search_notes").binding["mcp"], {"query": "bark"}, server)["text"]
    broken = mcp.ServerConfig("notes", (sys.executable, "-c", "import sys; print('bye', file=sys.stderr)"))
    with pytest.raises(CapabilityError) as e:
        mcp.Client(broken)
    assert e.value.type == "McpUnavailable" and "bye" in str(e.value)
    with pytest.raises(CapabilityError) as e:
        mcp.Client(mcp.ServerConfig("notes", ("/no/such/program",)))
    assert e.value.type == "McpUnavailable"


# ------------------------------------------------------------------ workflows


SRC = """
workflow find {
  input { word: String }
  permissions { mcp.notes: ["*"] }
  step hits { use mcp.notes.search_notes  query: input.word  max_results: 5 }
  step gone { use mcp.notes.delete_note  name: "cats" }
  output { text = hits.text  deleted = gone.text }
}
"""


def run_find(p, reg, **opts):
    result = check_source(SRC, reg)
    assert result.ok, [d.message for d in result.diagnostics.errors]
    doc = lower(result, SRC)
    assert doc["capabilities"]["mcp.notes.search_notes@1.0.0"]["binding"]["mcp"]["tool"] == "searchNotes"
    b = Bindings()
    b.bind_contracts(doc["capabilities"])
    return Runtime(doc, b, RunOptions(policy=p, workdir=p.base, **opts)).run_sync("find", {"word": "purr"})


def test_workflow_calls_mcp_tools_under_the_policy(tmp_path):
    _, reg, _ = synced(tmp_path)
    r = run_find(policy(tmp_path, approvals=[]), reg)
    assert r.ok, r.error
    assert r.outputs == {"text": "Cats purr when content.", "deleted": "deleted cats"}
    assert "E0304" in [d.code for d in check_source(SRC.replace('mcp.notes: ["*"]', 'mcp.other: ["*"]'),
                                                    reg).diagnostics.errors]
    r = run_find(policy(tmp_path, grants={}), reg)
    assert r.error["type"] == "PermissionDenied" and "mcp.notes" in r.error["message"]


def test_untrusted_tools_need_approval_and_can_wait(tmp_path):
    _, reg, _ = synced(tmp_path)
    store = SQLiteStore(str(tmp_path / "runs.sqlite3"))
    p = policy(tmp_path)  # default approvals: external and irreversible
    first = run_find(p, reg, store=store)
    assert first.status == "waiting" and first.pending_approvals == ["hits"]  # effects run in source order
    b = Bindings()
    b.bind_contracts(store.get_run(first.run_id)["ir"]["capabilities"])  # the pinned contracts, binding included
    store.decide(first.run_id, "hits", True, "tester")
    second = asyncio.run(resume(store, first.run_id, b, RunOptions(policy=p)))
    assert second.status == "waiting" and second.pending_approvals == ["gone"]
    store.decide(first.run_id, "gone", True, "tester")
    done = asyncio.run(resume(store, first.run_id, b, RunOptions(policy=p)))
    assert done.ok and done.outputs["deleted"] == "deleted cats" and done.nodes["hits"].restored
    store.close()


def test_cli_sync_list_and_check(tmp_path, monkeypatch, capsys):
    (tmp_path / "ael.toml").write_text(
        f'[permissions]\n"mcp.notes" = ["*"]\n\n[mcp.servers.notes]\ncommand = ["{sys.executable}", "{SERVER}"]\n'
        'effects = { searchNotes = "read" }\n')
    (tmp_path / "find.ael").write_text(SRC)
    monkeypatch.chdir(tmp_path)
    assert main(["check", "find.ael"]) != 0  # not synced yet: the tools are unknown
    capsys.readouterr()
    assert main(["mcp", "sync"]) == 0
    out = capsys.readouterr().out
    assert "notes: 6 tools" in out and "mcp.notes.search_notes  [read]" in out
    assert (tmp_path / ".ael" / "mcp" / "notes.json").is_file()
    assert main(["mcp", "list"]) == 0 and "needs mcp.notes" in capsys.readouterr().out
    assert main(["check", "find.ael"]) == 0
    assert main(["mcp", "sync", "nope"]) != 0


def test_the_mcp_example_end_to_end(tmp_path, monkeypatch, capsys):
    import shutil

    root = Path(__file__).parent.parent / "examples"
    shutil.copytree(root / "mcp", tmp_path / "mcp")
    shutil.copytree(root / "data", tmp_path / "data")
    toml = (tmp_path / "mcp" / "ael.toml").read_text().replace('"python3"', json.dumps(sys.executable))
    (tmp_path / "mcp" / "ael.toml").write_text(toml)
    monkeypatch.chdir(tmp_path / "mcp")
    assert main(["mcp", "sync"]) == 0
    assert main(["check", "search_notes.ael"]) == 0
    capsys.readouterr()
    assert main(["run", "search_notes.ael", "-i", "word=local", "--no-store", "-q"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["files"]["files"] == ["agents.md", "local-first.txt", "notes.txt"]
    assert out["hits"].startswith("local-first.txt:1: Local-first software")
