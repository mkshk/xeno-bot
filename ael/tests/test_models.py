"""Model roles, the Ollama / OpenAI-compatible clients, and the model-backed capabilities, against a fake server."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from ael.capabilities import Registry
from ael.checker import check_source
from ael.ir import lower
from ael.models import ModelConfig, ModelConfigError
from ael.models.schema import fit, json_schema, record_schema
from ael.policy import Policy, PolicyError
from ael.runtime import Bindings, CallContext, RunOptions, Runtime
from ael.runtime.errors import CapabilityError
from ael.capabilities.impl import llm, vector

ROOT = Path(__file__).parent.parent
REG = Registry.default()


class FakeServer:
    """Answers like Ollama (/api/*) or an OpenAI-compatible server (/v1/*). `routes[path]` -> fn(body) -> (code, json)."""

    def __init__(self):
        self.requests: list[tuple[str, dict]] = []
        self.routes: dict = {}
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _reply(self, body):
                fake.requests.append((self.path, body))
                route = fake.routes.get(self.path)
                code, data = route(body) if route else (404, {"error": "no route"})
                raw = json.dumps(data).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self._reply(json.loads(self.rfile.read(length) or b"{}"))

            def do_GET(self):
                self._reply({})

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def bodies(self, path):
        return [b for p, b in self.requests if p == path]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def ollama_chat(content, **extra):
    def route(body):
        text = content(body) if callable(content) else content
        return 200, {"model": body["model"], "message": {"role": "assistant", "content": text},
                     "done_reason": "stop", "prompt_eval_count": 12, "eval_count": 5, **extra}
    return route


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.close()


def config(server, **models):
    data = {"url": server.url, "options": {"num_ctx": 8192},
            "roles": {"default": "chat:1", "embed": {"model": "emb:1", "options": {"num_ctx": 2048}}}, **models}
    return Policy.from_dict({"models": data}, base="/", source="test").models


def ctx(models, attempt=1):
    logs = []
    c = CallContext("run", "node", "cap@1", attempt, lambda e, d: logs.append(d), models=models)
    c.logs = logs
    return c


# ------------------------------------------------------------------ configuration


def test_roles_from_policy(server):
    m = config(server, seed=7, timeout="90s", max_input_chars=100)
    chat, emb = m.roles["default"], m.roles["embed"]
    assert chat.model == "chat:1" and chat.provider == "ollama" and chat.url == server.url
    assert chat.options == {"num_ctx": 8192} and emb.options == {"num_ctx": 2048}
    assert chat.timeout_s == 90 and chat.max_input_chars == 100 and m.seed == 7
    assert "chat:1" in Policy.from_dict({"models": {"roles": {"default": "chat:1"}}}, base="/").describe()
    assert "none configured" in Policy.deny_all().describe()


@pytest.mark.parametrize("bad,message", [
    ({"roles": {}}, "at least one role"),
    ({"roles": {"default": "m"}, "provider": "cloud"}, "provider must be"),
    ({"roles": {"default": "m"}, "url": "ftp://x"}, r"http\(s\) URL"),
    ({"roles": {"default": {"provider": "ollama"}}}, "needs a model"),
    ({"roles": {"default": {"model": "m", "temperature": 1}}}, "unknown keys in role"),
    ({"roles": {"default": "m"}, "timeout": "soon"}, "duration"),
    ({"roles": {"default": "m"}, "allow_remote": "yes"}, "true or false"),
    ({"roles": {"default": "m"}, "keep_alive": "5m"}, "unknown keys"),
])
def test_bad_model_config(bad, message):
    with pytest.raises(PolicyError, match=message):
        Policy.from_dict({"models": bad}, base="/")


def test_unknown_role_and_no_models(server):
    with pytest.raises(CapabilityError, match="no model role 'big'") as exc:
        llm.generate({"prompt": "hi", "role": "big"}, ctx(config(server)))
    assert exc.value.type == "ModelUnavailable" and not exc.value.retryable
    with pytest.raises(CapabilityError, match=r"\[models\]"):
        llm.generate({"prompt": "hi"}, ctx(None))


def test_remote_servers_are_refused_unless_allowed():
    m = ModelConfig.from_dict({"url": "http://8.8.8.8:11434", "roles": {"default": "m"}})
    with pytest.raises(CapabilityError) as exc:
        llm.generate({"prompt": "hi"}, ctx(m))
    assert exc.value.type == "RemoteModelRefused" and not exc.value.retryable


# ------------------------------------------------------------------ ollama


def test_generate_sends_only_what_is_configured(server):
    server.routes["/api/chat"] = ollama_chat("hello there")
    c = ctx(config(server, seed=3), attempt=2)
    out = llm.generate({"prompt": "hi", "system": "be brief", "max_tokens": 50, "temperature": 0.0}, c)
    assert out == {"text": "hello there", "model": "chat:1", "input_tokens": 12, "output_tokens": 5,
                   "finished": True}
    [body] = server.bodies("/api/chat")
    assert body["messages"] == [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]
    assert body["options"] == {"num_ctx": 8192, "temperature": 0.0, "seed": 4, "num_predict": 50}  # seed + attempt
    assert "keep_alive" not in body and "format" not in body and body["stream"] is False
    assert body["think"] is False  # reasoning is opt-in
    assert c.logs[0]["model"] == "chat:1"


def test_thinking_flag_falls_back_for_models_without_it(server):
    calls = []

    def route(body):
        calls.append(dict(body))
        if "think" in body:
            return 400, {"error": "\"chat:1\" does not support thinking"}
        return ollama_chat("ok")(body)

    server.routes["/api/chat"] = route
    assert llm.generate({"prompt": "hi", "think": False}, ctx(config(server)))["text"] == "ok"
    assert [("think" in b) for b in calls] == [True, False]


def test_a_reply_cut_off_before_any_text_is_an_error(server):
    server.routes["/api/chat"] = lambda b: (200, {
        "model": "chat:1", "message": {"content": "", "thinking": "hmm " * 50}, "done_reason": "length",
        "eval_count": 120})
    with pytest.raises(CapabilityError, match="on reasoning without answering") as exc:
        llm.generate({"prompt": "hi", "max_tokens": 120, "think": True}, ctx(config(server)))
    assert exc.value.type == "ModelOutputInvalid"
    server.routes["/api/chat"] = ollama_chat("partial answer", done_reason="length")
    out = llm.generate({"prompt": "hi", "max_tokens": 3}, ctx(config(server)))
    assert out["text"] == "partial answer" and out["finished"] is False  # cut text is returned, and flagged


def test_http_errors_become_typed_errors(server):
    server.routes["/api/chat"] = lambda b: (404, {"error": "model 'chat:1' not found"})
    with pytest.raises(CapabilityError, match="ollama pull chat:1") as exc:
        llm.generate({"prompt": "hi"}, ctx(config(server)))
    assert exc.value.type == "ModelNotFound" and not exc.value.retryable
    server.routes["/api/chat"] = lambda b: (500, {"error": "CUDA out of memory"})
    with pytest.raises(CapabilityError, match="out of memory") as exc:
        llm.generate({"prompt": "hi"}, ctx(config(server)))
    assert exc.value.type == "ModelError" and exc.value.retryable


def test_unreachable_server_is_retryable():
    m = ModelConfig.from_dict({"url": "http://127.0.0.1:9", "roles": {"default": "m"}})
    with pytest.raises(CapabilityError, match="cannot reach") as exc:
        llm.generate({"prompt": "hi"}, ctx(m))
    assert exc.value.type == "ModelUnavailable" and exc.value.retryable


def test_long_input_is_refused_not_truncated(server):
    with pytest.raises(CapabilityError, match="not truncated silently") as exc:
        llm.generate({"prompt": "x" * 101}, ctx(config(server, max_input_chars=100)))
    assert exc.value.type == "InputTooLong" and server.requests == []


def test_classify_is_constrained_and_checked(server):
    server.routes["/api/chat"] = ollama_chat('{"label": "spam"}')
    out = llm.classify({"text": "WIN A PRIZE", "labels": ["spam", "ham"]}, ctx(config(server)))
    assert out == {"label": "spam", "model": "chat:1"}
    body = server.bodies("/api/chat")[0]
    assert body["format"]["properties"]["label"]["enum"] == ["spam", "ham"] and body["think"] is False
    server.routes["/api/chat"] = ollama_chat('{"label": "eggs"}')
    with pytest.raises(CapabilityError, match="not one of the labels") as exc:
        llm.classify({"text": "x", "labels": ["spam", "ham"]}, ctx(config(server)))
    assert exc.value.retryable
    with pytest.raises(CapabilityError, match="without repeats"):
        llm.classify({"text": "x", "labels": ["a", "a"]}, ctx(config(server)))


def test_embed(server):
    server.routes["/api/embed"] = lambda b: (200, {"model": b["model"], "embeddings": [[1, 0], [0, 1]],
                                                   "prompt_eval_count": 4})
    out = llm.embed({"texts": ["a", "b"]}, ctx(config(server)))
    assert out == {"vectors": [[1.0, 0.0], [0.0, 1.0]], "model": "emb:1", "dimensions": 2}
    body = server.bodies("/api/embed")[0]
    assert body["truncate"] is False and body["options"] == {"num_ctx": 2048}
    assert llm.embed({"texts": []}, ctx(config(server)))["vectors"] == []
    server.routes["/api/embed"] = lambda b: (200, {"embeddings": [[1, 0]]})
    with pytest.raises(CapabilityError, match="1 embeddings for 2 texts"):
        llm.embed({"texts": ["a", "b"]}, ctx(config(server)))


# ------------------------------------------------------------------ openai-compatible


def test_openai_compatible_provider(server):
    server.routes["/v1/chat/completions"] = lambda b: (200, {
        "model": b["model"], "choices": [{"message": {"content": '{"label": "ham"}'}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 3}})
    server.routes["/v1/embeddings"] = lambda b: (200, {"data": [{"index": 1, "embedding": [0, 2]},
                                                                {"index": 0, "embedding": [3, 0]}]})
    m = config(server, provider="openai")
    assert llm.classify({"text": "hello", "labels": ["spam", "ham"]}, ctx(m))["label"] == "ham"
    body = server.bodies("/v1/chat/completions")[0]
    assert body["response_format"]["json_schema"]["schema"]["properties"]["label"]["enum"] == ["spam", "ham"]
    assert body["chat_template_kwargs"] == {"enable_thinking": False} and body["num_ctx"] == 8192
    assert llm.embed({"texts": ["a", "b"]}, ctx(m))["vectors"] == [[3.0, 0.0], [0.0, 2.0]]


# ------------------------------------------------------------------ schemas and data.extract

TYPES = {"Line": {"fields": {"sku": "String", "qty": "Int"}}}
INVOICE = {"fields": {"vendor": "String", "total": "Float", "currency": "String", "note": {"optional": "String"},
                      "lines": {"list": {"record": "Line"}}},
           "defaults": {"currency": "USD"}, "descriptions": {"total": "amount due"}}


def test_json_schema_from_ir_types():
    s = record_schema(INVOICE, TYPES)
    assert s["required"] == ["vendor", "total", "lines"] and s["additionalProperties"] is False
    assert s["properties"]["total"] == {"type": "number", "description": "amount due"}
    assert s["properties"]["note"] == {"anyOf": [{"type": "string"}, {"type": "null"}]}
    assert s["properties"]["lines"]["items"]["properties"]["qty"] == {"type": "integer"}
    assert json_schema({"map": ["String", "Int"]}, {}) == {"type": "object", "additionalProperties": {"type": "integer"}}


def test_fit_fills_defaults_and_never_invents_required_values():
    types = {**TYPES, "Invoice": INVOICE}
    got = fit({"vendor": "A", "total": 3, "lines": [{"sku": "x", "qty": 2.0, "junk": 1}], "extra": 1},
              {"record": "Invoice"}, types)
    assert got == {"vendor": "A", "total": 3, "currency": "USD", "note": None, "lines": [{"sku": "x", "qty": 2}]}
    assert "vendor" not in fit({"total": 1}, {"record": "Invoice"}, types)


SCHEMA_ARG = {"name": "Invoice", **INVOICE, "types": TYPES}


def test_extract(server):
    server.routes["/api/chat"] = ollama_chat(json.dumps({"vendor": "ACME", "total": 1450, "lines": []}))
    out = llm.extract({"text": "ACME invoice, total 1450", "schema": SCHEMA_ARG}, ctx(config(server)))
    assert out == {"vendor": "ACME", "total": 1450, "currency": "USD", "note": None, "lines": []}
    body = server.bodies("/api/chat")[0]
    assert body["format"]["required"] == ["vendor", "total", "lines"] and body["think"] is False
    assert body["messages"][1]["content"] == "ACME invoice, total 1450"


def test_extract_rejects_replies_that_do_not_fit(server):
    server.routes["/api/chat"] = ollama_chat('{"vendor": "ACME"}')
    with pytest.raises(CapabilityError, match="missing field 'total'") as exc:
        llm.extract({"text": "t", "schema": SCHEMA_ARG}, ctx(config(server)))
    assert exc.value.type == "ModelOutputInvalid" and exc.value.retryable
    server.routes["/api/chat"] = ollama_chat("not json")
    with pytest.raises(CapabilityError, match="did not reply with JSON"):
        llm.extract({"text": "t", "schema": SCHEMA_ARG}, ctx(config(server)))
    server.routes["/api/chat"] = ollama_chat('{"vendor": "AC', done_reason="length")
    with pytest.raises(CapabilityError, match="cut off") as exc:
        llm.extract({"text": "t", "schema": SCHEMA_ARG}, ctx(config(server)))
    assert not exc.value.retryable


def test_vector_rank():
    out = vector.rank({"query": [1, 0], "vectors": [[0, 1], [1, 0], [1, 1], [2, 0]], "top_k": 3}, None)
    assert out == [{"index": 1, "score": 1.0}, {"index": 3, "score": 1.0}, {"index": 2, "score": 0.707107}]
    assert vector.rank({"query": [1, 0], "vectors": [[0, 1]], "min_score": 0.5}, None) == []
    assert vector.rank({"query": [0, 0], "vectors": [[1, 1]]}, None) == [{"index": 0, "score": 0.0}]
    with pytest.raises(CapabilityError, match="dimensions"):
        vector.rank({"query": [1, 0], "vectors": [[1, 0, 0]]}, None)


# ------------------------------------------------------------------ end to end


def compile_src(src):
    result = check_source(src, REG)
    assert result.ok, [(d.code, d.message) for d in result.diagnostics.errors]
    return lower(result, src)


def test_triage_example_with_a_model(server, tmp_path):
    """The v0.1 example, with data.extract served by a (fake) local model instead of a mock."""
    server.routes["/api/chat"] = ollama_chat(lambda b: json.dumps({"vendor": "ACME", "total": 1450.0}))
    src = (ROOT / "examples" / "triage_invoices.ael").read_text()
    doc = compile_src(src)
    assert doc["types"]["Invoice"]["defaults"] == {"currency": {"lit": "USD"}}
    invoice = tmp_path / "inv.txt"
    invoice.write_text("ACME Corp invoice. Total due: $1,450.00")
    policy = Policy.from_dict({"permissions": {"filesystem.read": ["."], "filesystem.write": ["out"]},
                               "models": {"url": server.url, "roles": {"default": "chat:1"}}},
                              base=str(tmp_path), source="test")
    b = Bindings()
    b.bind_contracts(doc["capabilities"])
    r = Runtime(doc, b, RunOptions(policy=policy, workdir=str(tmp_path))).run_sync("triage_invoices",
                                                                                   {"invoice": str(invoice)})
    assert r.ok, r.error
    assert r.outputs == {"needs_review": True} and r.nodes["data"].result["currency"] == "USD"
    assert (tmp_path / "out" / "reviewed" / "ACME-inv.txt").exists()
    body = server.bodies("/api/chat")[0]
    assert "Total due" in body["messages"][1]["content"] and body["format"]["required"] == ["vendor", "total"]


def test_retrieval_workflow(server):
    """Embed documents and a question, rank, and answer from the best match."""
    vecs = {"cats purr": [1, 0, 0], "dogs bark": [0, 1, 0], "what do cats do?": [0.9, 0.1, 0]}
    server.routes["/api/embed"] = lambda b: (200, {"embeddings": [vecs[t] for t in b["input"]]})
    server.routes["/api/chat"] = ollama_chat(lambda b: "They purr." if "cats purr" in b["messages"][-1]["content"]
                                             else "?")
    src = '''
    workflow ask {
      input { question: String }
      let docs = ["dogs bark", "cats purr"]
      step doc_vecs { use llm.embed texts: docs }
      step q { use llm.embed texts: [input.question] }
      step hits { use vector.rank query: q.vectors[0] vectors: doc_vecs.vectors top_k: 1 }
      step answer {
        use llm.generate
        prompt: "Context: ${docs[hits[0].index]}\\nQuestion: ${input.question}"
        max_tokens: 64
      }
      output { text = answer.text  best = hits[0].index }
    }'''
    doc = compile_src(src)
    b = Bindings()
    b.bind_contracts(doc["capabilities"])
    policy = Policy.from_dict({"models": config_dict(server)}, base="/", source="test")
    r = Runtime(doc, b, RunOptions(policy=policy)).run_sync("ask", {"question": "what do cats do?"})
    assert r.ok, r.error
    assert r.outputs == {"text": "They purr.", "best": 1}


def config_dict(server):
    return {"url": server.url, "roles": {"default": "chat:1", "embed": "emb:1"}}


def test_model_calls_hold_the_gpu_one_at_a_time(server):
    import time

    active, peak = [0], [0]
    lock = threading.Lock()

    def route(body):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1
        return ollama_chat("ok")(body)

    server.routes["/api/chat"] = route
    doc = compile_src('''workflow w { parallel {
        step a { use llm.generate prompt: "1" }
        step b { use llm.generate prompt: "2" }
        step c { use llm.generate prompt: "3" } } output { o = a.text } }''')
    b = Bindings()
    b.bind_contracts(doc["capabilities"])
    policy = Policy.from_dict({"models": config_dict(server)}, base="/", source="test")
    r = Runtime(doc, b, RunOptions(policy=policy, max_workers=4)).run_sync("w", {})
    assert r.ok and peak[0] == 1


def test_cli_models(server, tmp_path, monkeypatch, capsys):
    from ael.cli import main

    server.routes["/api/tags"] = lambda b: (200, {"models": [{"name": "chat:1"}]})
    monkeypatch.chdir(tmp_path)
    assert main(["models"]) == 1 and "no [models] section" in capsys.readouterr().err
    (tmp_path / "ael.toml").write_text(f'[models]\nurl = "{server.url}"\n[models.roles]\ndefault = "chat:1"\n'
                                       'embed = "emb:1"\n')
    assert main(["models", "--check"]) == 1
    out = capsys.readouterr().out
    assert "chat:1" in out and "[available]" in out and "[missing (ollama pull emb:1)]" in out
    assert all(p == "/api/tags" for p, _ in server.requests)  # checking loads no model
    assert main(["policy"]) == 0 and "model roles" in capsys.readouterr().out


def test_schema_field_descriptions_reach_the_model(server):
    src = '''schema Person { name: String "full name"  age: Int? "in years"  team: String = "core" "team name" }
    workflow w { input { t: String }
      step p { use data.extract text: input.t schema: Person }
      output { n = p.name } }'''
    doc = compile_src(src)
    assert doc["types"]["Person"]["descriptions"] == {"name": "full name", "age": "in years", "team": "team name"}
    server.routes["/api/chat"] = ollama_chat('{"name": "Ada Lovelace"}')
    b = Bindings()
    b.bind_contracts(doc["capabilities"])
    policy = Policy.from_dict({"models": config_dict(server)}, base="/", source="test")
    r = Runtime(doc, b, RunOptions(policy=policy)).run_sync("w", {"t": "Ada Lovelace, of the core team"})
    assert r.ok and r.nodes["p"].result == {"name": "Ada Lovelace", "age": None, "team": "core"}
    props = server.bodies("/api/chat")[0]["format"]["properties"]
    assert props["name"]["description"] == "full name" and props["team"]["description"] == "team name"
