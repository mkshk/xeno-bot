"""Directory watching: settling, de-duplication by content, state, and `ael watch`."""
import json
import os
import time

import pytest

from ael.cli import main
from ael.watch import Watcher, state_path


class Clock:
    def __init__(self):
        self.offset = 0.0

    def __call__(self):
        return time.time() + self.offset


def watcher(tmp_path, **kw):
    inbox = tmp_path / "inbox"
    inbox.mkdir(exist_ok=True)
    clock = kw.pop("clock", Clock())
    return Watcher(inbox, tmp_path / "state.json", clock=clock, **kw), inbox, clock


def write(path, text, age=0.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    t = time.time() - age
    os.utime(path, (t, t))


def names(ready):
    return [p.name for p, _ in ready]


def test_a_file_is_handed_over_once_it_has_settled(tmp_path):
    w, inbox, clock = watcher(tmp_path, settle_s=60)
    write(inbox / "a.txt", "one")
    assert w.poll() == []  # just written: wait
    assert names(w.poll()) == ["a.txt"]  # unchanged since the last poll
    write(inbox / "old.txt", "x", age=120)
    w2, _, _ = watcher(tmp_path, settle_s=60)
    assert names(w2.poll()) == ["old.txt"]  # a fresh watcher: only what is old enough is ready at once


def test_processed_content_is_not_processed_again(tmp_path):
    w, inbox, clock = watcher(tmp_path, settle_s=0)
    write(inbox / "a.txt", "one")
    [(path, fp)] = w.poll()
    w.record(path, fp, "run1", "succeeded")
    assert w.poll() == []
    os.utime(path, None)  # touched, same content
    assert w.poll() == []
    write(inbox / "a.txt", "two")
    assert names(w.poll()) == ["a.txt"]
    again = Watcher(inbox, tmp_path / "state.json", clock=clock, settle_s=0)  # a restarted watcher
    assert names(again.poll()) == ["a.txt"]  # "two" was never recorded
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["files"]["a.txt"]["run_id"] == "run1"


def test_skips_temporary_hidden_and_unmatched_files(tmp_path):
    w, inbox, _ = watcher(tmp_path, settle_s=0, pattern="*.txt", recursive=True)
    for name in ("a.txt", "b.txt.part", ".hidden.txt", "c.pdf", "d.txt~", "sub/e.txt", ".git/f.txt"):
        write(inbox / name, "x")
    assert names(w.poll()) == ["a.txt", "e.txt"]
    flat, _, _ = watcher(tmp_path, settle_s=0, pattern="*.txt")
    assert names(flat.poll()) == ["a.txt"]


def test_state_paths_differ_per_watch(tmp_path):
    a = state_path(tmp_path, tmp_path / "in", "w.ael", "w", "file")
    assert a != state_path(tmp_path, tmp_path / "in", "w.ael", "w", "other")
    assert a.parent == tmp_path / ".ael" / "watch"


WORKFLOW = """
workflow ingest {
  input { file: Path }
  permissions { filesystem.read: ["inbox"]  filesystem.write: ["out"] }
  step doc { use filesystem.read  path: input.file  verify { expect doc.size < 20, "too big" } }
  step saved {
    use filesystem.write
    path: "out/${doc.size}.txt"
    content: doc.content
    overwrite: true
  }
  output { saved = saved.path }
}
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / "ael.toml").write_text('[permissions]\n"filesystem.read" = ["inbox"]\n"filesystem.write" = ["out"]\n')
    (tmp_path / "ingest.ael").write_text(WORKFLOW)
    (tmp_path / "inbox").mkdir()
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_cli_watch_once(project, capsys):
    write(project / "inbox" / "a.txt", "hello", age=10)
    write(project / "inbox" / "big.txt", "x" * 50, age=10)
    args = ["watch", "inbox", "ingest.ael", "--file-input", "file", "--once", "--interval", "1", "-q"]
    assert main(args) == 1  # one run failed
    out = capsys.readouterr().out
    inbox = (project / "inbox").resolve()
    assert f"succeeded {inbox / 'a.txt'}  run " in out
    assert f"failed    {inbox / 'big.txt'}  run " in out and "too big" in out
    assert (project / "out" / "5.txt").read_text() == "hello"
    assert main(args) == 0  # nothing new: the failed file is not retried until it changes
    assert capsys.readouterr().out == ""
    write(project / "inbox" / "big.txt", "small now", age=10)
    assert main(args) == 0 and "succeeded" in capsys.readouterr().out
    assert main(["runs"]) == 0 and capsys.readouterr().out.count("ingest") == 3


def test_cli_watch_needs_the_directory_granted(project, capsys):
    (project / "elsewhere").mkdir()
    assert main(["watch", "elsewhere", "ingest.ael", "--file-input", "file", "--once"]) == 1
    assert "does not grant filesystem.read" in capsys.readouterr().err
    assert main(["watch", "inbox", "ingest.ael", "--file-input", "nope", "--once"]) == 2


def test_cli_watch_once_waits_for_files_written_just_now(project, capsys):
    write(project / "inbox" / "new.txt", "fresh")  # modified this instant: not settled on the first look
    assert main(["watch", "inbox", "ingest.ael", "--file-input", "file", "--once", "--interval", "0.3", "-q"]) == 0
    assert "succeeded" in capsys.readouterr().out and (project / "out" / "5.txt").read_text() == "fresh"
