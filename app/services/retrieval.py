import math
from typing import Any, Optional
from uuid import UUID

from sqlalchemy import bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Document, DocumentChunk, Memory


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def vector_literal(vector: list[float]) -> str:
    return "[" + ",".join(f"{float(x):.7g}" for x in vector) + "]"


async def search_document_chunks(
    session: AsyncSession,
    user_id: UUID,
    query_vector: list[float],
    top_k: int,
    min_score: float,
    document_ids: Optional[list[UUID]] = None,
) -> list[dict[str, Any]]:
    is_pg = session.bind.dialect.name == "postgresql" if session.bind is not None else False
    if is_pg:
        sql = text(
            """
            SELECT c.id AS chunk_id, c.document_id, d.title, c.page, c.content,
                   1 - (c.embedding <=> CAST(:q AS vector)) AS score
            FROM app.document_chunks c
            JOIN app.documents d ON d.id = c.document_id
            WHERE c.user_id = :uid AND c.embedding IS NOT NULL
              AND 1 - (c.embedding <=> CAST(:q AS vector)) >= :min_score
              AND (:doc_ids IS NULL OR c.document_id = ANY(:doc_ids))
            ORDER BY c.embedding <=> CAST(:q AS vector)
            LIMIT :k
            """
        ).bindparams(bindparam("doc_ids", type_=None), bindparam("uid", type_=None))
        params: dict[str, Any] = {
            "q": vector_literal(query_vector),
            "uid": user_id,
            "min_score": min_score,
            "doc_ids": document_ids,
            "k": top_k,
        }
        # asyncpg needs a text[] cast for the optional array filter.
        sql = text(sql.text.replace("ANY(:doc_ids)", "ANY(CAST(:doc_ids AS uuid[]))")).bindparams(
            bindparam("doc_ids"), bindparam("uid")
        )
        rows = (await session.execute(sql, params)).mappings().all()
        return [
            {
                "chunk_id": str(r["chunk_id"]),
                "document_id": str(r["document_id"]),
                "title": r["title"],
                "page": r["page"],
                "content": r["content"],
                "score": float(r["score"]),
            }
            for r in rows
        ]

    stmt = (
        select(DocumentChunk, Document.title)
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(DocumentChunk.user_id == user_id, DocumentChunk.embedding.is_not(None))
    )
    if document_ids:
        stmt = stmt.where(DocumentChunk.document_id.in_(document_ids))
    rows = (await session.execute(stmt)).all()
    scored = []
    for chunk, title in rows:
        score = cosine_similarity(query_vector, chunk.embedding or [])
        if score >= min_score:
            scored.append(
                {
                    "chunk_id": str(chunk.id),
                    "document_id": str(chunk.document_id),
                    "title": title,
                    "page": chunk.page,
                    "content": chunk.content,
                    "score": score,
                }
            )
    scored.sort(key=lambda r: r["score"], reverse=True)
    return scored[:top_k]


async def search_memory_vectors(
    session: AsyncSession,
    user_id: UUID,
    query_vector: list[float],
    top_k: int,
    min_score: float,
    kinds: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    is_pg = session.bind.dialect.name == "postgresql" if session.bind is not None else False
    if is_pg:
        sql = text(
            """
            SELECT id, kind, content, 1 - (embedding <=> CAST(:q AS vector)) AS score
            FROM app.memories
            WHERE user_id = :uid AND embedding IS NOT NULL
              AND 1 - (embedding <=> CAST(:q AS vector)) >= :min_score
              AND (:kinds IS NULL OR kind = ANY(CAST(:kinds AS text[])))
            ORDER BY embedding <=> CAST(:q AS vector)
            LIMIT :k
            """
        ).bindparams(bindparam("uid"), bindparam("kinds"))
        rows = (
            await session.execute(
                sql,
                {
                    "q": vector_literal(query_vector),
                    "uid": user_id,
                    "min_score": min_score,
                    "kinds": kinds,
                    "k": top_k,
                },
            )
        ).mappings().all()
        return [
            {"id": str(r["id"]), "kind": r["kind"], "content": r["content"], "score": float(r["score"])}
            for r in rows
        ]

    stmt = select(Memory).where(Memory.user_id == user_id, Memory.embedding.is_not(None))
    if kinds:
        stmt = stmt.where(Memory.kind.in_(kinds))
    memories = (await session.execute(stmt)).scalars().all()
    scored = []
    for mem in memories:
        score = cosine_similarity(query_vector, mem.embedding or [])
        if score >= min_score:
            scored.append({"id": str(mem.id), "kind": mem.kind, "content": mem.content, "score": score})
    scored.sort(key=lambda r: r["score"], reverse=True)
    return scored[:top_k]
