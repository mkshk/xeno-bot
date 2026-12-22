import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from ael.capabilities import Registry
from ael.capabilities.impl import document, filesystem
from ael.checker import check_source
from ael.ir import lower
from ael.permissions import PermissionSet
from ael.policy import Policy
from ael.runtime import Bindings, MockProvider, RunOptions, Runtime
from ael.runtime.bindings import CallContext
from ael.runtime.errors import CapabilityError, PermissionDenied

ROOT = Path(__file__).parent.parent
REG = Registry.default()


def ctx_for(tmp_path, read=("",), write=("",)):
    perms = PermissionSet.from_values({"filesystem.read": list(read), "filesystem.write": list(write)}, str(tmp_path))
    return CallContext("run", "node", "cap", 1, permissions=perms, workdir=str(tmp_path),
                       limits={"max_file_bytes": 1000})


def make_pdf(path: Path, text: str) -> None:
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
    ]
    stream = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode()
    objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    path.write_bytes(out)


# ------------------------------------------------------------------ filesystem implementations


def test_scan(tmp_path):
    (tmp_path / "d" / "sub").mkdir(parents=True)
    for name in ("b.txt", "a.txt", "c.md"):
        (tmp_path / "d" / name).write_text(name)
    (tmp_path / "d" / "sub" / "z.txt").write_text("z")
    (tmp_path / "outside.txt").write_text("secret")
    (tmp_path / "d" / "leak.txt").symlink_to(tmp_path / "outside.txt")
    ctx = ctx_for(tmp_path, read=["d"])
    logs = []
    ctx.emit = lambda event, data: logs.append(data["message"])
    files = filesystem.scan({"path": "d", "pattern": "*.txt", "recursive": False, "limit": 10}, ctx)
    assert [f["path"] for f in files] == ["d/a.txt", "d/b.txt"]  # sorted; the symlink leading outside is skipped
    assert files[0]["extension"] == "txt" and files[0]["size"] == 5
    assert any("outside the granted paths" in m for m in logs)
    deep = filesystem.scan({"path": "d", "pattern": "*.txt", "recursive": True, "limit": 10}, ctx)
    assert "d/sub/z.txt" in [f["path"] for f in deep]
    assert len(filesystem.scan({"path": "d", "pattern": "*", "recursive": True, "limit": 2}, ctx)) == 2
    with pytest.raises(CapabilityError) as exc:
        filesystem.scan({"path": "nope"}, ctx)
    assert exc.value.type == "NotFound"


def test_read_limits_and_encoding(tmp_path):
    ctx = ctx_for(tmp_path)
    (tmp_path / "ok.txt").write_text("héllo")
    assert filesystem.read({"path": "ok.txt"}, ctx)["content"] == "héllo"
    (tmp_path / "big.txt").write_text("x" * 2000)
    with pytest.raises(CapabilityError) as exc:
        filesystem.read({"path": "big.txt"}, ctx)
    assert exc.value.type == "TooLarge"
    (tmp_path / "bin.dat").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(CapabilityError) as exc:
        filesystem.read({"path": "bin.dat"}, ctx)
    assert exc.value.type == "Encoding" and not exc.value.retryable


def test_write_is_idempotent_safe_and_creates_parents(tmp_path):
    ctx = ctx_for(tmp_path)
    r1 = filesystem.write({"path": "out/deep/a.txt", "content": "one"}, ctx)
    assert r1 == {"path": "out/deep/a.txt", "bytes": 3, "created": True}
    assert filesystem.write({"path": "out/deep/a.txt", "content": "one"}, ctx)["created"] is False
    with pytest.raises(CapabilityError) as exc:
        filesystem.write({"path": "out/deep/a.txt", "content": "two"}, ctx)
    assert exc.value.type == "Exists"
    assert filesystem.write({"path": "out/deep/a.txt", "content": "two", "overwrite": True}, ctx)["created"] is False
    assert (tmp_path / "out/deep/a.txt").read_text() == "two"
    assert not [p for p in (tmp_path / "out/deep").iterdir() if p.name.startswith(".ael-")]  # no temp files left


def test_copy_stat_exists_delete(tmp_path):
    ctx = ctx_for(tmp_path)
    (tmp_path / "src.txt").write_text("data")
    assert filesystem.copy({"from": "src.txt", "to": "c/dst.txt"}, ctx)["created"] is True
    assert filesystem.copy({"from": "src.txt", "to": "c/dst.txt"}, ctx)["created"] is False
    assert filesystem.stat({"path": "c/dst.txt"}, ctx)["size"] == 4
    assert filesystem.exists({"path": "c/dst.txt"}, ctx) is True
    assert filesystem.delete({"path": "c/dst.txt"}, ctx) is True
    assert filesystem.delete({"path": "c/dst.txt"}, ctx) is False  # idempotent
    with pytest.raises(CapabilityError):
        filesystem.delete({"path": "c"}, ctx)


