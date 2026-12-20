from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.model_gateway import gateway

router = APIRouter()


class VideoGenerationRequest(BaseModel):
    prompt: str
    model: str = "wan2.1_t2v_1.3B_fp16"
    frames: int = 17
    fps: int = 16
    width: int = 480
    height: int = 272


@router.post("/videos/generate")
async def generate_video(request: VideoGenerationRequest):
    try:
        result = await gateway.generate_video(
            model_id=request.model,
            prompt=request.prompt,
            frames=request.frames,
            fps=request.fps,
            width=request.width,
            height=request.height,
        )

        return {
            "model": request.model,
            "filename": result["filename"],
            "path": result["path"],
            "file_type": result.get("file_type", "webm"),
            "job_id": result.get("job_id"),
        }

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        )
