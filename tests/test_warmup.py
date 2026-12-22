"""GPU warm-start: models stay resident, are preloaded, and load fast under WSL2."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import yaml

from app.db.connection import async_session_maker
from app.services.gpu_scheduler import GpuScheduler
from app.services.ollama_client import OllamaClient, keep_alive_value
from app.services.warmup import ModelWarmer, WarmTask

ROOT = Path(__file__).resolve().parents[1]
OLLAMA = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["ollama"]


# ---------- Ollama container configuration ----------

def test_ollama_keeps_chat_and_embedding_models_resident():
    env = OLLAMA["environment"]
    assert int(env["OLLAMA_MAX_LOADED_MODELS"]) >= 2, (
        "every chat message embeds its query for memory search; with one slot that evicts the chat model"
    )
    assert "--1" in env["OLLAMA_KEEP_ALIVE"], "default keep-alive must be -1 (never unload idle models)"


def test_ollama_cuda_jit_cache_is_persisted():
    env = OLLAMA["environment"]
    assert env["CUDA_CACHE_PATH"].startswith("/root/.ollama/"), "JIT cache must live on the bind mount"
    assert int(env["CUDA_CACHE_MAXSIZE"]) >= 2**31


def test_ollama_image_installs_load_mode_wrapper():
    assert OLLAMA["build"]["dockerfile"] == "docker/ollama/Dockerfile"
    dockerfile = (ROOT / "docker/ollama/Dockerfile").read_text()
    assert "llama-server.real" in dockerfile and "llama-server-wrapper.sh" in dockerfile
    assert "dio" in OLLAMA["environment"]["XENO_LOAD_MODE"]


@pytest.fixture
def wrapper(tmp_path):
    if shutil.which("sh") is None:
        pytest.skip("no POSIX sh")
    target = tmp_path / "llama-server"
    shutil.copy(ROOT / "docker/ollama/llama-server-wrapper.sh", target)
    real = tmp_path / "llama-server.real"
    real.write_text('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done\n')
    target.chmod(0o755)
    real.chmod(0o755)

    def run(*args: str, mode: str | None = None) -> list[str]:
        env = dict(os.environ)
        env.pop("XENO_LOAD_MODE", None)
        if mode:
            env["XENO_LOAD_MODE"] = mode
        out = subprocess.run([str(target), *args], capture_output=True, text=True, env=env, check=True)
        return out.stdout.splitlines()

    return run


def test_wrapper_rewrites_slow_load_modes(wrapper):
    assert wrapper("--model", "m", "--load-mode", "none", "-c", "4096") == [
        "--model", "m", "--load-mode", "dio", "-c", "4096"
    ]
    assert wrapper("--model", "m", "--load-mode=mmap") == ["--model", "m", "--load-mode=dio"]
    assert wrapper("--model", "m", "--no-mmap") == ["--model", "m", "--load-mode", "dio"]
    assert wrapper("--model", "m") == ["--model", "m", "--load-mode", "dio"]


def test_wrapper_keeps_arguments_with_spaces_and_leaves_other_calls_alone(wrapper):
    assert wrapper("--model", "m", "--chat-template", "chat ml") == [
        "--model", "m", "--chat-template", "chat ml", "--load-mode", "dio"
    ]
    assert wrapper("--list-devices") == ["--list-devices"], "GPU discovery must not get a load mode"
    assert wrapper("--model", "m", "--load-mode", "none", mode="passthrough") == [
        "--model", "m", "--load-mode", "none"
    ]


# ---------- Ollama client ----------

def test_keep_alive_value_turns_numeric_strings_into_seconds():
    assert keep_alive_value("-1") == -1
    assert keep_alive_value("300") == 300
    assert keep_alive_value("10m") == "10m"
    assert keep_alive_value(0) == 0


def _recording_ollama(seen: list[tuple[str, dict]], loaded: list[str] | None = None) -> OllamaClient:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        seen.append((request.url.path, body))
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": n} for n in (loaded or [])]})
        if request.url.path == "/api/embed":
            return httpx.Response(200, json={"embeddings": [[0.1, 0.2]]})
        return httpx.Response(200, json={"done": True})

    return OllamaClient(base_url="http://ollama", transport=httpx.MockTransport(handler), max_retries=0)


async def test_preload_loads_without_generating_and_keeps_resident(monkeypatch):
    monkeypatch.setattr("app.services.ollama_client.settings.ollama_keep_alive", "-1")
    seen: list[tuple[str, dict]] = []
    client = _recording_ollama(seen)
    await client.preload("qwen3.5:9b-q4_K_M")
    await client.preload("qwen3-embedding:0.6b", embedding=True)
    await client.embed("qwen3-embedding:0.6b", ["hello"])
    assert seen[0] == ("/api/generate", {"model": "qwen3.5:9b-q4_K_M", "keep_alive": -1})
    assert seen[1][0] == "/api/embed" and seen[1][1]["keep_alive"] == -1
    assert seen[2][1]["keep_alive"] == -1, "embedding calls must not fall back to Ollama's 5 min default"


async def test_unload_all_returns_the_models_it_unloaded():
    seen: list[tuple[str, dict]] = []
    client = _recording_ollama(seen, loaded=["qwen3.5:9b-q4_K_M", "qwen3-embedding:0.6b"])
    names = await client.unload_all()
    assert names == ["qwen3.5:9b-q4_K_M", "qwen3-embedding:0.6b"]
    unloads = [b for path, b in seen if path == "/api/generate"]
    assert [b["model"] for b in unloads] == names and all(b["keep_alive"] == 0 for b in unloads)


# ---------- ModelWarmer ----------

class RecordingOllama:
    def __init__(self, delay: float = 0.0):
        self.loaded: list[tuple[str, bool]] = []
        self.ctx: dict[str, int | None] = {}
        self.primes: list[tuple[str, list, dict]] = []
        self.delay = delay

    async def preload(self, model, embedding=False, num_ctx=None, timeout=None):
        await asyncio.sleep(self.delay)
        self.loaded.append((model, embedding))
        self.ctx[model] = num_ctx

    async def chat(self, model, messages, options=None, think=None, **kwargs):
        await asyncio.sleep(self.delay)
        self.primes.append((model, messages, options or {}))


@pytest.fixture
def warmer(runtime):
    scheduler = GpuScheduler(async_session_maker, ttl_s=30, heartbeat_s=1)
    return ModelWarmer(RecordingOllama(), runtime.registry, scheduler, enabled=True)


async def _drain(warmer: ModelWarmer) -> None:
    for _ in range(200):
        if not warmer.busy:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("warm-up did not finish")


async def test_default_warmup_loads_chat_model_then_embedding_model(warmer):
    assert warmer.warm(reason="startup")
    await _drain(warmer)
    # Big model first: Ollama would evict the embedding model to fit a pessimistic estimate.
    assert warmer.ollama.loaded == [("qwen3.5:9b-q4_K_M", False), ("qwen3-embedding:0.6b", True)]
    assert warmer.ollama.ctx["qwen3.5:9b-q4_K_M"] == 8192, "preload must use the context real requests send"


async def test_selected_model_is_warmed_with_the_embedding_model(warmer):
    assert warmer.targets_for("deepseek-r1:8b") == [
        WarmTask("deepseek-r1:8b-0528-qwen3-q4_K_M", num_ctx=8192),
        WarmTask("qwen3-embedding:0.6b", embedding=True),
    ]
    assert warmer.targets_for("sd15") == [], "ComfyUI models are not preloaded through Ollama"
    assert warmer.targets_for("no-such-model") == []


async def test_warmup_never_runs_while_a_gpu_task_holds_the_lock(warmer):
    lease = await warmer.scheduler.acquire(f"video-{uuid4()}", "video", "video generation")
    try:
        warmer.warm(reason="startup")
        await _drain(warmer)
        assert warmer.ollama.loaded == [], "a preload would fight ComfyUI for VRAM"
    finally:
        await warmer.scheduler.release(lease.task_id)


async def test_concurrent_warm_requests_coalesce_and_quiesce_waits(warmer):
    warmer.ollama.delay = 0.05
    warmer.warm([WarmTask("a")])
    warmer.warm([WarmTask("b")])
    warmer.warm([WarmTask("b")])
    await _drain(warmer)
    assert warmer.ollama.loaded == [("a", False), ("b", False)]

    warmer.warm([WarmTask("c")])
    warmer.warm([WarmTask("d")])
    await warmer.quiesce()
    assert not warmer.busy
    assert ("d", False) not in warmer.ollama.loaded, "quiesce drops queued warm-ups before a GPU job"


async def test_disabled_warmer_does_nothing(runtime):
    w = ModelWarmer(RecordingOllama(), runtime.registry, runtime.scheduler, enabled=False)
    assert w.warm(reason="startup") is False


def test_registry_tags_map_back_to_embedding_flags(warmer):
    assert warmer.targets_from_tags(["qwen3.5:9b-q4_K_M", "qwen3-embedding:0.6b"]) == [
        WarmTask("qwen3.5:9b-q4_K_M", num_ctx=8192), WarmTask("qwen3-embedding:0.6b", embedding=True)
    ]


# ---------- generation jobs hand the GPU back warm ----------

async def test_generation_waits_for_warmup_then_restores_evicted_models(runtime, monkeypatch):
    gen = runtime.generation
    scheduler = GpuScheduler(async_session_maker, ttl_s=30, heartbeat_s=1)
    events: list[str] = []
    warmer = ModelWarmer(RecordingOllama(), runtime.registry, scheduler, enabled=True)

    async def quiesce(timeout_s=120.0):
        events.append("quiesce")

    async def warm_with_primes(targets, reason=""):
        events.append(f"warm:{[t.tag for t in targets]}:{reason}")
        return True

    async def unload_all():
        events.append("unload")
        return ["qwen3.5:9b-q4_K_M", "qwen3-embedding:0.6b"]

    async def submit(workflow):
        events.append("submit")
        return "p1"

    async def await_prompt(*args, **kwargs):
        return {}

    async def store_output(job, entry):
        return None

    async def free(**kwargs):
        events.append("free")

    monkeypatch.setattr(warmer, "quiesce", quiesce)
    monkeypatch.setattr(warmer, "warm_with_primes", warm_with_primes)
    monkeypatch.setattr(gen, "warmer", warmer)
    monkeypatch.setattr(gen, "scheduler", scheduler)
    monkeypatch.setattr(gen, "_stopping", False)
    monkeypatch.setattr(gen.ollama, "unload_all", unload_all)
    monkeypatch.setattr(gen.comfyui, "submit", submit)
    monkeypatch.setattr(gen.comfyui, "free", free)
    monkeypatch.setattr(gen, "_await_prompt", await_prompt)
    monkeypatch.setattr(gen, "_store_output", store_output)

    from app.db.models import User

    async with async_session_maker() as session:
        user = User(email=f"{uuid4().hex}@example.com", password_hash="x")
        session.add(user)
        await session.commit()
        job = await gen.create_job(session, user.id, "image", "sd15", "a corgi", {})
        await session.commit()

    lease = await scheduler.acquire(f"gen-{job.id}", "image", "image generation")
    await gen._execute(job)
    assert events[:3] == ["quiesce", "unload", "submit"], "warm-up must settle before the GPU is freed"
    assert "free" in events
    assert not any(e.startswith("warm") for e in events), "no re-warm while the job still holds the GPU"

    await scheduler.release(lease.task_id)
    for _ in range(40):
        if any(e.startswith("warm") for e in events):
            break
        await asyncio.sleep(0.1)
    assert events[-1] == "warm:['qwen3.5:9b-q4_K_M', 'qwen3-embedding:0.6b']:after generation"


# ---------- API ----------

async def test_warm_endpoint(client, runtime, monkeypatch):
    calls: list[list[tuple[str, bool]]] = []
    monkeypatch.setattr(runtime.warmer, "warm", lambda targets=None, reason="": calls.append(targets) or True)
    reg = await client.post(
        "/api/auth/register", json={"email": f"{uuid4().hex}@example.com", "password": "password123"}
    )
    headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    ok = await client.post("/api/models/warm", json={"model_id": "qwen3:8b"}, headers=headers)
    assert ok.status_code == 202 and ok.json()["warming"] is True
    assert calls[-1][0] == WarmTask("qwen3:8b-q4_K_M", num_ctx=8192)

    missing = await client.post("/api/models/warm", json={"model_id": "nope"}, headers=headers)
    assert missing.status_code == 404
    assert (await client.post("/api/models/warm", json={"model_id": "qwen3:8b"})).status_code == 401
