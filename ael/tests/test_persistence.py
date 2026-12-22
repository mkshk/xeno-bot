"""Run store, checkpoints, resume, stored approvals and replay."""
import asyncio
import io
import json
import os

import pytest

from ael.capabilities import Registry
from ael.checker import check_source
from ael.ir import lower
from ael.policy import Policy
from ael.runtime import Bindings, RunOptions, Runtime, replay, resume
from ael.store import SQLiteStore, StoreError, args_hash, open_store

REG = Registry.default()
REG.add_manifest({"manifest_version": 1, "capabilities": [{
    "name": "notify.send", "version": "1.0.0", "description": "send a message (test)", "effect": "external",
    "idempotent": False, "input": {"to": "String"}, "output": "Bool",
    "permissions": [{"scope": "notify.send", "target": "to"}]}]}, "test")
SCOPES = REG.scopes()
HEAD = 'permissions { filesystem.read: ["/d"]  filesystem.delete: ["/d"]  notify.send: ["*"] }'


def compile_src(body, head=HEAD):
    src = f"workflow w {{ {head} {body} }}"
    result = check_source(src, REG)
    assert result.ok, [(d.code, d.message) for d in result.diagnostics.errors]
    return lower(result, src)


class Fake:
    """Capability implementations that count calls and fail on demand."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.fail: set[str] = set()
        self.slow: set[str] = set()
        self.keys: list[str] = []

    def bindings(self):
        b = Bindings()

        async def read(args, ctx):
            self.calls.append(("read", args["path"]))
            if args["path"] in self.fail:
                raise RuntimeError(f"cannot read {args['path']}")
            return {"path": args["path"], "content": "c" + args["path"][-1], "size": 2}

        async def delete(args, ctx):
            self.calls.append(("delete", args["path"]))
            return True

        async def send(args, ctx):
            self.calls.append(("send", args["to"]))
            self.keys.append(ctx.idempotency_key)
            if args["to"] in self.slow:
                await asyncio.sleep(10)
            if args["to"] in self.fail:
                raise RuntimeError("smtp down")
            return True

        b.bind("filesystem.read", read)
        b.bind("filesystem.delete", delete)
        b.bind("notify.send", send)
        return b

    def count(self, kind):
        return sum(1 for k, _ in self.calls if k == kind)


@pytest.fixture
def store(tmp_path):
    s = SQLiteStore(str(tmp_path / "runs.sqlite3"))
    yield s
    s.close()


def opts(store, approvals=False, **kw):
    return RunOptions(store=store, policy=Policy.permissive(SCOPES, approvals=approvals), workdir="/", **kw)


def go(doc, fake, options, inputs=None):
    return Runtime(doc, fake.bindings(), options).run_sync("w", inputs or {})


# ------------------------------------------------------------------ store


def test_store_crud(store):
    run = {"run_id": "abcdef123456", "workflow": "w", "ir": {"x": 1}, "inputs": {"a": 1}, "workdir": "/"}
    assert store.begin_run(run) == 1
    assert store.begin_run(run) == 2
    assert store.get_run("abcd")["executions"] == 2 and store.get_run("abc") is None  # prefix needs 4 chars
    store.finish_run("abcdef123456", "succeeded", {"o": 1}, None)
    got = store.get_run("abcdef123456")
    assert got["status"] == "succeeded" and got["outputs"] == {"o": 1} and got["ir"] == {"x": 1}
    store.save_node("abcdef123456", {"path": "s", "kind": "step", "state": "RUNNING", "attempts": 1})
    store.save_node("abcdef123456", {"path": "s", "kind": "step", "state": "SUCCEEDED", "attempts": 1,
                                     "result": {"k": [1, 2]}, "idempotent": False})
    [node] = store.nodes("abcdef123456")
    assert node["state"] == "SUCCEEDED" and node["result"] == {"k": [1, 2]} and node["idempotent"] is False
    store.add_event("abcdef123456", 1, 0, {"t_ms": 0.0, "event": "run_started", "mode": "run"})
    assert store.events("abcdef123456") == [{"execution": 1, "t_ms": 0.0, "event": "run_started", "mode": "run"}]
    assert [r["run_id"] for r in store.list_runs()] == ["abcdef123456"]


def test_store_approvals_follow_arguments(store):
    req = {"capability": "c@1", "effect": "external", "args": {"to": "a"}, "args_hash": "h1"}
    store.request_approval("r", "n", req)
    assert store.approval("r", "n")["status"] == "pending"
    assert store.decide("r", "n", True, "me") and not store.decide("r", "other", True, "me")
    store.request_approval("r", "n", req)  # same arguments: the decision stands
    assert store.approval("r", "n")["status"] == "approved"
    store.request_approval("r", "n", {**req, "args_hash": "h2"})  # different arguments: ask again
    assert store.approval("r", "n")["status"] == "pending" and store.approval("r", "n")["decided_by"] is None
    assert [a["path"] for a in store.approvals("r")] == ["n"]


def test_open_store_urls(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert isinstance(open_store("a.sqlite3"), SQLiteStore)
    assert open_store("sqlite:///rel/b.sqlite3").path == "rel/b.sqlite3"
    assert open_store(f"sqlite:///{tmp_path}/c.sqlite3").path == f"{tmp_path}/c.sqlite3"
    assert (tmp_path / "rel" / "b.sqlite3").exists()
    assert (tmp_path / "rel" / "b.sqlite3").stat().st_mode & 0o777 == 0o600
    assert (tmp_path / "rel").stat().st_mode & 0o777 == 0o700


def test_args_hash_is_canonical():
    assert args_hash({"a": 1, "b": [1, 2]}) == args_hash({"b": [1, 2], "a": 1})
    assert args_hash({"a": 1}) != args_hash({"a": 2})


# ------------------------------------------------------------------ checkpoints and resume

CHAIN = '''
step a { use filesystem.read path: "/d/a" }
step b { use filesystem.read path: "/d/b${a.content}" }
output { o = b.content }
'''


def test_run_is_checkpointed(store):
    fake = Fake()
    r = go(compile_src(CHAIN), fake, opts(store))
    assert r.ok and r.outputs == {"o": "ca"}
    run = store.get_run(r.run_id)
    assert run["status"] == "succeeded" and run["outputs"] == {"o": "ca"} and run["inputs"] == {}
    nodes = {n["path"]: n for n in store.nodes(r.run_id)}
    assert nodes["a"]["state"] == "SUCCEEDED" and nodes["a"]["result"]["content"] == "ca"
    assert nodes["b"]["args_hash"] == r.nodes["b"].args_hash and len(nodes["b"]["args_hash"]) == 64
    events = store.events(r.run_id)
    assert events[0]["event"] == "run_started" and events[-1]["event"] == "run_finished"
    assert len(events) == len(r.events)


def test_resume_reuses_succeeded_steps(store):
    fake = Fake()
    fake.fail.add("/d/bca")
    doc = compile_src(CHAIN)
    first = go(doc, fake, opts(store))
    assert first.status == "failed" and first.error["step"] == "b"
    assert fake.calls == [("read", "/d/a"), ("read", "/d/bca")]
    fake.fail.clear()
    second = asyncio.run(resume(store, first.run_id, fake.bindings(), opts(store)))
    assert second.ok and second.outputs == {"o": "ca"} and second.run_id == first.run_id
    assert second.execution == 2 and second.mode == "resume"
    assert fake.calls[2:] == [("read", "/d/bca")]  # `a` came from its checkpoint
    assert second.nodes["a"].restored and not second.nodes["b"].restored
    assert store.get_run(first.run_id)["status"] == "succeeded"
    with pytest.raises(StoreError, match="already succeeded"):
        asyncio.run(resume(store, first.run_id, fake.bindings(), opts(store)))


def test_resume_reruns_a_step_whose_arguments_changed(store):
    fake = Fake()
    fake.fail.add("/d/bca")
    first = go(compile_src(CHAIN), fake, opts(store))
    # pretend `a` read something else last time: its successor's checkpoint no longer matches
    store.save_node(first.run_id, {**{n["path"]: n for n in store.nodes(first.run_id)}["a"],
                                   "args_hash": "stale"})
    fake.fail.clear()
    second = asyncio.run(resume(store, first.run_id, fake.bindings(), opts(store)))
    assert second.ok and fake.count("read") == 4


def test_resume_refuses_running_runs_without_force(store):
    fake = Fake()
    store.begin_run({"run_id": "deadbeef0000", "workflow": "w", "ir": compile_src(CHAIN), "inputs": {},
                     "workdir": "/"})
    with pytest.raises(StoreError, match="--force"):
        asyncio.run(resume(store, "deadbeef0000", fake.bindings(), opts(store)))
    r = asyncio.run(resume(store, "deadbeef0000", fake.bindings(), opts(store), force=True))
    assert r.ok and r.execution == 2


# ------------------------------------------------------------------ approvals

DELETE = '''
step a { use filesystem.read path: "/d/a" }
step gone { use filesystem.delete path: "/d/${a.content}" }
output { o = gone }
'''


def test_approval_pauses_then_resumes(store):
    fake = Fake()
    first = go(compile_src(DELETE), fake, opts(store, approvals=True))
    assert first.status == "waiting" and first.pending_approvals == ["gone"]
    assert first.nodes["gone"].state == "WAITING_FOR_APPROVAL" and fake.count("delete") == 0
    assert store.get_run(first.run_id)["status"] == "waiting"
    [pending] = store.approvals(first.run_id)
    assert pending["capability"].startswith("filesystem.delete") and pending["args"] == {"path": "/d/ca"}
    # resuming before a decision just waits again
    again = asyncio.run(resume(store, first.run_id, fake.bindings(), opts(store, approvals=True)))
    assert again.status == "waiting" and fake.count("delete") == 0
    assert store.decide(first.run_id, "gone", True, "tester")
    done = asyncio.run(resume(store, first.run_id, fake.bindings(), opts(store, approvals=True)))
    assert done.ok and done.outputs == {"o": True}
    assert fake.count("read") == 1 and fake.count("delete") == 1
    granted = [e for e in done.events if e["event"] == "approval_granted"]
    assert granted == [{**granted[0], "node": "gone", "by": "tester", "stored": True}]


def test_denied_approval_fails_on_resume(store):
    fake = Fake()
    first = go(compile_src(DELETE), fake, opts(store, approvals=True))
    store.decide(first.run_id, "gone", False, "tester")
    r = asyncio.run(resume(store, first.run_id, fake.bindings(), opts(store, approvals=True)))
    assert r.status == "failed" and r.error["type"] == "ApprovalDenied" and "tester" in r.error["message"]
    assert fake.count("delete") == 0


def test_interactive_approval_is_recorded(store):
    fake = Fake()
    r = go(compile_src(DELETE), fake, opts(store, approvals=True, approver=lambda req: True))
    assert r.ok and store.approval(r.run_id, "gone")["status"] == "approved"
    assert store.approval(r.run_id, "gone")["decided_by"] == "approver"


def test_without_a_store_unanswered_approval_denies():
    fake = Fake()
    r = go(compile_src(DELETE), fake, opts(None, approvals=True))
    assert r.status == "failed" and r.error["type"] == "ApprovalDenied"


def test_pause_lets_running_siblings_finish_and_starts_nothing_new(store):
    fake = Fake()
    body = '''
    parallel {
        step gone { use filesystem.delete path: "/d/x" }
        step a { use filesystem.read path: "/d/a" }
    }
    step b { use filesystem.read path: "/d/b" }
    output { o = a.content }
    '''
    r = go(compile_src(body), fake, opts(store, approvals=True))
    assert r.status == "waiting" and r.nodes["a"].state == "SUCCEEDED"
    assert r.nodes["b"].state == "CANCELLED" and ("read", "/d/b") not in fake.calls


def test_pause_inside_for_each(store):
    fake = Fake()
    body = '''
    for each p in ["/d/1", "/d/2"] parallel 2 {
        step gone { use filesystem.delete path: p }
    }
    output { n = len(gone) }
    '''
    doc = compile_src(body)
    r = go(doc, fake, opts(store, approvals=True))
    assert r.status == "waiting" and sorted(r.pending_approvals) == ["for#1[0]/gone", "for#1[1]/gone"]
    store.decide(r.run_id, "for#1[0]/gone", True, "t")
    store.decide(r.run_id, "for#1[1]/gone", True, "t")
    done = asyncio.run(resume(store, r.run_id, fake.bindings(), opts(store, approvals=True)))
    assert done.ok and done.outputs == {"n": 2} and fake.count("delete") == 2


# ------------------------------------------------------------------ interrupted effects

SEND = '''
parallel {
    step sent { use notify.send to: "ops" }
    step boom { use filesystem.read path: "/d/boom" }
}
output { o = sent }
'''


def test_interrupted_non_idempotent_effect_needs_approval(store):
    fake = Fake()
    fake.slow.add("ops")
    fake.fail.add("/d/boom")
    first = go(compile_src(SEND), fake, opts(store))  # boom fails while `sent` is in flight
    assert first.status == "failed" and first.nodes["sent"].state == "CANCELLED"
    assert {n["path"]: n for n in store.nodes(first.run_id)}["sent"]["attempts"] == 1
    fake.slow.clear()
    fake.fail.clear()
    # the policy needs no approval for external effects here, but the interruption does
    second = asyncio.run(resume(store, first.run_id, fake.bindings(), opts(store)))
    assert second.status == "waiting" and second.pending_approvals == ["sent"]
    assert "interrupted" in store.approval(first.run_id, "sent")["reason"] and fake.count("send") == 1
    # resuming again without a decision must still not send
    third = asyncio.run(resume(store, first.run_id, fake.bindings(), opts(store)))
    assert third.status == "waiting" and fake.count("send") == 1
    store.decide(first.run_id, "sent", True, "t")
    done = asyncio.run(resume(store, first.run_id, fake.bindings(), opts(store)))
    assert done.ok and fake.count("send") == 2
    assert fake.keys[0] == fake.keys[1] and fake.keys[0].startswith(first.run_id + ":sent:")


def test_interrupted_idempotent_effect_is_simply_repeated(store):
    fake = Fake()
    body = '''
    parallel {
        step gone { use filesystem.delete path: "/d/x" }
        step boom { use filesystem.read path: "/d/boom" }
    }
    output { o = gone }
    '''
    doc = compile_src(body)
    first_id = None

    slow_delete = Bindings()

    async def delete(args, ctx):
        await asyncio.sleep(10)

    async def read(args, ctx):
        raise RuntimeError("no")

    slow_delete.bind("filesystem.delete", delete)
    slow_delete.bind("filesystem.read", read)
    first = Runtime(doc, slow_delete, opts(store)).run_sync("w", {})
    first_id = first.run_id
    assert first.nodes["gone"].state == "CANCELLED"
    second = asyncio.run(resume(store, first_id, fake.bindings(), opts(store)))
    assert second.ok and fake.count("delete") == 1  # delete is idempotent: no approval needed


# ------------------------------------------------------------------ replay


def test_replay_matches_without_calling_anything(store):
    fake = Fake()
    first = go(compile_src(CHAIN + ""), fake, opts(store))
    report = asyncio.run(replay(store, first.run_id))
    assert report.matches, report.differences
    assert report.result.outputs == first.outputs and len(fake.calls) == 2
    replayed = store.get_run(report.result.run_id)
    assert replayed["mode"] == "replay" and replayed["parent_run_id"] == first.run_id
    assert all(r.restored for r in report.result.nodes.values() if r.kind == "step")


def test_replay_reproduces_a_failure(store):
    fake = Fake()
    fake.fail.add("/d/boom")
    fake.slow.add("ops")
    first = go(compile_src(SEND), fake, opts(store))
    assert first.status == "failed"
    report = asyncio.run(replay(store, first.run_id))
    assert report.matches, report.differences
    assert report.result.error["step"] == "boom" and fake.count("send") == 1


def test_replay_detects_divergence(store):
    fake = Fake()
    first = go(compile_src(CHAIN), fake, opts(store))
    nodes = {n["path"]: n for n in store.nodes(first.run_id)}
    store.save_node(first.run_id, {**nodes["a"], "result": {"path": "/d/a", "content": "zz", "size": 2}})
    report = asyncio.run(replay(store, first.run_id))
    assert not report.matches and report.result.error["type"] == "ReplayDiverged"
    assert "arguments differ" in report.result.error["message"] and len(fake.calls) == 2


def test_replay_refuses_unfinished_runs(store):
    fake = Fake()
    r = go(compile_src(DELETE), fake, opts(store, approvals=True))
    with pytest.raises(StoreError, match="waiting"):
        asyncio.run(replay(store, r.run_id))


def test_verify_checks_are_checkpointed(store):
    fake = Fake()
    body = '''
    step a { use filesystem.read path: "/d/a" }
    verify there { check filesystem.exists { path: "/d/a" } }
    step b { use filesystem.read path: "/d/b"  after: [there] }
    output { o = b.content }
    '''
    exists_calls = []

    def exists(args, ctx):
        exists_calls.append(args["path"])
        return True

    b = fake.bindings()
    b.bind("filesystem.exists", exists)
    fake.fail.add("/d/b")
    doc = compile_src(body)
    first = Runtime(doc, b, opts(store)).run_sync("w", {})
    assert first.status == "failed" and exists_calls == ["/d/a"]
    fake.fail.clear()
    second = asyncio.run(resume(store, first.run_id, b, opts(store)))
    assert second.ok and exists_calls == ["/d/a"]


# ------------------------------------------------------------------ postgres (optional)

PG_DSN = os.environ.get("AEL_TEST_POSTGRES")


@pytest.mark.skipif(not PG_DSN, reason="set AEL_TEST_POSTGRES to a throwaway database DSN")
def test_postgres_store_end_to_end():
    import uuid

    schema = "ael_test_" + uuid.uuid4().hex[:8]
    store = open_store(f"{PG_DSN}#schema={schema}")
    try:
        fake = Fake()
        fake.fail.add("/d/bca")
        first = go(compile_src(CHAIN), fake, opts(store))
        assert first.status == "failed"
        fake.fail.clear()
        second = asyncio.run(resume(store, first.run_id[:6], fake.bindings(), opts(store)))
        assert second.ok and fake.count("read") == 3
        assert asyncio.run(replay(store, first.run_id)).matches
        paused = go(compile_src(DELETE), fake, opts(store, approvals=True))
        assert paused.status == "waiting"
        store.decide(paused.run_id, "gone", True, "t")
        assert asyncio.run(resume(store, paused.run_id, fake.bindings(), opts(store, approvals=True))).ok
        assert store.approvals(paused.run_id, status=None)[0]["status"] == "approved"
    finally:
        store._execute(f"DROP SCHEMA {schema} CASCADE")
        store.close()


# ------------------------------------------------------------------ CLI

CLEANUP = '''
workflow cleanup {
  input { target: Path }
  permissions { filesystem.read: [input.target]  filesystem.delete: [input.target] }
  step before { use filesystem.exists path: input.target }
  step removed { use filesystem.delete path: input.target }
  output { existed = before  removed = removed }
}
'''


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AEL_STORE")  # the default: .ael/runs.sqlite3 here
    (tmp_path / "cleanup.ael").write_text(CLEANUP)
    (tmp_path / "ael.toml").write_text('[permissions]\n"filesystem.read" = ["trash"]\n'
                                       '"filesystem.delete" = ["trash"]\n')
    (tmp_path / "trash").mkdir()
    (tmp_path / "trash" / "x.txt").write_text("junk")
    return tmp_path


def last_run(capsys):
    from ael.cli import main

    capsys.readouterr()
    assert main(["runs", "--json"]) == 0
    return json.loads(capsys.readouterr().out)[0]


def test_cli_pause_approve_resume_replay(project, capsys, monkeypatch):
    from ael.cli import main

    monkeypatch.setattr("sys.stdin", io.StringIO(""))  # not a terminal: nobody to ask
    assert main(["run", "cleanup.ael", "-i", "target=trash/x.txt"]) == 3
    err = capsys.readouterr().err
    assert "waiting for approval of removed" in err and "ael approve" in err
    assert (project / ".ael" / "runs.sqlite3").exists() and (project / "trash" / "x.txt").exists()
    run = last_run(capsys)
    assert run["status"] == "waiting" and run["pending_approvals"] == 1
    rid = run["run_id"]

    assert main(["inspect", rid[:6]]) == 0
    out = capsys.readouterr().out
    assert "WAITING_FOR_APPROVAL" in out and "path: trash/x.txt" in out
    assert main(["approve", rid]) == 0 and "removed" in capsys.readouterr().out  # lists, decides nothing
    assert main(["approve", rid, "nope"]) == 2
    assert main(["approve", rid, "removed"]) == 0 and "approved removed" in capsys.readouterr().out

    monkeypatch.chdir(project.parent)  # resume works from anywhere: workdir and policy come from the run
    store = f"sqlite:///{project}/.ael/runs.sqlite3"
    assert main(["resume", rid, "--store", store, "-q"]) == 0
    assert json.loads(capsys.readouterr().out) == {"existed": True, "removed": True}
    assert not (project / "trash" / "x.txt").exists()
    assert main(["resume", rid, "--store", store]) == 2  # already succeeded

    assert main(["replay", rid, "--store", store, "-q"]) == 0
    assert "matches" in capsys.readouterr().out
    assert main(["replay", rid, "--store", store, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["matches"] is True
    assert main(["inspect", rid, "--store", store, "--json"]) == 0
    record = json.loads(capsys.readouterr().out)
    assert record["run"]["executions"] == 2 and record["approvals"][0]["status"] == "approved"
    assert {e["execution"] for e in record["events"]} == {1, 2}


def test_cli_deny_and_no_store(project, capsys, monkeypatch):
    from ael.cli import main

    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert main(["run", "cleanup.ael", "-i", "target=trash/x.txt", "-q"]) == 3
    rid = last_run(capsys)["run_id"]
    assert main(["approve", rid, "--all", "--deny"]) == 0
    assert main(["resume", rid, "-q"]) == 1
    assert "ApprovalDenied" in capsys.readouterr().err
    assert (project / "trash" / "x.txt").exists()
    # without a store an unanswered approval is denied at once
    assert main(["run", "cleanup.ael", "-i", "target=trash/x.txt", "-q", "--no-store"]) == 1
    assert main(["run", "cleanup.ael", "-i", "target=trash/x.txt", "-q", "--yes"]) == 0
    assert not (project / "trash" / "x.txt").exists()


def test_cli_store_errors(tmp_path, capsys, monkeypatch):
    from ael.cli import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AEL_STORE")
    assert main(["runs"]) == 2 and "no run store" in capsys.readouterr().err
    assert not (tmp_path / ".ael").exists()  # reading commands never create a store
    SQLiteStore(str(tmp_path / ".ael" / "runs.sqlite3")).close()
    assert main(["runs"]) == 0 and "no runs stored" in capsys.readouterr().out
    assert main(["inspect", "zzzzzz"]) == 2 and main(["replay", "zzzzzz"]) == 2
