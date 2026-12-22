"""A job started from the generation API must keep the GPU lock for its whole run."""
from __future__ import annotations

import asyncio
from uuid import uuid4

from app.db.connection import async_session_maker
from app.db.models import User
from app.services.gpu_scheduler import GpuScheduler


async def test_handed_in_lease_is_heartbeated_for_long_jobs(runtime, monkeypatch):
    # TTL 4 s, heartbeat every 1 s (3 s of slack for a busy machine); the 6 s
    # job outlives the TTL, so only heartbeats can keep the lock.
    scheduler = GpuScheduler(async_session_maker, ttl_s=4, heartbeat_s=1)
    await scheduler.reap_expired()
    gen = runtime.generation
    monkeypatch.setattr(gen, "scheduler", scheduler)

    async with async_session_maker() as session:
        user = User(email=f"{uuid4().hex}@example.com", password_hash="x")
        session.add(user)
        await session.commit()
        job = await gen.create_job(session, user.id, "video", "wan21-t2v-1.3b", "snowy forest", {})

    async def slow_finish(job_id, image_bytes, image_content_type):
        await asyncio.sleep(6.0)
        return None

    monkeypatch.setattr(gen, "_finish_job", slow_finish)

    lease = await scheduler.acquire(f"video-{uuid4()}", "video", "video generation (test)", owner="user:test")
    run = asyncio.create_task(gen.run_job(job.id, lease=lease))
    try:
        for _ in range(3):
            await asyncio.sleep(1.7)
            status = await scheduler.status()
            assert status["locked"], "GPU lock expired while the job was still running"
            assert status["task_id"] == lease.task_id
    finally:
        await run
    assert (await scheduler.status())["locked"] is False, "lease must be released when the job ends"
