import mimetypes
from typing import Any, Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.chat import http_gpu_busy
from app.api.deps import CurrentUser, DbSession
from app.api.serializers import job_dict
from app.core.config import settings
from app.core.runtime import Runtime, get_runtime
from app.db.models import Document, GenerationJob
from app.services.generation import GenerationError
from app.services.gpu_scheduler import GpuBusyError

PARAM_KEYS = ("width", "height", "steps", "cfg", "seed", "sampler", "scheduler", "negative_prompt", "denoise", "length", "fps", "shift")


class GenerationRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    prompt: str = Field(min_length=1, max_length=4000)
    model_id: Optional[str] = None
    image_key: Optional[str] = None


async def _load_image(session: AsyncSession, runtime: Runtime, user_id: UUID, key: str) -> tuple[bytes, str]:
    key = key.strip()
    allowed = key.startswith(f"uploads/{user_id}/")
    if not allowed:
        doc = (
            await session.execute(select(Document).where(Document.user_id == user_id, Document.s3_key == key))
        ).scalars().first()
        allowed = doc is not None
    if not allowed:
        raise HTTPException(status_code=403, detail="Image does not belong to this user")
    try:
        data = await runtime.storage.get_bytes(key)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Image not found")
    ext = key.rsplit(".", 1)[-1].lower() if "." in key else "png"
    ctype = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}" if ext in ("png", "webp") else "image/png"
    return data, ctype


async def submit_generation(
    runtime: Runtime,
    session: AsyncSession,
    user_id: UUID,
    kind: str,
    body: GenerationRequest,
) -> dict[str, Any]:
    prompt = body.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="Prompt cannot be empty")
    if body.model_id:
        spec = runtime.registry.get(body.model_id)
        if spec is None or spec.capability != kind:
            raise HTTPException(status_code=400, detail=f"Unknown {kind} model: {body.model_id}")
    else:
        spec = runtime.registry.default(kind)
    params: dict[str, Any] = {}
    extra = body.model_extra or {}
    for key in PARAM_KEYS:
        if key in extra and extra[key] is not None:
            params[key] = extra[key]
    image_bytes: bytes | None = None
    image_ctype: str | None = None
    if body.image_key:
        image_bytes, image_ctype = await _load_image(session, runtime, user_id, body.image_key)
        params["image_key"] = body.image_key
    try:
        runtime.generation.build_workflow(
            spec, prompt, params, "validate", image_name="placeholder.png" if body.image_key else None
        )
    except (GenerationError, KeyError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    lease_id = f"{kind}-{uuid4()}"
    try:
        lease = await runtime.scheduler.acquire(lease_id, kind, f"{kind} generation ({spec.id})", owner=f"user:{user_id}")
    except GpuBusyError as exc:
        raise http_gpu_busy(exc)
    try:
        job = await runtime.generation.create_job(session, user_id, kind, spec.id, prompt, params)
    except Exception as exc:
        await runtime.scheduler.release(lease_id)
        raise HTTPException(status_code=400, detail=str(exc))
    runtime.generation.spawn(
        runtime.generation.run_job(job.id, lease=lease, image_bytes=image_bytes, image_content_type=image_ctype),
        job.id,
    )
    return job_dict(job)


images_router = APIRouter(prefix="/api/images", tags=["images"])
videos_router = APIRouter(prefix="/api/videos", tags=["videos"])
jobs_router = APIRouter(prefix="/api/jobs", tags=["jobs"])


@images_router.post("/generate", status_code=status.HTTP_202_ACCEPTED)
async def generate_image(body: GenerationRequest, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    return await submit_generation(runtime, session, user.id, "image", body)


@videos_router.post("/generate", status_code=status.HTTP_202_ACCEPTED)
async def generate_video(body: GenerationRequest, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    return await submit_generation(runtime, session, user.id, "video", body)


@jobs_router.get("")
async def list_jobs(
    user: CurrentUser,
    session: DbSession,
    kind: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """`status` is a job status, a comma-separated list, or `active` (queued + running)."""
    stmt = select(GenerationJob).where(GenerationJob.user_id == user.id)
    if kind:
        stmt = stmt.where(GenerationJob.kind == kind)
    if status:
        wanted = ["queued", "running"] if status == "active" else [s.strip() for s in status.split(",") if s.strip()]
        stmt = stmt.where(GenerationJob.status.in_(wanted))
    jobs = (
        await session.execute(stmt.order_by(GenerationJob.created_at.desc()).limit(max(1, min(200, limit))))
    ).scalars().all()
    return [job_dict(j) for j in jobs]


@jobs_router.get("/{job_id}")
async def get_job(job_id: UUID, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    job = await session.get(GenerationJob, job_id)
    if job is None or job.user_id != user.id:
        raise HTTPException(status_code=404, detail="Job not found")
    return job_dict(job)


@jobs_router.post("/{job_id}/cancel")
async def cancel_job(job_id: UUID, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    job = await runtime.generation.cancel_job(session, user.id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job_dict(job)


@jobs_router.get("/{job_id}/output")
async def job_output(job_id: UUID, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)):
    from fastapi.responses import Response

    job = await session.get(GenerationJob, job_id)
    if job is None or job.user_id != user.id:
        raise HTTPException(status_code=404, detail="Job not found")
    if not job.output_key:
        raise HTTPException(status_code=404, detail="Job has no output yet")
    try:
        data = await runtime.storage.get_bytes(job.output_key)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Output file missing from storage")
    media = mimetypes.guess_type(job.output_key)[0] or ("video/mp4" if job.kind == "video" else "image/png")
    return Response(content=data, media_type=media, headers={"Cache-Control": "private, max-age=3600"})