def test_ctx_require(tmp_path):
    ctx = ctx_for(tmp_path, read=["a"])
    ctx.require("filesystem.read", "a/x")
    with pytest.raises(PermissionDenied):
        ctx.require("filesystem.read", "b/x")


# ------------------------------------------------------------------ documents


def test_document_formats(tmp_path):
    ctx = ctx_for(tmp_path)
    (tmp_path / "a.md").write_text("# Title\ntext")
    assert document.extract_text({"path": "a.md"}, ctx) == {"path": "a.md", "content": "# Title\ntext", "pages": 1,
                                                            "format": "md"}
    (tmp_path / "p.html").write_text("<html><head><style>x{}</style></head><body><h1>Hi</h1><p>one &amp; two</p>"
                                     "<script>bad()</script></body></html>")
    assert document.extract_text({"path": "p.html"}, ctx)["content"] == "Hi\n\none & two"
    (tmp_path / "x.docx").write_bytes(b"PK")
    with pytest.raises(CapabilityError) as exc:
        document.extract_text({"path": "x.docx"}, ctx)
    assert exc.value.type == "UnsupportedFormat"


def test_pdf_extraction(tmp_path):
    pytest.importorskip("pypdf")
    make_pdf(tmp_path / "doc.pdf", "Hello PDF")
    out = document.extract_text({"path": "doc.pdf", "max_pages": 10}, ctx_for(tmp_path))
    assert out["format"] == "pdf" and out["pages"] == 1 and "Hello PDF" in out["content"]


def test_pdf_without_pypdf(tmp_path, monkeypatch):
    make_pdf(tmp_path / "doc.pdf", "x")
    monkeypatch.setitem(sys.modules, "pypdf", None)
    with pytest.raises(CapabilityError) as exc:
        document.extract_text({"path": "doc.pdf"}, ctx_for(tmp_path))
    assert exc.value.type == "MissingDependency" and "ael[pdf]" in exc.value.message


# ------------------------------------------------------------------ enforcement in the runtime


def run(src, tmp_path, policy, inputs=None, approver=None, mocks=None, workflow=None):
    result = check_source(src, REG)
    assert result.ok, [(d.code, d.message) for d in result.diagnostics.errors]
    doc = lower(result, src)
    b = Bindings()
    b.bind_contracts(doc["capabilities"])
    if mocks:
        MockProvider(mocks).bind_into(b)
    opts = RunOptions(policy=policy, workdir=str(tmp_path), approver=approver)
    return Runtime(doc, b, opts).run_sync(workflow or next(iter(doc["workflows"])), inputs or {})


def policy(tmp_path, read=("data",), write=("out",), **kw):
    return Policy.from_dict({"permissions": {"filesystem.read": list(read), "filesystem.write": list(write),
                                             "filesystem.delete": ["out"]}, **kw}, str(tmp_path))


READ = """workflow w { input { p: Path } permissions { filesystem.read: [input.p] }
  step s { use filesystem.read path: input.p } output { c = s.content } }"""


def test_paths_are_checked_at_run_time(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "a.txt").write_text("A")
    (tmp_path / "secret.txt").write_text("S")
    pol = policy(tmp_path)
    assert run(READ, tmp_path, pol, {"p": "data/a.txt"}).outputs == {"c": "A"}
    r = run(READ, tmp_path, pol, {"p": "data/../secret.txt"})
    assert r.error["type"] == "PermissionDenied" and "do not overlap" in r.error["message"]
    (tmp_path / "data" / "link.txt").symlink_to(tmp_path / "secret.txt")
    assert run(READ, tmp_path, pol, {"p": "data/link.txt"}).error["type"] == "PermissionDenied"


def test_workflow_grants_narrow_the_policy(tmp_path):
    (tmp_path / "data" / "x").mkdir(parents=True)
    (tmp_path / "data" / "y.txt").write_text("Y")
    src = """workflow w { permissions { filesystem.read: ["data/x"] }
      step s { use filesystem.read path: "data/y.txt" } output { c = s.content } }"""
    r = run(src, tmp_path, policy(tmp_path))
    assert r.error["type"] == "PermissionDenied" and "data/y.txt" in r.error["message"]
    assert r.nodes["s"].state == "FAILED"


def test_nothing_runs_without_a_policy(tmp_path):
    r = run(READ, tmp_path, Policy.deny_all(), {"p": "a"})
    assert "policy grants nothing" in r.error["message"] and not any(
        e["event"] == "node_started" for e in r.events)


