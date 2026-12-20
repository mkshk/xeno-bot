from typing import Any

from fastapi import APIRouter, Depends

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
            entry["installed"] = None if not installed else ((spec.model or spec.id) in installed)
        else:
            entry["installed"] = None
        grouped.setdefault(spec.capability, []).append(entry)
        if spec.default:
            defaults[spec.capability] = spec.id
    return {"models": grouped, "defaults": defaults, "ollama_online": ollama_ok}
