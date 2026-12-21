"""Generation jobs survive page reloads and API restarts.

A scripted fake stands in for ComfyUI so every lifecycle path is exercised:
live progress persisted to the DB, restart recovery (collect / resume / fail),
shutdown that leaves jobs resumable, cancellation, and the active-jobs filter.
"""
from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.db.connection import async_session_maker
from app.db.models import GenerationJob, User
from app.services.comfyui import ComfyUIClient, progress_update, stage_for_class
from app.services.gpu_scheduler import GpuScheduler

DONE_ENTRY = {"status": {"completed": True}, "outputs": {"9": {"images": [{"filename": "x_00001_.png", "subfolder": "xeno", "type": "output"}]}}}


class FakeComfy:
    """Scripted ComfyUI: `states` is consumed one per prompt_state() call."""

    poll_interval_s = 0.01
    extract_files = staticmethod(ComfyUIClient.extract_files)

    def __init__(self, states=None, progress_events=None):
        self.states = list(states or [])
        self.progress_events = list(progress_events or [])
        self.submitted = []
        self.deleted = []
        self.interrupted = 0
        self.freed = 0

    async def submit(self, workflow):
        self.submitted.append(workflow)
        return f"prompt-{len(self.submitted)}"

    async def prompt_state(self, prompt_id):
        state = self.states.pop(0) if len(self.states) > 1 else (self.states[0] if self.states else "running")
        return (state, DONE_ENTRY) if state == "done" else (state, None)

    async def watch_progress(self, prompt_id, node_types, on_update):
        for event in self.progress_events:
            await on_update(event)
        await asyncio.Event().wait()

    async def fetch_file(self, file):
        return b"\x89PNG fake"

    async def upload_image(self, data, filename, content_type="image/png"):
        return filename

    async def free(self, unload_models=True, free_memory=True):
        self.freed += 1

    async def interrupt(self):
        self.interrupted += 1

    async def delete_queued(self, prompt_id):
        self.deleted.append(prompt_id)


@pytest.fixture
def gen(runtime, monkeypatch):
    g = runtime.generation
    scheduler = GpuScheduler(async_session_maker, ttl_s=30, heartbeat_s=1)
    monkeypatch.setattr(g, "scheduler", scheduler)

    async def no_unload():
        return None

    monkeypatch.setattr(g.ollama, "unload_all", no_unload)
    monkeypatch.setattr(g, "_stopping", False)
    return g


async def _job(gen, status="queued", prompt_id=None):
    async with async_session_maker() as session:
        user = User(email=f"{uuid4().hex}@example.com", password_hash="x")
        session.add(user)
        await session.commit()
        job = await gen.create_job(session, user.id, "image", "sd15", "a corgi", {})
        job.status, job.prompt_id = status, prompt_id
        await session.commit()
        return job


async def _reload(job_id):
    async with async_session_maker() as session:
        return await session.get(GenerationJob, job_id)


async def _clear_active_jobs():
    async with async_session_maker() as session:
        for j in (await session.execute(select(GenerationJob).where(GenerationJob.status.in_(("queued", "running"))))).scalars():
            j.status = "failed"
        await session.commit()


# ---------- progress translation ----------

def test_progress_update_translates_comfy_events():
    nodes = {"3": "KSampler", "8": "VAEDecode", "4": "CheckpointLoaderSimple", "9": "SaveImage"}
    assert progress_update({"type": "progress", "data": {"prompt_id": "p", "node": "3", "value": 6, "max": 30}}, "p", nodes) == {
        "stage": "sampling 6/30", "progress": 0.2}
    assert progress_update({"type": "executing", "data": {"prompt_id": "p", "node": "8"}}, "p", nodes)["stage"] == "decoding"
    assert progress_update({"type": "executing", "data": {"prompt_id": "p", "node": "4"}}, "p", nodes)["stage"] == "loading models"
    assert progress_update({"type": "progress", "data": {"prompt_id": "other", "value": 1, "max": 2}}, "p", nodes) is None
    assert progress_update({"type": "status", "data": {}}, "p", nodes) is None
    assert stage_for_class("CreateVideo") == "saving" and stage_for_class(None) == "running"


# ---------- live run ----------

async def test_running_job_persists_prompt_id_and_progress(gen, monkeypatch):
    fake = FakeComfy(states=["running"], progress_events=[{"stage": "sampling 6/30", "progress": 0.2}])
    monkeypatch.setattr(gen, "comfyui", fake)
    job = await _job(gen)
    lease = await gen.scheduler.acquire(f"image-{uuid4()}", "image", "image generation (sd15)")
    task = gen.spawn(gen.run_job(job.id, lease=lease), job.id)
    try:
        for _ in range(100):
            row = await _reload(job.id)
            if row.progress:
                break
            await asyncio.sleep(0.02)
        assert row.status == "running"
        assert row.prompt_id == "prompt-1", "prompt id must be stored while running, not after"
        assert row.stage == "sampling 6/30" and row.progress == pytest.approx(0.2)
        assert row.heartbeat_at is not None
        fake.states = ["done"]
        await asyncio.wait_for(task, 5)
    finally:
        if not task.done():
            task.cancel()
    row = await _reload(job.id)
    assert row.status == "succeeded" and row.stage == "done" and row.progress == 1.0
    assert row.output_key.endswith(".png")
    assert (await gen.scheduler.status())["locked"] is False


