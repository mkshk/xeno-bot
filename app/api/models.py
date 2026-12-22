from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.api.deps import CurrentUser
from app.core.runtime import Runtime, get_runtime

router = APIRouter(prefix="/api/models", tags=["models"])


@router.get("")
async def list_models(user: CurrentUser, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    ollama_ok = await runtime.ollama.health()
    installed: set[str] = set()
    if ollama_ok:
        installed = runtime.ollama.installed_names(await runtime.ollama.list_models())
    grouped: dict[str, list[dict[str, Any]]] = {}
    defaults: dict[str, str] = {}
    for spec in runtime.registry.list():
        entry = spec.model_dump()
        if spec.backend == "ollama":
            entry["installed"] = ((spec.model or spec.id) in installed) if ollama_ok else None
        else:
            entry["installed"] = None
        grouped.setdefault(spec.capability, []).append(entry)
        if spec.default:
            defaults[spec.capability] = spec.id
    return {"models": grouped, "defaults": defaults, "ollama_online": ollama_ok}


class WarmRequest(BaseModel):
    model_id: str


@router.post("/warm", status_code=202)
async def warm_model(body: WarmRequest, user: CurrentUser, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    """Preload a chat/vision model onto the GPU (the UI calls this when a model is picked).

    Fire-and-forget: returns at once; skipped while a GPU task holds the lock.
    """
    if runtime.registry.get(body.model_id) is None:
        raise HTTPException(status_code=404, detail=f"Unknown model id: {body.model_id}")
    targets = runtime.warmer.targets_for(body.model_id)
    started = runtime.warmer.warm(targets, reason=f"selected by user {user.id}") if targets else False
    return {"model_id": body.model_id, "warming": started}