def test_approvals(tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "f.txt").write_text("x")
    src = """workflow w { permissions { filesystem.delete: ["out"] }
      step d { use filesystem.delete path: "out/f.txt" } output { gone = d } }"""
    pol = policy(tmp_path)
    r = run(src, tmp_path, pol)
    assert r.error["type"] == "ApprovalDenied" and (tmp_path / "out" / "f.txt").exists()
    seen = []
    r = run(src, tmp_path, pol, approver=lambda req: seen.append(req) or False)
    assert r.error["type"] == "ApprovalDenied" and seen[0]["capability"] == "filesystem.delete@1.0.0"
    assert seen[0]["args"] == {"path": "out/f.txt"} and seen[0]["effect"] == "irreversible"

    async def yes(req):
        return True

    r = run(src, tmp_path, pol, approver=yes)
    assert r.ok and r.outputs == {"gone": True} and not (tmp_path / "out" / "f.txt").exists()
    events = [e["event"] for e in r.events]
    assert events.index("approval_requested") < events.index("approval_granted") < events.index("node_succeeded")


def test_policy_can_require_approval_for_writes(tmp_path):
    src = """workflow w { permissions { filesystem.write: ["out"] }
      step s { use filesystem.write path: "out/a.txt" content: "x" } output { b = s.bytes } }"""
    pol = policy(tmp_path, approvals={"capabilities": ["filesystem.write"]})
    assert run(src, tmp_path, pol).error["type"] == "ApprovalDenied"
    assert run(src, tmp_path, pol, approver=lambda r: True).ok


def test_read_only_is_enforced_at_run_time_too(tmp_path):
    src = 'workflow w { permissions: read_only step s { use filesystem.exists path: "data" } output { e = s } }'
    result = check_source(src, REG)
    doc = lower(result, src)
    step = doc["workflows"]["w"]["graph"]["nodes"][0]
    step["effect"] = "write"  # a tampered IR document
    b = Bindings()
    b.bind_contracts(doc["capabilities"])
    r = Runtime(doc, b, RunOptions(policy=policy(tmp_path), workdir=str(tmp_path))).run_sync("w")
    assert r.error["type"] == "PermissionDenied" and "read_only" in r.error["message"]


def test_subworkflows_get_the_intersection(tmp_path):
    (tmp_path / "data" / "a").mkdir(parents=True)
    (tmp_path / "data" / "b").mkdir(parents=True)
    (tmp_path / "data" / "b" / "f.txt").write_text("B")
    src = """
      workflow inner { input { p: Path } permissions { filesystem.read: ["data"] }
        step s { use filesystem.read path: input.p } output { c = s.content } }
      workflow outer { permissions { filesystem.read: ["data/a"] }
        step r { use workflow.inner p: "data/b/f.txt" } output { c = r.c } }
    """
    r = run(src, tmp_path, policy(tmp_path), workflow="outer")
    assert r.status == "failed" and "PermissionDenied" == r.error["type"] and "data/b/f.txt" in r.error["message"]
    assert run(src.replace('["data/a"]', '["data"]'), tmp_path, policy(tmp_path), workflow="outer").outputs == {"c": "B"}


# ------------------------------------------------------------------ v0.1 acceptance: the examples, for real


@pytest.fixture
def examples(tmp_path):
    dest = tmp_path / "examples"
    shutil.copytree(ROOT / "examples", dest, ignore=shutil.ignore_patterns("out"))
    return dest


def run_example(examples, name, inputs, mocks=None):
    src = (examples / f"{name}.ael").read_text()
    return run(src, examples, Policy.find(examples), inputs, mocks=mocks)


def test_example_sequential_for_real(examples):
    r = run_example(examples, "summarize_documents", {"directory": "data/docs", "pattern": "*"})
    assert r.ok, r.error
    report = (examples / "out" / "report.md").read_text()
    assert report.startswith("# Report (3 files)") and "Local-first software" in report
    again = run_example(examples, "summarize_documents", {"directory": "data/docs", "pattern": "*"})
    assert again.ok and again.nodes["saved"].result["created"] is False  # idempotent re-run


def test_example_conditional_for_real(examples):
    mocks = json.loads((examples / "mocks" / "data_extract.json").read_text())
    r = run_example(examples, "triage_invoices", {"invoice": "data/invoices/acme-2026-11.txt"}, mocks)
    assert r.ok and r.outputs == {"needs_review": True}
    assert (examples / "out" / "reviewed" / "ACME-acme-2026-11.txt").read_text().startswith("ACME Corp")
    assert r.nodes["filed"].state == "SKIPPED"


def test_example_parallel_for_real(examples):
    r = run_example(examples, "compare_sources", {"left": "data/compare/left.txt", "right": "data/compare/right.txt"})
    assert r.ok and r.outputs == {"same": True}
    (examples / "data" / "compare" / "right.txt").write_text("different\n")
    r = run_example(examples, "compare_sources", {"left": "data/compare/left.txt", "right": "data/compare/right.txt"})
    assert r.ok and r.outputs == {"same": False}


def test_example_cannot_escape_its_policy(examples):
    r = run_example(examples, "summarize_documents", {"directory": "/etc"})
    assert r.error["type"] == "PermissionDenied"
