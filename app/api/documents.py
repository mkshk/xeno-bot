from typing import Any, Optional
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.chat import http_embedding_unavailable, http_gpu_busy
from app.api.deps import CurrentUser, DbSession
from app.api.serializers import document_dict
from app.core.config import settings
from app.core.runtime import Runtime, get_runtime
from app.db.models import Document
from app.services.documents import (
    build_rag_context,
    delete_document,
    guess_content_type,
    is_ocr_file,
    is_text_file,
    search_documents,
)
from app.services.embeddings import EmbeddingError
from app.services.gpu_scheduler import GpuBusyError
from app.services.ingest import ingest_with_lock

router = APIRouter(prefix="/api/documents", tags=["documents"])


class DocumentSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=10)
    document_ids: Optional[list[UUID]] = None


async def _owned_document(session: AsyncSession, user_id: UUID, document_id: UUID) -> Document:
    doc = await session.get(Document, document_id)
    if doc is None or doc.user_id != user_id:
        raise HTTPException(status_code=404, detail="Document not found")
    return doc


@router.post("", status_code=status.HTTP_201_CREATED)
async def upload_document(
    user: CurrentUser,
    session: DbSession,
    runtime: Runtime = Depends(get_runtime),
    file: UploadFile = File(...),
    title: Optional[str] = Form(default=None),
    force_ocr: bool = Form(default=False),
) -> dict[str, Any]:
    filename = (file.filename or "document.txt").replace("\\", "/").split("/")[-1][-180:] or "document.txt"
    content_type = guess_content_type(filename, file.content_type)
    if not (is_text_file(filename, content_type) or is_ocr_file(filename, content_type)):
        raise HTTPException(
            status_code=415,
            detail="Unsupported file type. Upload PDF, image (PNG/JPG/TIFF/WebP/BMP) or text/markdown/CSV/JSON.",
        )
    limit = settings.max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(data) > limit:
        raise HTTPException(status_code=413, detail=f"File larger than {settings.max_upload_mb} MB")
    key = f"documents/{user.id}/{uuid4().hex}_{filename}"
    await runtime.storage.put_bytes(key, data, content_type)
    doc = Document(
        user_id=user.id,
        title=(title or filename).strip()[:255],
        filename=filename,
        s3_key=key,
        content_type=content_type,
        size_bytes=len(data),
        status="pending",
    )
    session.add(doc)
    await session.commit()
    await session.refresh(doc)
    document_id = doc.id
    runtime.spawn(
        ingest_with_lock(
            runtime.scheduler, runtime.session_factory, runtime.storage, runtime.embedder, runtime.ocr, document_id
        )
    )
    return document_dict(doc)


@router.get("")
async def list_documents(user: CurrentUser, session: DbSession) -> list[dict[str, Any]]:
    docs = (
        await session.execute(
            select(Document).where(Document.user_id == user.id).order_by(Document.created_at.desc())
        )
    ).scalars().all()
    return [document_dict(d) for d in docs]


@router.get("/{document_id}")
async def get_document(document_id: UUID, user: CurrentUser, session: DbSession) -> dict[str, Any]:
    return document_dict(await _owned_document(session, user.id, document_id))


@router.post("/{document_id}/reingest", status_code=status.HTTP_202_ACCEPTED)
async def reingest_document(document_id: UUID, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    doc = await _owned_document(session, user.id, document_id)
    doc.status = "pending"
    doc.error = None
    await session.commit()
    await session.refresh(doc)
    runtime.spawn(
        ingest_with_lock(runtime.scheduler, runtime.session_factory, runtime.storage, runtime.embedder, runtime.ocr, doc.id)
    )
    return document_dict(doc)


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_document(document_id: UUID, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)) -> None:
    ok = await delete_document(session, runtime.storage, user.id, document_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Document not found")


@router.post("/search")
async def search_document_route(body: DocumentSearchRequest, user: CurrentUser, session: DbSession, runtime: Runtime = Depends(get_runtime)) -> dict[str, Any]:
    try:
        lease = await runtime.scheduler.acquire(f"search-{uuid4()}", "embedding", "Document search", owner=f"user:{user.id}")
    except GpuBusyError as exc:
        raise http_gpu_busy(exc)
    try:
        async with runtime.scheduler.hold(lease):
            try:
                chunks = await search_documents(
                    session, runtime.embedder, user.id, body.query, top_k=body.top_k, document_ids=body.document_ids
                )
            except EmbeddingError as exc:
                raise http_embedding_unavailable(exc)
    finally:
        pass
    return {"results": [c.to_dict() for c in chunks], "context": build_rag_context(chunks)}
