from typing import Any, Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.chat import http_embedding_unavailable, http_gpu_busy
from app.api.deps import CurrentUser, DbSession
from app.api.serializers import memory_dict
from app.core.runtime import Runtime, get_runtime
from app.services.embeddings import EmbeddingError
from app.services.gpu_scheduler import GpuBusyError
from app.services.memory import MemoryError, add_memory, delete_memory, list_memories, search_memories

router = APIRouter(prefix="/api/memories", tags=["memories"])


class MemoryCreate(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    kind: str = Field(default="fact")
    importance: float = Field(default=0.5, ge=0.0, le=1.0)


class MemorySearch(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=20)
    kinds: Optional[list[str]] = None


@router.get("")
async def get_memories(user: CurrentUser, session: DbSession, kind: Optional[str] = None) -> list[dict[str, Any]]:
    return [memory_dict(m) for m in await list_memories(session, user.id, kind=kind)]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_memory(body: MemoryCreate, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    try:
        lease = await runtime.scheduler.acquire(f"memory-{uuid4()}", "embedding", "Save memory", owner=f"user:{user.id}")
    except GpuBusyError as exc:
        raise http_gpu_busy(exc)
    async with runtime.scheduler.hold(lease):
        try:
            mem = await add_memory(session, runtime.embedder, user.id, body.content, kind=body.kind, importance=body.importance)
        except MemoryError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except EmbeddingError as exc:
            raise http_embedding_unavailable(exc)
    return memory_dict(mem)


@router.post("/search")
async def search_memory_route(body: MemorySearch, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    try:
        lease = await runtime.scheduler.acquire(f"memory-search-{uuid4()}", "embedding", "Memory search", owner=f"user:{user.id}")
    except GpuBusyError as exc:
        raise http_gpu_busy(exc)
    async with runtime.scheduler.hold(lease):
        try:
            items = await search_memories(session, runtime.embedder, user.id, body.query, top_k=body.top_k, kinds=body.kinds)
        except EmbeddingError as exc:
            raise http_embedding_unavailable(exc)
    return {"results": items}


@router.delete("/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_memory(memory_id: UUID, user: CurrentUser, session: DbSession) -> None:
    if not await delete_memory(session, user.id, memory_id):
        raise HTTPException(status_code=404, detail="Memory not found")
