from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.model_gateway import gateway

router = APIRouter()


class ImageGenerationRequest(BaseModel):
    prompt: str
    model: str = "stable-diffusion-v1-5/stable-diffusion-v1-5"
    steps: int = 20
    width: int = 512
    height: int = 512
    guidance_scale: float = 7.5


@router.post("/images/generate")
async def generate_image(request: ImageGenerationRequest):
    try:
        result = await gateway.generate_image(
            model_id=request.model,
            prompt=request.prompt,
            steps=request.steps,
            width=request.width,
            height=request.height,
            guidance_scale=request.guidance_scale,
        )

        return {
            "model": request.model,
            "filename": result["filename"],
            "path": result["path"],
            "width": result["width"],
            "height": result["height"],
            "prompt": result["prompt"],
        }

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        )
