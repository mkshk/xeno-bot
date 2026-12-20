import asyncio
from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import CurrentUser
from app.core.runtime import Runtime, get_runtime

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/gpu")
async def gpu_status(user: CurrentUser, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    return await runtime.scheduler.status()


@router.get("/status")
async def system_status(user: CurrentUser, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    ollama, comfyui, storage, ocr = await asyncio.gather(
        runtime.ollama.health(),
        runtime.comfyui.health(),
        runtime.storage.health(),
        runtime.ocr.health(),
    )
    gpu = await runtime.scheduler.status()
    return {
        "services": {"ollama": ollama, "comfyui": comfyui, "storage": storage, "ocr": ocr},
        "gpu": gpu,
    }