async def test_shutdown_leaves_job_resumable_instead_of_cancelled(gen, monkeypatch):
    monkeypatch.setattr(gen, "comfyui", FakeComfy(states=["running"]))
    job = await _job(gen)
    lease = await gen.scheduler.acquire(f"image-{uuid4()}", "image", "image generation (sd15)")
    gen.spawn(gen.run_job(job.id, lease=lease), job.id)
    for _ in range(100):
        if (await _reload(job.id)).prompt_id:
            break
        await asyncio.sleep(0.02)
    await gen.shutdown()
    row = await _reload(job.id)
    assert row.status == "running", "a restart must not cancel work ComfyUI is still doing"
    assert row.prompt_id == "prompt-1"


# ---------- restart recovery ----------

async def test_recover_settles_every_kind_of_orphaned_job(gen, monkeypatch):
    await _clear_active_jobs()
    await gen.scheduler.reset()
    never_submitted = await _job(gen, "queued")
    finished_meanwhile = await _job(gen, "running", "p-done")
    lost = await _job(gen, "running", "p-missing")
    still_running = await _job(gen, "running", "p-running")

    per_prompt = {"p-done": ["done"], "p-missing": ["missing"], "p-running": ["running", "running", "done"]}

    class Router(FakeComfy):
        async def prompt_state(self, prompt_id):
            seq = per_prompt[prompt_id]
            state = seq.pop(0) if len(seq) > 1 else seq[0]
            return (state, DONE_ENTRY) if state == "done" else (state, None)

    monkeypatch.setattr(gen, "comfyui", Router())
    counts = await gen.recover()
    assert counts == {"resumed": 1, "collected": 1, "failed": 2}

    assert (await _reload(never_submitted.id)).status == "failed"
    assert "before it reached ComfyUI" in (await _reload(never_submitted.id)).error
    assert (await _reload(lost.id)).status == "failed"
    collected = await _reload(finished_meanwhile.id)
    assert collected.status == "succeeded" and collected.output_key

    status = await gen.scheduler.status()
    assert status["locked"] and status["task_id"] == f"resume-{still_running.id}", "resumed job must hold the GPU"
    for _ in range(200):
        if (await _reload(still_running.id)).status != "running":
            break
        await asyncio.sleep(0.02)
    assert (await _reload(still_running.id)).status == "succeeded"
    assert (await gen.scheduler.status())["locked"] is False


async def test_scheduler_reset_clears_stale_lock(gen):
    await gen.scheduler.acquire("ghost", "video", "left by a dead process")
    assert await gen.scheduler.reset() is True
    assert (await gen.scheduler.status())["locked"] is False


# ---------- cancel + API ----------

async def test_cancel_removes_queued_prompt_and_releases_gpu(gen, monkeypatch):
    fake = FakeComfy(states=["pending"])
    monkeypatch.setattr(gen, "comfyui", fake)
    job = await _job(gen)
    lease = await gen.scheduler.acquire(f"image-{uuid4()}", "image", "image generation (sd15)")
    task = gen.spawn(gen.run_job(job.id, lease=lease), job.id)
    for _ in range(100):
        if (await _reload(job.id)).prompt_id:
            break
        await asyncio.sleep(0.02)
    async with async_session_maker() as session:
        cancelled = await gen.cancel_job(session, job.user_id, job.id)
    assert cancelled.status == "cancelled"
    await asyncio.wait({task}, timeout=5)
    assert fake.deleted == ["prompt-1"] and fake.interrupted == 0
    assert (await _reload(job.id)).status == "cancelled"
    assert (await gen.scheduler.status())["locked"] is False


async def test_jobs_api_active_filter_and_progress_fields(client, gen):
    response = await client.post(
        "/api/auth/register", json={"email": f"{uuid4().hex}@example.com", "password": "password123"}
    )
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    me = (await client.get("/api/auth/me", headers=headers)).json()
    async with async_session_maker() as session:
        from uuid import UUID

        for status in ("running", "succeeded", "failed"):
            session.add(GenerationJob(user_id=UUID(me["id"]), kind="video", model_id="wan21-t2v-1.3b", prompt=status,
                                      params={}, status=status, stage="sampling 3/30" if status == "running" else None,
                                      progress=0.1 if status == "running" else None))
        await session.commit()
    active = (await client.get("/api/jobs?kind=video&status=active", headers=headers)).json()
    assert [j["status"] for j in active] == ["running"]
    assert active[0]["stage"] == "sampling 3/30" and active[0]["progress"] == pytest.approx(0.1)
    both = (await client.get("/api/jobs?kind=video&status=succeeded,failed", headers=headers)).json()
    assert sorted(j["status"] for j in both) == ["failed", "succeeded"]
