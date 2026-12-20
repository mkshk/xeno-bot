from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.services.model_gateway import gateway

router = APIRouter()


class EmbeddingRequest(BaseModel):
    text: str
    model: str = "nomic-embed-text"


@router.post("/embeddings")
async def create_embedding(request: EmbeddingRequest):
    try:
        embedding = await gateway.generate_embedding(
            model_id=request.model,
            text=request.text,
        )

        return {
            "model": request.model,
            "embedding": embedding,
            "dimension": len(embedding),
        }

    except Exception as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        )
