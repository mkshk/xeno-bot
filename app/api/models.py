from fastapi import APIRouter

from app.models import ModelCapability, registry

router = APIRouter()


@router.get("/models")
async def list_models():
    models = registry.list_models()
    return {
        "models": [
            {
                "id": m.id,
                "display_name": m.display_name,
                "capability": m.capability.value,
                "backend": m.backend.value,
                "available": m.available,
                "vram_requirement_mb": m.vram_requirement_mb,
                "ram_requirement_mb": m.ram_requirement_mb,
            }
            for m in models
        ]
    }


@router.get("/models/{model_id}")
async def get_model(model_id: str):
    model = registry.get_model(model_id)
    if not model:
        return {"error": "Model not found"}, 404

    return {
        "id": model.id,
        "display_name": model.display_name,
        "capability": model.capability.value,
        "backend": model.backend.value,
        "model_type": model.model_type,
        "precision": model.precision,
        "device": model.device,
        "vram_requirement_mb": model.vram_requirement_mb,
        "ram_requirement_mb": model.ram_requirement_mb,
        "parameters": model.parameters,
        "available": model.available,
        "note": model.note,
    }
