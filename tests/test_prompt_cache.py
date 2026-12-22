"""Prompt (KV) caching and token accounting.

FakeLlama mimics llama.cpp's prompt cache: a request reuses the longest exact
prefix it shares with any earlier prompt (one "token" = 4 characters of the
rendered prompt). That makes the tests check the property that matters: our
prompts are laid out so consecutive turns actually share their prefix.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import uuid4

import httpx
import pytest

from app.core.config import settings
from app.db.connection import async_session_maker
from app.db.models import Conversation, ExecutionLog, Message, User
from app.models.registry import DEFAULT_NUM_CTX, ModelSpec, num_ctx
from app.services import chat_context
from app.services.chat_context import estimate_tokens, plan_chat, prefix_for_cache, window
from app.services.llm import LLMService
from app.services.ollama_client import OllamaClient, usage_from
from app.services.warmup import ModelWarmer

CHARS_PER_FAKE_TOKEN = 4


def render(messages: list[dict]) -> str:
    return "".join(f"<|{m['role']}|>{m['content']}<|end|>" for m in messages)


class FakeLlama:
    def __init__(self):
        self.prompts: list[str] = []
        self.requests: list[dict] = []

    def _cached(self, prompt: str) -> int:
        best = 0
        for old in self.prompts:
            n = 0
            for a, b in zip(old, prompt):
                if a != b:
                    break
                n += 1
            best = max(best, n)
        return best

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        if request.url.path == "/api/embed":
            return httpx.Response(200, json={"embeddings": [[1.0] + [0.0] * 1023 for _ in body["input"]]})
        if request.url.path != "/api/chat":
            return httpx.Response(200, json={"done": True})
        prompt = render(body["messages"])
        cached = self._cached(prompt) // CHARS_PER_FAKE_TOKEN
        reply = "ok" if not body.get("stream") else "Sure."
        # Like llama.cpp, the slot's KV also holds the tokens it generated.
        self.prompts.append(prompt + render([{"role": "assistant", "content": reply}]))
        final = {
            "message": {"content": ""},
            "done": True,
            "prompt_eval_count": len(prompt) // CHARS_PER_FAKE_TOKEN,
            "prompt_eval_cached_count": cached,
            "prompt_eval_duration": 50_000_000,
            "eval_count": 3,
            "eval_duration": 60_000_000,
            "load_duration": 1_000_000,
            "total_duration": 120_000_000,
        }
        if not body.get("stream"):
            final["message"]["content"] = "ok"
            return httpx.Response(200, json=final)
        lines = [{"message": {"content": "Sure"}, "done": False}, {"message": {"content": "."}, "done": False}, final]
        return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines).encode())


@pytest.fixture
def llama(runtime, monkeypatch):
    fake = FakeLlama()
    monkeypatch.setattr(runtime.ollama, "_transport", httpx.MockTransport(fake.handler))
    return fake


@dataclass
class Row:
    role: str
    content: str


def convo(turns: int, size: int = 200) -> list[Row]:
    rows: list[Row] = []
    for i in range(turns):
        rows.append(Row("user", f"question {i} " + "q" * size))
        rows.append(Row("assistant", f"answer {i} " + "a" * size))
    return rows


# ---------- prompt layout ----------

def test_system_prompt_is_static_and_turn_context_goes_last():
    plan_a = plan_chat(convo(2), "hi", 8192, memories="- likes cats", rag_context="[1] doc text")
    plan_b = plan_chat(convo(2), "hi", 8192, memories="- likes dogs", rag_context="")
    assert plan_a.messages[0] == plan_b.messages[0], "system prompt must not vary per turn"
    assert "cats" not in plan_a.messages[0]["content"] and "$memories" not in plan_a.messages[0]["content"]
    assert plan_a.messages[:-1] == plan_b.messages[:-1], "only the final user turn may differ"
    last = plan_a.messages[-1]
    assert last["role"] == "user" and "likes cats" in last["content"] and "[1] doc text" in last["content"]
    assert plan_b.messages[-1]["content"].endswith("hi")


def test_long_messages_read_the_same_in_history_as_when_sent():
    long = "word " * (settings.max_input_chars // 5)  # as long as the API accepts
    sent = plan_chat([], long, 32768).messages[-1]["content"]
    later = plan_chat([Row("user", long), Row("assistant", "ok")], "next", 32768).messages[1]["content"]
    assert later == sent


def test_plain_question_is_sent_verbatim():
    assert plan_chat([], "What is 2+2?", 4096).messages[-1] == {"role": "user", "content": "What is 2+2?"}


def test_history_window_fits_budget_and_starts_on_a_user_turn():
    history = chat_context.history_messages(convo(60))
    budget = 3000
    kept = window(history, budget)
    assert sum(estimate_tokens(m["content"]) for m in kept) <= budget
    assert kept and kept[0]["role"] == "user"
    assert kept[-1] == history[-1], "the newest messages are always kept"


def test_window_start_only_moves_in_steps_so_the_prefix_stays_cached():
    """Across 80 growing turns the first history message changes rarely, not every turn."""
    changes = 0
    previous_first = None
    rows: list[Row] = []
    for i in range(80):
        rows += [Row("user", f"q{i} " + "x" * 300), Row("assistant", f"a{i} " + "y" * 300)]
        plan = plan_chat(rows, "next", 4096)
        first = plan.messages[1]["content"]
        if previous_first is not None and first != previous_first:
            changes += 1
        previous_first = first
        assert plan.estimated_tokens <= 4096
    assert changes <= 80 // (settings.chat_history_step // 2), f"window start moved {changes} times"


def test_cache_prefix_matches_the_next_request_exactly():
    rows = convo(10)
    prefix = prefix_for_cache(rows, 8192)
    nxt = plan_chat(rows, "follow-up", 8192, memories="- m", rag_context="ctx")
    assert nxt.messages[: len(prefix)] == prefix
    assert prefix[-1]["role"] == "assistant"
    # A trailing unanswered user message is not part of the next prompt verbatim.
    assert prefix_for_cache(rows + [Row("user", "failed turn")], 8192) == prefix


# ---------- token accounting ----------

def test_usage_from_splits_fresh_and_cached_prompt_tokens():
    u = usage_from({
        "prompt_eval_count": 2013, "prompt_eval_cached_count": 1970, "eval_count": 35,
        "prompt_eval_duration": 170_000_000, "eval_duration": 700_000_000, "load_duration": 0,
        "total_duration": 900_000_000,
    })
    assert (u["prompt_tokens"], u["input_tokens"], u["cache_read_tokens"], u["output_tokens"]) == (2013, 43, 1970, 35)
    assert u["decode_tps"] == 50.0 and u["prefill_ms"] == 170
    assert usage_from({})["prefill_tps"] is None


def test_num_ctx_defaults_and_registry_tags_agree(runtime):
    assert num_ctx(ModelSpec(id="x", name="x", capability="chat", backend="ollama")) == DEFAULT_NUM_CTX
    by_tag: dict[str, set[int]] = {}
    for spec in runtime.registry.list():
        if spec.backend == "ollama" and spec.capability != "embeddings":
            by_tag.setdefault(spec.model or spec.id, set()).add(num_ctx(spec))
    clashes = {tag: ctx for tag, ctx in by_tag.items() if len(ctx) > 1}
    assert not clashes, f"entries sharing an Ollama tag must share `context` (else reloads): {clashes}"


async def test_every_call_sends_the_models_fixed_context(runtime, llama):
    llm = LLMService(runtime.ollama, runtime.registry, session_factory=async_session_maker)
    await llm.chat("chat", [{"role": "user", "content": "x"}], model_id="qwen2.5-coder:7b", options={"num_ctx": 2048})
    _ = [e async for e in llm.stream_chat([{"role": "user", "content": "x"}], model_id="qwen3.5:9b")]
    assert llama.requests[0]["options"]["num_ctx"] == 16384, "callers cannot change num_ctx (it reloads the model)"
    assert llama.requests[1]["options"]["num_ctx"] == 8192


async def test_stream_reports_usage_with_cache_hits_and_logs_them(runtime, llama):
    llm = LLMService(runtime.ollama, runtime.registry, session_factory=async_session_maker)
    msgs = [{"role": "system", "content": "S" * 400}, {"role": "user", "content": "one"}]
    _ = [e async for e in llm.stream_chat(msgs, model_id="qwen3.5:9b")]
    events = [e async for e in llm.stream_chat(msgs[:1] + [{"role": "user", "content": "two"}], model_id="qwen3.5:9b")]
    done = events[-1]
    assert done["type"] == "done"
    usage = done["usage"]
    assert usage["cache_read_tokens"] >= 100 and usage["input_tokens"] < 10
    assert usage["context_window"] == 8192 and "ttft_ms" in usage
    async with async_session_maker() as session:
        from sqlalchemy import select

        logged = (
            await session.execute(select(ExecutionLog.cached_tokens).where(ExecutionLog.model_id == "qwen3.5:9b"))
        ).scalars().all()
    assert usage["cache_read_tokens"] in logged


# ---------- end to end through the chat API ----------

async def _auth(client) -> dict[str, str]:
    reg = await client.post(
        "/api/auth/register", json={"email": f"{uuid4().hex}@example.com", "password": "password123"}
    )
    return {"Authorization": f"Bearer {reg.json()['access_token']}"}


async def _send(client, headers, text, conversation_id=None) -> dict:
    body = {"message": text, "model_id": "qwen3.5:9b", "use_documents": False}
    if conversation_id:
        body["conversation_id"] = conversation_id
    res = await client.post("/api/chat/stream", json=body, headers=headers)
    assert res.status_code == 200, res.text
    events = [json.loads(line[5:]) for line in res.text.split("\n\n") if line.startswith("data:")]
    return next(e for e in events if e["type"] == "done")


async def test_follow_up_turns_hit_the_prompt_cache(client, llama):
    headers = await _auth(client)
    first = await _send(client, headers, "Tell me about Paris " + "please " * 40)
    conv = first["conversation_id"]
    second = await _send(client, headers, "And Rome?", conv)
    third = await _send(client, headers, "And Madrid?", conv)
    for done in (second, third):
        u = done["usage"]
        assert u["cache_read_tokens"] / u["prompt_tokens"] > 0.8, f"follow-up turn mostly re-processed: {u}"
        assert u["context_window"] == 8192
    # Persisted on the message too, so reloading the page shows it.
    res = await client.get(f"/api/conversations/{conv}", headers=headers)
    last = res.json()["messages"][-1]
    assert last["meta"]["usage"]["cache_read_tokens"] == third["usage"]["cache_read_tokens"]


async def test_usage_endpoint_totals_and_hit_rate(client, llama):
    headers = await _auth(client)
    first = await _send(client, headers, "Hello there " * 30)
    await _send(client, headers, "More", first["conversation_id"])
    data = (await client.get("/api/usage", headers=headers)).json()
    model = next(m for m in data["models"] if m["model_id"] == "qwen3.5:9b")
    assert model["requests"] == 2
    assert model["prompt_tokens"] == model["input_tokens"] + model["cache_read_tokens"]
    assert 0 < model["cache_hit_rate"] < 1 and model["context_window"] == 8192
    assert data["totals"]["output_tokens"] == 6
    assert data["cache"]["prime_ttl_s"] == settings.prompt_cache_ttl_s
    other = await _auth(client)
    assert (await client.get("/api/usage", headers=other)).json()["totals"]["requests"] == 0


# ---------- keeping the cache warm ----------

async def test_prime_replays_the_exact_prefix_so_the_next_turn_is_cached(client, runtime, llama, monkeypatch):
    headers = await _auth(client)
    first = await _send(client, headers, "Explain photosynthesis " + "in detail " * 30)
    conv = first["conversation_id"]

    llama.prompts.clear()  # model reloaded: its cache is gone
    warmer = runtime.warmer
    monkeypatch.setattr(warmer, "enabled", True)
    res = await client.post("/api/chat/prime", json={"conversation_id": conv}, headers=headers)
    assert res.status_code == 202 and res.json()["priming"] is True
    await warmer.quiesce()
    prime_req = [r for r in llama.requests if r.get("options", {}).get("num_predict") == 1][-1]
    assert prime_req["options"]["num_ctx"] == 8192

    second = await _send(client, headers, "Shorter please", conv)
    u = second["usage"]
    assert u["cache_read_tokens"] / u["prompt_tokens"] > 0.8, f"prime did not warm the cache: {u}"

    other = await _auth(client)
    assert (await client.post("/api/chat/prime", json={"conversation_id": conv}, headers=other)).status_code == 404


async def test_recent_primes_respect_the_ttl_and_one_model(runtime, llama, monkeypatch):
    from datetime import datetime, timedelta, timezone

    async with async_session_maker() as session:
        user = User(email=f"{uuid4().hex}@example.com", password_hash="x")
        session.add(user)
        await session.flush()
        now = datetime.now(timezone.utc)
        convs = {}
        for name, age_s, model in (("fresh", 10, "qwen3.5:9b"), ("other_model", 20, "qwen3:8b"), ("stale", 7200, "qwen3.5:9b")):
            conv = Conversation(user_id=user.id, title=name)
            session.add(conv)
            await session.flush()
            session.add(Message(conversation_id=conv.id, role="user", content=f"hello {name}"))
            session.add(Message(conversation_id=conv.id, role="assistant", content="hi", model_id=model))
            conv.updated_at = now - timedelta(seconds=age_s)
            convs[name] = conv.id
        await session.commit()

    warmer = ModelWarmer(runtime.ollama, runtime.registry, runtime.scheduler, enabled=True, session_factory=async_session_maker)
    primes = await warmer.recent_primes(ttl_s=3600, limit=5)
    labels = [p.label for p in primes]
    assert f"conv:{convs['fresh']}" in labels
    assert f"conv:{convs['stale']}" not in labels, "older than the TTL"
    assert f"conv:{convs['other_model']}" not in labels, "priming a second model would evict the first"
    assert all(p.tag == "qwen3.5:9b-q4_K_M" and p.num_ctx == 8192 for p in primes)
    assert await warmer.recent_primes(ttl_s=0) == []
