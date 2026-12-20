from datetime import datetime, timezone
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.models import Memory
from app.services.embeddings import EmbeddingService
from app.services.retrieval import search_memory_vectors

VALID_KINDS = {"fact", "preference"}


class MemoryError(ValueError):
    pass


def format_memory_context(items: list[dict[str, Any]] | list[Memory], max_chars: int | None = None) -> str:
    lines: list[str] = []
    total = 0
    for item in items:
        content = item["content"] if isinstance(item, dict) else item.content
        kind = item["kind"] if isinstance(item, dict) else item.kind
        line = f"- [{kind}] {content}"
        if max_chars and total + len(line) + 1 > max_chars:
            break
        lines.append(line)
        total += len(line) + 1
    return "\n".join(lines) if lines else "(none yet)"


async def add_memory(
    session: AsyncSession,
    embedder: EmbeddingService,
    user_id: UUID,
    content: str,
    kind: str = "fact",
    source: str = "manual",
    importance: float = 0.5,
) -> Memory:
    content = content.strip()
    if not content:
        raise MemoryError("Memory content cannot be empty")
    if kind not in VALID_KINDS:
        raise MemoryError(f"kind must be one of {sorted(VALID_KINDS)}")
    if len(content) > 4000:
        raise MemoryError("Memory content is too long (max 4000 chars)")
    existing = (
        await session.execute(select(Memory).where(Memory.user_id == user_id, Memory.content == content))
    ).scalars().first()
    if existing is not None:
        return existing
    embedding = await embedder.embed_query(content)
    memory = Memory(
        user_id=user_id,
        content=content,
        kind=kind,
        source=source,
        importance=max(0.0, min(1.0, importance)),
        embedding=embedding,
    )
    session.add(memory)
    await session.commit()
    await session.refresh(memory)
    return memory


async def list_memories(session: AsyncSession, user_id: UUID, kind: Optional[str] = None) -> list[Memory]:
    stmt = select(Memory).where(Memory.user_id == user_id).order_by(Memory.created_at.desc())
    if kind:
        stmt = stmt.where(Memory.kind == kind)
    return list((await session.execute(stmt)).scalars().all())


async def delete_memory(session: AsyncSession, user_id: UUID, memory_id: UUID) -> bool:
    result = await session.execute(delete(Memory).where(Memory.id == memory_id, Memory.user_id == user_id))
    await session.commit()
    return result.rowcount == 1


async def search_memories(
    session: AsyncSession,
    embedder: EmbeddingService,
    user_id: UUID,
    query: str,
    top_k: int | None = None,
    min_score: float | None = None,
    kinds: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    query_vector = await embedder.embed_query(query)
    results = await search_memory_vectors(
        session,
        user_id,
        query_vector,
        top_k=top_k or settings.memory_top_k,
        min_score=min_score if min_score is not None else settings.memory_min_score,
        kinds=kinds,
    )
    now = datetime.now(timezone.utc)
    for item in results:
        mem = await session.get(Memory, UUID(item["id"]))
        if mem is not None:
            mem.last_accessed_at = now
    if results:
        await session.commit()
    return results
