from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.ollama import generate

router = APIRouter()


class ChatRequest(BaseModel):
    prompt: str
    model: str = "qwen3:4b"


@router.post("/chat")
async def chat(request: ChatRequest):
    try:
        result = await generate(
            prompt=request.prompt,
            model=request.model,
        )

        return {
            "model": request.model,
            "response": result["response"],
        }

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        )
