import asyncio
import logging
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from uuid import UUID

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.models import GenerationJob
from app.models.registry import ModelRegistry, ModelSpec, get_registry
from app.services.comfyui import ComfyUIClient, ComfyUIError, ComfyUITimeout
from app.services.gpu_scheduler import GpuLease, GpuScheduler
from app.services.ollama_client import OllamaClient
from app.services.storage import ObjectStorage
from app.services.warmup import ModelWarmer
from app.services.workflows import WorkflowError, WorkflowRenderer

logger = logging.getLogger(__name__)

DEFAULT_NEGATIVE = "blurry, low quality, distorted, watermark, text, artifacts, deformed"


class GenerationError(ValueError):
    pass


def _clamp_int(value: Any, lo: int, hi: int, name: str) -> int:
    try:
        ivalue = int(value)
    except (TypeError, ValueError) as exc:
        raise GenerationError(f"{name} must be an integer") from exc
    return max(lo, min(hi, ivalue))


def _clamp_float(value: Any, lo: float, hi: float, name: str) -> float:
    try:
        fvalue = float(value)
    except (TypeError, ValueError) as exc:
        raise GenerationError(f"{name} must be a number") from exc
    return max(lo, min(hi, fvalue))


def _multiple(value: int, step: int) -> int:
    return max(step, (value // step) * step)


def normalize_image_params(spec: ModelSpec, params: dict[str, Any]) -> dict[str, Any]:
    merged = {**spec.defaults, **(params or {})}
    width = _multiple(_clamp_int(merged.get("width", 512), 256, 1024, "width"), 8)
    height = _multiple(_clamp_int(merged.get("height", 512), 256, 1024, "height"), 8)
    return {
        "width": width,
        "height": height,
        "steps": _clamp_int(merged.get("steps", 25), 1, 60, "steps"),
        "cfg": _clamp_float(merged.get("cfg", 7.0), 0.0, 20.0, "cfg"),
        "seed": random.randint(0, 2**31 - 1) if merged.get("seed") in (None, -1, "") else _clamp_int(merged.get("seed"), 0, 2**31 - 1, "seed"),
        "sampler": str(merged.get("sampler", "euler")),
        "scheduler": str(merged.get("scheduler", "normal")),
        "denoise": _clamp_float(merged.get("denoise", 0.65), 0.0, 1.0, "denoise"),
        "negative_prompt": str(merged.get("negative_prompt", DEFAULT_NEGATIVE)),
    }


def normalize_video_params(spec: ModelSpec, params: dict[str, Any]) -> dict[str, Any]:
    merged = {**spec.defaults, **(params or {})}
    width = _multiple(_clamp_int(merged.get("width", 704), 256, 1280, "width"), 16)
    height = _multiple(_clamp_int(merged.get("height", 480), 256, 1280, "height"), 16)
    fps = _clamp_int(merged.get("fps", 16), 8, 30, "fps")
    steps = _clamp_int(merged.get("steps", 30), 1, 60, "steps")
    cfg = _clamp_float(merged.get("cfg", 5.0), 0.0, 20.0, "cfg")
    length = _clamp_int(merged.get("length", 49), 9, 161, "length")
    # Wan models need frames = 4n + 1, LTX needs 8n + 1.
    if spec.id.startswith("ltx"):
        length = max(9, ((length - 1) // 8) * 8 + 1)
    else:
        length = max(9, ((length - 1) // 4) * 4 + 1)
    max_frames_for_8gb = 121 if spec.id.startswith("wan") else 161
    length = min(length, ((max_frames_for_8gb - 1) // 4) * 4 + 1 if not spec.id.startswith("ltx") else ((max_frames_for_8gb - 1) // 8) * 8 + 1)
    return {
        "width": width,
        "height": height,
        "length": length,
        "fps": fps,
        "steps": steps,
        "cfg": cfg,
        "shift": _clamp_float(merged.get("shift", 8.0), 0.0, 20.0, "shift"),
        "seed": random.randint(0, 2**31 - 1) if merged.get("seed") in (None, -1, "") else _clamp_int(merged.get("seed"), 0, 2**31 - 1, "seed"),
        "sampler": str(merged.get("sampler", "euler")),
        "scheduler": str(merged.get("scheduler", "simple")),
        "negative_prompt": str(merged.get("negative_prompt", DEFAULT_NEGATIVE)),
        "duration_s": round(length / fps, 2),
    }


def model_is_installed(spec: ModelSpec, manifest_targets: set[str] | None = None) -> Optional[bool]:
    if manifest_targets is None:
        return None
    return all(value in manifest_targets for value in spec.files.values())


class GenerationService:
    def __init__(
        self,
        comfyui: ComfyUIClient,
        ollama: OllamaClient,
        storage: ObjectStorage,
        scheduler: GpuScheduler,
        session_factory: async_sessionmaker[AsyncSession],
        registry: ModelRegistry | None = None,
        workflows: WorkflowRenderer | None = None,
        warmer: ModelWarmer | None = None,
    ):
        self.comfyui = comfyui
        self.warmer = warmer
        self.ollama = ollama
        self.storage = storage
        self.scheduler = scheduler
        self.session_factory = session_factory
        self.registry = registry or get_registry()
        self.workflows = workflows or WorkflowRenderer()
        self._running: dict[str, asyncio.Task] = {}
        self._rewarm_tasks: set[asyncio.Task] = set()
        self._stopping = False

    def build_workflow(
        self,
        spec: ModelSpec,
        prompt: str,
        params: dict[str, Any],
        job_id: str,
        image_name: str | None = None,
    ) -> dict[str, Any]:
        prompt = prompt.strip()
        if not prompt:
            raise GenerationError("Prompt cannot be empty")
        if len(prompt) > 4000:
            raise GenerationError("Prompt is too long (max 4000 chars)")
        files = spec.files
        job_tag = job_id.replace("-", "")[:16]

        if spec.capability == "image":
            if image_name:
                if not spec.supports_i2i or not spec.img2img_workflow:
                    raise GenerationError(f"Model {spec.id} does not support image-to-image")
                workflow_name = spec.img2img_workflow
            else:
                if not spec.supports_t2i or not spec.workflow:
                    raise GenerationError(f"Model {spec.id} does not support text-to-image")
                workflow_name = spec.workflow
            p = normalize_image_params(spec, params)
            values: dict[str, Any] = {
                "prompt": prompt,
                "negative": p["negative_prompt"],
                "seed": p["seed"],
                "steps": p["steps"],
                "cfg": p["cfg"],
                "width": p["width"],
                "height": p["height"],
                "sampler": p["sampler"],
                "scheduler": p["scheduler"],
                "denoise": p["denoise"],
                "job_id": job_tag,
                "image": image_name,
                **files,
            }
        elif spec.capability == "video":
            if image_name:
                if not spec.supports_i2v or not spec.img2img_workflow:
                    raise GenerationError(f"Model {spec.id} does not support image-to-video")
                workflow_name = spec.img2img_workflow
            else:
                if not spec.supports_t2v or not spec.workflow:
                    raise GenerationError(f"Model {spec.id} does not support text-to-video")
                workflow_name = spec.workflow
            p = normalize_video_params(spec, params)
            values = {
                "prompt": prompt,
                "negative": p["negative_prompt"],
                "seed": p["seed"],
                "steps": p["steps"],
                "cfg": p["cfg"],
                "width": p["width"],
                "height": p["height"],
                "length": p["length"],
                "fps": p["fps"],
                "shift": p["shift"],
                "sampler": p["sampler"],
                "scheduler": p["scheduler"],
                "job_id": job_tag,
                "image": image_name,
                **files,
            }
        else:
            raise GenerationError(f"Model {spec.id} is not an image or video model")

        try:
            return self.workflows.render(workflow_name, values)
        except WorkflowError as exc:
            raise GenerationError(str(exc)) from exc

    def _image_filename(self, job_id: str, content_type: str | None) -> str:
        ext = ".png"
        if content_type == "image/jpeg":
            ext = ".jpg"
        elif content_type == "image/webp":
            ext = ".webp"
        return f"xeno_in_{job_id.replace('-', '')[:16]}{ext}"

    async def _execute(
        self,
        job: GenerationJob,
        image_bytes: bytes | None = None,
        image_content_type: str | None = None,
        lease_task_id: str | None = None,
    ) -> GenerationJob:
        spec = self.registry.require(job.model_id)
        if spec.capability != job.kind:
            raise GenerationError(f"Model {job.model_id} is not a {job.kind} model")
        started = time.monotonic()
        image_name: str | None = None
        if image_bytes is not None:
            await self._update(job.id, stage="uploading source image")
            upload_name = self._image_filename(str(job.id), image_content_type)
            image_name = await self.comfyui.upload_image(image_bytes, upload_name, image_content_type or "image/png")
        workflow = self.build_workflow(spec, job.prompt, job.params or {}, str(job.id), image_name=image_name)
        # Free the GPU from Ollama's LLM before diffusion runs (after any
        # in-flight preload, which would otherwise reload it mid-job).
        await self._update(job.id, stage="freeing GPU")
        if self.warmer is not None:
            await self.warmer.quiesce()
        restore = await self.ollama.unload_all()
        try:
            prompt_id = await self.comfyui.submit(workflow)
            # Persist immediately: a restarted API finds the ComfyUI prompt by this id.
            job.prompt_id = prompt_id
            await self._update(job.id, prompt_id=prompt_id, stage="queued in ComfyUI")
            entry = await self._await_prompt(job.id, job.kind, prompt_id, _node_types(workflow))
            await self._store_output(job, entry)
        finally:
            if not self._stopping:
                await self.comfyui.free(unload_models=True, free_memory=True)
                self._rewarm(restore)
        job.duration_ms = int((time.monotonic() - started) * 1000)
        job.gpu_seconds = round(time.monotonic() - started, 2)
        job.finished_at = datetime.now(timezone.utc)
        return job

    def _rewarm(self, tags: list[str]) -> None:
        """Bring back the chat models the job evicted, and re-prime recent conversations'
        prompt caches, so the next message is neither a cold load nor a full re-read.

        Runs once the GPU lock is released (the warmer skips while it is held).
        """
        if self.warmer is None:
            return
        warmer = self.warmer
        targets = warmer.targets_from_tags(tags or []) or warmer.default_targets()

        async def _after_release() -> None:
            for _ in range(60):
                await asyncio.sleep(1.0)
                try:
                    locked = (await self.scheduler.status()).get("locked")
                except Exception:  # noqa: BLE001 - try again next second
                    continue
                if not locked:
                    await warmer.warm_with_primes(targets, reason="after generation")
                    return

        task = asyncio.create_task(_after_release())
        self._rewarm_tasks.add(task)
        task.add_done_callback(self._rewarm_tasks.discard)

    async def _update(self, job_id: UUID, **values: Any) -> None:
        """Write progress fields in their own short transaction."""
        values.setdefault("heartbeat_at", datetime.now(timezone.utc))
        async with self.session_factory() as session:
            job = await session.get(GenerationJob, job_id)
            if job is None:
                return
            for key, value in values.items():
                setattr(job, key, value)
            await session.commit()

    async def _await_prompt(self, job_id: UUID, kind: str, prompt_id: str, node_types: dict[str, str]) -> dict[str, Any]:
        """Wait for a ComfyUI prompt while persisting its stage/progress."""
        timeout = settings.comfyui_video_timeout_s if kind == "video" else settings.comfyui_timeout_s
        deadline = time.monotonic() + timeout
        last_write = 0.0
        last_stage: str | None = None

        async def on_update(update: dict[str, Any]) -> None:
            nonlocal last_write, last_stage
            now = time.monotonic()
            if update["stage"] != last_stage or now - last_write >= 2.0:
                last_stage, last_write = update["stage"], now
                await self._update(job_id, stage=update["stage"], progress=update["progress"])

        watcher = asyncio.create_task(self.comfyui.watch_progress(prompt_id, node_types, on_update))
        missing = unreachable = 0
        try:
            while time.monotonic() < deadline:
                try:
                    state, entry = await self.comfyui.prompt_state(prompt_id)
                    unreachable = 0
                except (ComfyUIError, httpx.HTTPError) as exc:
                    unreachable += 1
                    if unreachable * self.comfyui.poll_interval_s > 300:
                        raise ComfyUIError(f"ComfyUI unreachable for 5 minutes: {exc}") from exc
                    state, entry = "unknown", None
                if state == "done":
                    return entry or {}
                if state == "error":
                    raise ComfyUIError(f"ComfyUI execution failed: {(entry or {}).get('message', 'unknown error')}")
                missing = missing + 1 if state == "missing" else 0
                if missing >= 5:
                    raise ComfyUIError("ComfyUI no longer has this job (it was restarted or the job was removed)")
                if state == "pending" and last_stage != "waiting in ComfyUI queue":
                    await on_update({"stage": "waiting in ComfyUI queue", "progress": None})
                elif time.monotonic() - last_write >= 15.0:
                    last_write = time.monotonic()
                    await self._update(job_id)  # heartbeat only
                await asyncio.sleep(self.comfyui.poll_interval_s)
            raise ComfyUITimeout(f"ComfyUI generation {prompt_id} timed out after {int(timeout)}s")
        finally:
            watcher.cancel()
            try:
                await watcher
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _store_output(self, job: GenerationJob, entry: dict[str, Any]) -> None:
        files = self.comfyui.extract_files(entry)
        if not files:
            raise ComfyUIError("ComfyUI finished but produced no output files")
        await self._update(job.id, stage="saving output", progress=1.0)
        output = files[0]
        data = await self.comfyui.fetch_file(output)
        ext = Path(output.filename).suffix or (".mp4" if job.kind == "video" else ".png")
        key = f"outputs/{job.user_id}/{job.id}{ext}"
        content_type = "video/mp4" if job.kind == "video" else "image/png"
        await self.storage.put_bytes(key, data, content_type)
        job.output_key = key
        job.status = "succeeded"
        job.error = None
        job.stage = "done"
        job.progress = 1.0

    async def create_job(
        self,
        session: AsyncSession,
        user_id: UUID,
        kind: str,
        model_id: str,
        prompt: str,
        params: dict[str, Any],
    ) -> GenerationJob:
        if kind not in ("image", "video"):
            raise GenerationError("kind must be image or video")
        spec = self.registry.require(model_id)
        if spec.capability != kind:
            raise GenerationError(f"Model {model_id} is not a {kind} model")
        prompt = prompt.strip()
        if not prompt:
            raise GenerationError("Prompt cannot be empty")
        if len(prompt) > 4000:
            raise GenerationError("Prompt is too long (max 4000 chars)")
        # Validate parameters/workflow before touching the GPU.
        image_name = "placeholder.png" if params.get("image_key") or params.get("has_image") else None
        self.build_workflow(spec, prompt, params, "validate", image_name=image_name)
        job = GenerationJob(user_id=user_id, kind=kind, model_id=model_id, prompt=prompt, params=params, status="queued")
        session.add(job)
        await session.commit()
        await session.refresh(job)
        return job

    async def run_job(
        self,
        job_id: UUID,
        lease: GpuLease | None = None,
        image_bytes: bytes | None = None,
        image_content_type: str | None = None,
        acquire_lock: bool = True,
    ) -> Optional[GenerationJob]:
        """Execute a queued job. Caller may pass an already-acquired lease."""
        async with self.session_factory() as session:
            job = await session.get(GenerationJob, job_id)
            if job is None:
                return None
            job.status = "running"
            job.stage = "starting"
            job.progress = None
            job.started_at = datetime.now(timezone.utc)
            job.heartbeat_at = job.started_at
            await session.commit()
        task_id = lease.task_id if lease else str(job_id)
        try:
            if lease is not None:
                # A lease handed in by the API route must be heartbeated for the
                # whole run; otherwise it expires after gpu_lock_ttl_s and another
                # task can grab the GPU mid-video. hold() also releases it.
                async with self.scheduler.hold(lease):
                    return await self._finish_job(job_id, image_bytes, image_content_type)
            if acquire_lock:
                async with self.scheduler.lease(task_id, job.kind, f"{job.kind} generation ({job.model_id})", owner="jobs"):
                    return await self._finish_job(job_id, image_bytes, image_content_type)
            return await self._finish_job(job_id, image_bytes, image_content_type)
        except asyncio.CancelledError:
            if self._stopping:
                # API shutting down: leave the job "running" so recover() on the
                # next start re-attaches to the ComfyUI prompt instead of losing it.
                await self._update(job_id, stage="API restarting; will resume")
            else:
                await self._mark_cancelled(job_id)
            raise
        except Exception as exc:  # noqa: BLE001 - failure is stored on the job
            logger.exception("Generation job %s failed", job_id)
            async with self.session_factory() as session:
                job = await session.get(GenerationJob, job_id)
                if job is not None:
                    if job.status == "cancelled":
                        job.finished_at = datetime.now(timezone.utc)
                    else:
                        job.status = "failed"
                        job.stage = "failed"
                        job.error = str(exc)[:2000]
                        job.finished_at = datetime.now(timezone.utc)
                    await session.commit()
            return await self._get(job_id)
        finally:
            # Safety net if hold() was never entered (e.g. cancelled before it).
            if lease is not None and not lease.released:
                await self.scheduler.release(lease.task_id)

    async def _finish_job(self, job_id: UUID, image_bytes: bytes | None, image_content_type: str | None) -> Optional[GenerationJob]:
        async with self.session_factory() as session:
            job = await session.get(GenerationJob, job_id)
            if job is None:
                return None
            if job.status == "cancelled":
                return job
            try:
                job = await self._execute(job, image_bytes, image_content_type)
            except asyncio.CancelledError:
                if not self._stopping:
                    job.status = "cancelled"
                    job.stage = "cancelled"
                    job.finished_at = datetime.now(timezone.utc)
                    await session.commit()
                raise
            await session.commit()
            await session.refresh(job)
            return job

    async def _mark_cancelled(self, job_id: UUID) -> None:
        async with self.session_factory() as session:
            job = await session.get(GenerationJob, job_id)
            if job is not None and job.status in ("queued", "running"):
                job.status = "cancelled"
                job.stage = "cancelled"
                job.finished_at = datetime.now(timezone.utc)
                await session.commit()

    async def _get(self, job_id: UUID) -> Optional[GenerationJob]:
        async with self.session_factory() as session:
            return await session.get(GenerationJob, job_id)

    def spawn(self, coro: Any, job_id: UUID) -> asyncio.Task:
        task = asyncio.create_task(coro, name=f"generation-{job_id}")
        key = str(job_id)
        self._running[key] = task

        def _done(_t: asyncio.Task) -> None:
            self._running.pop(key, None)

        task.add_done_callback(_done)
        return task

    async def cancel_job(self, session: AsyncSession, user_id: UUID, job_id: UUID) -> Optional[GenerationJob]:
        job = await session.get(GenerationJob, job_id)
        if job is None or job.user_id != user_id:
            return None
        if job.status in ("succeeded", "failed", "cancelled"):
            return job
        job.status = "cancelled"
        job.stage = "cancelled"
        job.finished_at = datetime.now(timezone.utc)
        await session.commit()
        await session.refresh(job)
        if job.prompt_id:
            try:
                state, _ = await self.comfyui.prompt_state(job.prompt_id)
            except (ComfyUIError, httpx.HTTPError):
                state = "running"
            if state == "pending":
                await self.comfyui.delete_queued(job.prompt_id)
            elif state == "running":
                await self.comfyui.interrupt()
        task = self._running.get(str(job_id))
        if task is not None and not task.done():
            task.cancel()  # releases the GPU lease via hold()
        return job

    async def shutdown(self) -> None:
        self._stopping = True
        tasks = list(self._running.values()) + list(self._rewarm_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._running.clear()

    # ---------- restart recovery ----------

    async def _mark_failed(self, job_id: UUID, message: str) -> None:
        async with self.session_factory() as session:
            job = await session.get(GenerationJob, job_id)
            if job is not None and job.status in ("queued", "running"):
                job.status = "failed"
                job.stage = "failed"
                job.error = message
                job.finished_at = datetime.now(timezone.utc)
                await session.commit()

    def _node_types_for(self, job: GenerationJob) -> dict[str, str]:
        try:
            spec = self.registry.require(job.model_id)
            params = job.params or {}
            image = "placeholder.png" if params.get("image_key") else None
            return _node_types(self.build_workflow(spec, job.prompt, params, str(job.id), image_name=image))
        except Exception:  # noqa: BLE001 - only used for nicer stage names
            return {}

    async def recover(self) -> dict[str, int]:
        """Reconcile jobs left queued/running by a previous API process.

        Call once at startup, after the GPU lock has been reset. Jobs whose
        ComfyUI prompt is still queued/running are re-attached (holding the GPU
        lock again), finished ones are collected, and jobs that cannot be
        resumed are marked failed with the reason.
        """
        counts = {"resumed": 0, "collected": 0, "failed": 0}
        async with self.session_factory() as session:
            jobs = (
                await session.execute(
                    select(GenerationJob)
                    .where(GenerationJob.status.in_(("queued", "running")))
                    .order_by(GenerationJob.created_at)
                )
            ).scalars().all()
        for job in jobs:
            if not job.prompt_id:
                await self._mark_failed(job.id, "Interrupted by a server restart before it reached ComfyUI. Please try again.")
                counts["failed"] += 1
                continue
            try:
                state, entry = await self.comfyui.prompt_state(job.prompt_id)
            except (ComfyUIError, httpx.HTTPError):
                state, entry = "unknown", None  # ComfyUI still booting: let the resume loop decide
            if state == "done":
                try:
                    await self._finish_recovered(job, entry or {})
                    counts["collected"] += 1
                except Exception as exc:  # noqa: BLE001
                    await self._mark_failed(job.id, f"Could not collect output after restart: {exc}")
                    counts["failed"] += 1
            elif state == "error":
                await self._mark_failed(job.id, f"ComfyUI execution failed: {(entry or {}).get('message', 'unknown error')}")
                counts["failed"] += 1
            elif state == "missing":
                await self._mark_failed(job.id, "ComfyUI restarted before the job finished. Please try again.")
                counts["failed"] += 1
            else:
                lease = await self.scheduler.wait_acquire(
                    f"resume-{job.id}", job.kind, f"{job.kind} generation ({job.model_id})", owner=f"user:{job.user_id}"
                )
                await self._update(job.id, stage="resumed after restart")
                self.spawn(self._resume(job, lease), job.id)
                counts["resumed"] += 1
        if jobs:
            logger.info("Recovered generation jobs: %s", counts)
        return counts

    async def _finish_recovered(self, job: GenerationJob, entry: dict[str, Any]) -> None:
        async with self.session_factory() as session:
            fresh = await session.get(GenerationJob, job.id)
            if fresh is None:
                return
            await self._store_output(fresh, entry)
            fresh.finished_at = datetime.now(timezone.utc)
            if fresh.started_at is not None:
                started = fresh.started_at if fresh.started_at.tzinfo else fresh.started_at.replace(tzinfo=timezone.utc)
                fresh.duration_ms = int((fresh.finished_at - started).total_seconds() * 1000)
            await session.commit()

    async def _resume(self, job: GenerationJob, lease: GpuLease) -> None:
        try:
            async with self.scheduler.hold(lease):
                entry = await self._await_prompt(job.id, job.kind, job.prompt_id or "", self._node_types_for(job))
                await self._finish_recovered(job, entry)
                await self.comfyui.free(unload_models=True, free_memory=True)
            self._rewarm([])
        except asyncio.CancelledError:
            if not self._stopping:
                await self._mark_cancelled(job.id)
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Resumed job %s failed", job.id)
            await self._mark_failed(job.id, str(exc)[:2000])


def _node_types(workflow: dict[str, Any]) -> dict[str, str]:
    return {str(nid): str(node.get("class_type", "")) for nid, node in workflow.items() if isinstance(node, dict)}
