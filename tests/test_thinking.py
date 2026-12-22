"""Reasoning ("thinking") models: per-model think flag, streamed thinking events."""
from __future__ import annotations

import json
from pathlib import Path

import httpx

from app.models.registry import ModelRegistry, ModelSpec, think_flag
from app.services.llm import LLMService
from app.services.ollama_client import OllamaClient

ROOT = Path(__file__).resolve().parents[1]


def _spec(mode: str) -> ModelSpec:
    return ModelSpec(id="m", name="m", capability="chat", backend="ollama", thinking=mode)


def test_think_flag_rules():
    assert think_flag(_spec("none"), True) is None, "never send think to models that cannot think"
    assert think_flag(_spec("optional"), None) is False, "hybrid models answer fast by default"
    assert think_flag(_spec("optional"), True) is True
    assert think_flag(_spec("always"), False) is True


def test_registry_thinking_modes():
    registry = ModelRegistry(ROOT / "config" / "models.yaml")
    assert registry.require("deepseek-r1:8b").thinking == "always"
    assert registry.require("qwen3.5:9b").thinking == "optional"
    assert registry.require("qwen3-vl:8b").thinking == "none"
    assert registry.default("vision").model == registry.default("chat").model, (
        "the default vision model shares the chat model's tag, so images do not swap models"
    )


def _ollama_capture(seen: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        if body.get("stream"):
            lines = [
                {"message": {"thinking": "17*3 = "}, "done": False},
                {"message": {"thinking": "51."}, "done": False},
                {"message": {"content": "51"}, "done": False},
                {"message": {"content": ""}, "done": True, "prompt_eval_count": 5, "eval_count": 7},
            ]
            return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines).encode())
        return httpx.Response(200, json={"message": {"content": "ok", "thinking": "hmm"}, "done": True})

    return httpx.MockTransport(handler)


async def test_stream_chat_emits_thinking_then_tokens(runtime):
    seen: list[dict] = []
    llm = LLMService(OllamaClient(base_url="http://ollama", transport=_ollama_capture(seen)), session_factory=runtime.session_factory)
    events = [e async for e in llm.stream_chat([{"role": "user", "content": "17*3?"}], model_id="qwen3.5:9b", think=True)]
    assert seen[0]["think"] is True and seen[0]["model"] == "qwen3.5:9b-q4_K_M"
    thinking = "".join(e["content"] for e in events if e["type"] == "thinking")
    answer = "".join(e["content"] for e in events if e["type"] == "token")
    assert thinking == "17*3 = 51." and answer == "51"
    assert events[-1]["type"] == "done" and events[-1]["content"] == "51", "thinking must not leak into the answer"


async def test_non_streaming_calls_skip_thinking_on_hybrid_models(runtime):
    seen: list[dict] = []
    llm = LLMService(OllamaClient(base_url="http://ollama", transport=_ollama_capture(seen)), session_factory=runtime.session_factory)
    await llm.chat("chat", [{"role": "user", "content": "plan"}], model_id="qwen3.5:9b")
    await llm.chat("vision", [{"role": "user", "content": "x"}], model_id="qwen3-vl:8b")
    await llm.chat("chat", [{"role": "user", "content": "x"}], model_id="deepseek-r1:8b")
    assert seen[0]["think"] is False, "agent steps / JSON calls on hybrid models must not think by default"
    assert "think" not in seen[1], "non-thinking models must not receive the flag"
    assert seen[2]["think"] is True
