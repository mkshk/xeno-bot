from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel

from app.services.model_gateway import gateway

router = APIRouter()


class VisionRequest(BaseModel):
    prompt: str = "Describe this image in detail."
    model: str = "gemma3:4b"


@router.post("/vision/analyze")
async def analyze_vision(
    prompt: str = "Describe this image in detail.",
    model: str = "gemma3:4b",
    file: UploadFile = File(...),
):
    try:
        image_bytes = await file.read()
        result = await gateway.analyze_image(
            model_id=model,
            image_bytes=image_bytes,
            prompt=prompt,
        )

        return {
            "model": model,
            "response": result.get("response", ""),
        }

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        )
